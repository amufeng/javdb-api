#!/usr/bin/env python3
"""javdb-api: a thin, single-file HTTP shell around the javdb-cli
binary, plus a javtxt Chinese title/plot source.

It exists so that a client (e.g. a MoviePilot plugin) can query JavDB
metadata through a stable, token-protected HTTP API while the JavDB
login lives in exactly one place: the server, inside javdb-cli's own
session store (~/.javdb-cli, managed by `javdb auth login`).

GET /health                -> {"ok": true}                      (no auth)
GET /meta?code=STARS-979   -> {"found": bool, "code": ..., "search": <raw>, "detail": <raw|null>}
GET /javtxt?code=SSIS-308  -> {"found": bool, "status": "ok"|"miss"|"error", "code": ...,
                               "title_zh": ..., "title_jp": ..., "plot_zh": ..., "plot_jp": ...,
                               "zh_is_machine": bool, "actors": [...], "studio": ...}
GET /actor?name=<name>     -> {"name": ..., "actors": [...]}
GET /actor_titles?name=<name> -> javdb-cli `actor` JSON, passed through

Auth: Authorization: Bearer <token> (all endpoints except /health).

Configuration (environment variables, all optional):
  JAVDB_API_TOKEN   Bearer token. If unset, read from token.txt next
                    to this file. The service refuses to start without one.
  JAVDB_API_PORT    Listen port (default 18899).
  JAVDB_API_BIND    Bind address (default 127.0.0.1). Keep the
                    localhost default and expose the service through
                    a reverse proxy (see README) if clients are
                    remote; the Docker image sets 0.0.0.0 inside the
                    container and lets the host publish safely.
  JAVDB_CLI         Path to the javdb-cli binary (default: "javdb"
                    from PATH).

The javtxt parsing contract (search cards, exact-number matching,
detail selectors, comment stripping) follows AVHelper
(github.com/ssmengyan/MoviePilot-Plugins-AV, GPL-3.0), whose author
measured it against the live site. `miss` means a clean page was read
and the site simply has no such number; anything else is `error`.
"""
import html as html_lib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, urlencode

HERE = os.path.dirname(os.path.abspath(__file__))
JAVDB = os.environ.get("JAVDB_CLI", "javdb")
PORT = int(os.environ.get("JAVDB_API_PORT", "18899"))
BIND = os.environ.get("JAVDB_API_BIND", "127.0.0.1")


def load_token():
    token = (os.environ.get("JAVDB_API_TOKEN") or "").strip()
    if token:
        return token
    token_file = os.path.join(HERE, "token.txt")
    try:
        with open(token_file, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


TOKEN = load_token()
if not TOKEN:
    sys.exit("javdb-api: no token configured — set JAVDB_API_TOKEN or "
             "create token.txt next to api.py (see README)")


def run_cli(args, timeout=60):
    proc = subprocess.run(
        [JAVDB] + args,
        capture_output=True, text=True, timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def cli_json(args):
    rc, out, err = run_cli(args)
    if rc != 0:
        raise RuntimeError((err or out or "cli failed").strip()[:400])
    return json.loads(out)


def exact_match(search_json, code):
    """Find the movie whose number equals code (case-insensitive)."""
    movies = []
    if isinstance(search_json, dict):
        data = search_json.get("data") or {}
        movies = data.get("movies") or data.get("list") or search_json.get("movies") or []
    elif isinstance(search_json, list):
        movies = search_json
    for m in movies:
        num = str(m.get("number") or m.get("code") or "")
        if num.upper() == code.upper():
            return m
    return movies[0] if len(movies) == 1 else None


# ---------------------------------------------------------------------------
# javtxt source (contract ported from AVHelper's measured selectors)
# ---------------------------------------------------------------------------

JAVTXT_HOSTS = ("https://javtxt.com", "https://javtxt.net", "https://javtxt.org")
JAVTXT_INTERVAL = 2.0  # seconds between upstream requests, per host politeness

_COMMENT = re.compile(r"<!--.*?-->", re.S)
_TAG = re.compile(r"<[^>]+>")
_DIV_EDGE = re.compile(r"<div\b[^>]*>|</div>", re.I)
_JAVTXT_CARD = re.compile(r'<a[^>]*class="[^"]*\bwork\b[^"]*"[^>]*href="/v/(\d+)"[^>]*>(.*?)</a>',
                          re.S | re.I)
_JAVTXT_WORK_ID = re.compile(r'<h4 class="work-id"[^>]*>(.*?)</h4>', re.S | re.I)
_JAVTXT_H1_JP = re.compile(r'<h1[^>]*class="[^"]*\btext-jp\b[^"]*"[^>]*>(.*?)</h1>', re.S | re.I)
_JAVTXT_H2_ZH = re.compile(r'<h2[^>]*class="[^"]*\btext-zh\b[^"]*"[^>]*>(.*?)</h2>', re.S | re.I)
_JAVTXT_P_JP = re.compile(r'<p[^>]*class="[^"]*\btext-jp\b[^"]*"[^>]*>(.*?)</p>', re.S | re.I)
_JAVTXT_ACTRESS = re.compile(
    r'<a[^>]*class="[^"]*\bactress\b[^"]*"[^>]*href="/actress/(\d+)"[^>]*>(.*?)</a>', re.S | re.I)
_JAVTXT_DL_ACTRESS = re.compile(r'<dl[^>]*class="[^"]*\bdl-actress\b[^"]*"[^>]*>(.*?)</dl>', re.S | re.I)
_JAVTXT_BREADCRUMB = re.compile(r'<nav[^>]*class="[^"]*\bbreadcrumb\b[^"]*"[^>]*>(.*?)</nav>', re.S | re.I)
_JAVTXT_STUDIO = re.compile(r'<li[^>]*>\s*<a[^>]*href="/studio/\d+"[^>]*>(.*?)</a>', re.S | re.I)
_BLOCK_MARKERS = ("just a moment", "attention required", "are you a robot",
                  "verify you are human", "cf-challenge", "g-recaptcha")

_javtxt_lock = threading.Lock()
_javtxt_last = [0.0]


def _clean_text(value):
    text = _TAG.sub(" ", str(value or ""))
    text = html_lib.unescape(text)
    text = text.replace("\u200b", "").replace("\ufeff", "").replace("\u200c", "")
    return re.sub(r"\s+", " ", text).strip()


def _first(match):
    return match.group(1) if match else ""


def _div_block(text, opener):
    start = text.find(opener)
    if start < 0:
        return ""
    depth = 0
    pos = start
    while True:
        edge = _DIV_EDGE.search(text, pos)
        if not edge:
            return text[start:]
        if edge.group(0).lower().startswith("</"):
            depth -= 1
            if depth <= 0:
                return text[start:edge.end()]
        else:
            depth += 1
        pos = edge.end()


def _class_block(text, class_name):
    return _div_block(text, f'<div class="{class_name}">')


def _norm_key(number):
    return re.sub(r"[^0-9A-Za-z]", "", str(number or "")).upper()


def _javtxt_variants(code):
    text = str(code or "").strip()
    compact = re.sub(r"[^0-9A-Za-z]", "", text)
    digits = re.sub(r"\D", "", text)
    prefix = re.sub(r"\d+$", "", compact)
    out = []
    for item in (text, compact, f"{prefix}-{digits}" if prefix and digits else ""):
        if item and item not in out:
            out.append(item)
    return out


def _javtxt_fetch(url, timeout=25):
    """Return (status, body_text); raises on transport errors.

    Uses curl as a subprocess: urllib has no Happy Eyeballs and stalls
    ~25s on this host when a site advertises an unreachable IPv6 route
    first (observed with javtxt.com from Oracle); curl connects in ~3s.
    """
    proc = subprocess.run(
        ["curl", "-sS", "--ipv4", "--max-time", str(timeout),
         "-A", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
               "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
         "-H", "Accept-Language: zh-CN,zh;q=0.9,ja;q=0.8",
         "-w", "\n%{http_code}", url],
        capture_output=True, timeout=timeout + 10)
    out = proc.stdout.decode("utf-8", "replace")
    if proc.returncode != 0:
        raise RuntimeError(
            (proc.stderr or b"").decode("utf-8", "replace").strip()[:200]
            or f"curl rc={proc.returncode}")
    body, _, status = out.rpartition("\n")
    return int(status or 0), body


def _is_block_page(status, body):
    if status in (403, 429, 503):
        return True
    head = (body or "")[:4000].lower()
    return any(marker in head for marker in _BLOCK_MARKERS)


def _parse_javtxt_search(body):
    clean = _COMMENT.sub("", body or "")
    cards = []
    for match in _JAVTXT_CARD.finditer(clean):
        card = match.group(2)
        cards.append({
            "id": match.group(1),
            "url": f"/v/{match.group(1)}",
            "number": _clean_text(_first(_JAVTXT_WORK_ID.search(card))),
        })
    return cards


def _parse_javtxt_detail(body):
    clean = _COMMENT.sub("", body or "")
    intro = _class_block(clean, "intro")
    info = _class_block(clean, "info")
    scope = intro or info or clean
    plot_jp = _clean_text(_first(_JAVTXT_P_JP.search(scope)))
    zh_block = _class_block(scope, "text-zh") or ""
    zh_parts = [_clean_text(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", zh_block, re.S | re.I)]
    plot_zh = "\n".join(p for p in zh_parts if p)
    actors = []
    dl = _JAVTXT_DL_ACTRESS.search(scope)
    if dl:
        for match in _JAVTXT_ACTRESS.finditer(dl.group(1)):
            name = _clean_text(_TAG.sub(" ", match.group(2)))
            if name:
                actors.append(name)
    crumb = _first(_JAVTXT_BREADCRUMB.search(clean))
    studio = _clean_text(_first(_JAVTXT_STUDIO.search(crumb))) if crumb else ""
    return {
        "title_jp": _clean_text(_first(_JAVTXT_H1_JP.search(clean))),
        "title_zh": _clean_text(_first(_JAVTXT_H2_ZH.search(clean))),
        "plot_jp": plot_jp,
        "plot_zh": plot_zh,
        "zh_is_machine": "机翻" in zh_block,
        "actors": actors,
        "studio": studio,
    }


def javtxt_lookup(code):
    """Search javtxt by exact number and parse the detail page.

    Returns a dict with status ok/miss/error (see module docstring).
    Serialized through one lock with a politeness interval: this is a
    single-user service and javtxt rate-limits aggressively.
    """
    result = {"found": False, "status": "error", "code": code,
              "title_zh": "", "title_jp": "", "plot_zh": "", "plot_jp": "",
              "zh_is_machine": False, "actors": [], "studio": "",
              "error": ""}
    target = _norm_key(code)
    if not target:
        result["error"] = "code required"
        return result
    with _javtxt_lock:
        clean_seen = False
        last_error = ""
        for host in JAVTXT_HOSTS:
            hit = None
            for variant in _javtxt_variants(code):
                wait = JAVTXT_INTERVAL - (time.time() - _javtxt_last[0])
                if wait > 0:
                    time.sleep(wait)
                try:
                    status, body = _javtxt_fetch(
                        f"{host}/search?{urlencode({'type': 'id', 'q': variant})}")
                except Exception as exc:
                    last_error = f"search fetch failed: {exc}"[:200]
                    _javtxt_last[0] = time.time()
                    continue
                _javtxt_last[0] = time.time()
                if _is_block_page(status, body):
                    last_error = f"blocked page (HTTP {status})"
                    break  # this host is blocked; try the next mirror
                if status != 200:
                    last_error = f"search HTTP {status}"
                    continue
                clean_seen = True
                for card in _parse_javtxt_search(body):
                    if _norm_key(card["number"]) == target:
                        hit = card
                        break
                if hit:
                    break
            if not hit:
                if clean_seen:
                    break  # clean pages were read and no variant hit: a
                           # genuine miss. The mirrors carry the same
                           # index, so don't crawl them for nothing.
                continue
            wait = JAVTXT_INTERVAL - (time.time() - _javtxt_last[0])
            if wait > 0:
                time.sleep(wait)
            try:
                status, body = _javtxt_fetch(f"{host}{hit['url']}")
            except Exception as exc:
                last_error = f"detail fetch failed: {exc}"[:200]
                _javtxt_last[0] = time.time()
                continue
            _javtxt_last[0] = time.time()
            if _is_block_page(status, body) or status != 200:
                last_error = f"detail blocked/HTTP {status}"
                continue
            result.update(_parse_javtxt_detail(body))
            result.update({"found": True, "status": "ok", "error": ""})
            return result
        result["status"] = "miss" if clean_seen else "error"
        result["error"] = "" if clean_seen else last_error
        return result


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            return self._send(200, {"ok": True})
        if self.headers.get("Authorization") != "Bearer " + TOKEN:
            return self._send(401, {"error": "unauthorized"})
        if parsed.path == "/meta":
            code = (parse_qs(parsed.query).get("code") or [""])[0].strip()
            if not code:
                return self._send(400, {"error": "code required"})
            try:
                search = cli_json(["search", code, "--limit", "5", "--json"])
                movie = exact_match(search, code)
                if not movie:
                    # JavDB's search index misses some listed titles
                    # (e.g. SMBD-115, LAFBD-41 return zero search hits
                    # while `detail <code>` returns the full record).
                    # Fall back to a direct detail lookup and accept it
                    # only when its number matches exactly; any failure
                    # or mismatch stays a definitive miss, never a 502.
                    try:
                        direct = cli_json(["detail", code, "--json"])
                    except Exception:
                        direct = None
                    if isinstance(direct, dict) and str(
                            direct.get("number") or "").upper() == code.upper():
                        return self._send(200, {"found": True, "code": code,
                                                "search": search, "detail": direct})
                    return self._send(200, {"found": False, "code": code, "search": search, "detail": None})
                detail = cli_json(["detail", code, "--json"])
                return self._send(200, {"found": True, "code": code, "search": search, "detail": detail})
            except subprocess.TimeoutExpired:
                return self._send(504, {"error": "javdb-cli timeout"})
            except Exception as exc:
                return self._send(502, {"error": str(exc)[:400]})
        if parsed.path == "/actor":
            name = (parse_qs(parsed.query).get("name") or [""])[0].strip()
            if not name:
                return self._send(400, {"error": "name required"})
            try:
                result = cli_json(["search", name, "--type", "actor", "--json"])
                return self._send(200, {"name": name,
                                        "actors": result.get("actors") or []})
            except subprocess.TimeoutExpired:
                return self._send(504, {"error": "javdb-cli timeout"})
            except Exception as exc:
                return self._send(502, {"error": str(exc)[:400]})
        if parsed.path == "/actor_titles":
            name = (parse_qs(parsed.query).get("name") or [""])[0].strip()
            if not name:
                return self._send(400, {"error": "name required"})
            try:
                result = cli_json(["actor", name, "--json",
                                   "--limit", "8", "--sort", "hit"])
                return self._send(200, result)
            except subprocess.TimeoutExpired:
                return self._send(504, {"error": "javdb-cli timeout"})
            except Exception as exc:
                return self._send(502, {"error": str(exc)[:400]})
        if parsed.path == "/javtxt":
            code = (parse_qs(parsed.query).get("code") or [""])[0].strip()
            if not code:
                return self._send(400, {"error": "code required"})
            try:
                return self._send(200, javtxt_lookup(code))
            except Exception as exc:
                return self._send(502, {"error": str(exc)[:400]})
        return self._send(404, {"error": "not found"})


if __name__ == "__main__":
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()
