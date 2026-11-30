# javdb-api

一个给 [javdb-cli](https://github.com/FlanChanXwO/javdb-cli) 套的轻量 HTTP 服务：单文件、零第三方依赖（Python 标准库），把 JavDB 的元数据查询变成带令牌校验的 HTTP 接口，供其他程序（例如 MoviePilot 插件）调用。

## 它解决什么问题

- **登录只发生在一处**：JavDB 账号在服务器上用 `javdb auth login` 登录一次，会话保存在服务器的 `~/.javdb-cli` 里；客户端只拿令牌调接口，不接触账号密码。
- **JavDB 是单账号单会话**：同一个账号在别处登录会把已登录的会话顶下线。把登录收拢到服务器一处，客户端就不会互相挤掉。
- **多一层中文数据**：除 javdb-cli 的官方接口数据外，服务还从 javtxt 取中文标题与中文/日文简介（`/javtxt`），这是官方接口本身不返回的。

## 接口

除 `/health` 外，所有接口都要求请求头 `Authorization: Bearer <令牌>`。

| 接口 | 说明 |
|---|---|
| `GET /health` | 存活检查，返回 `{"ok": true}`，无需令牌 |
| `GET /meta?code=STARS-979` | 按番号查 JavDB：先搜索精确匹配，再取详情；搜索索引漏收的番号会直查详情兜底。返回 `{"found": bool, "code", "search", "detail"}` |
| `GET /javtxt?code=SSIS-308` | 查 javtxt 的中文标题、中文简介、日文简介、演员、片商。`status` 为 `ok` / `miss`（站点确实没收录）/ `error`（抓取失败），三者严格区分 |
| `GET /actor?name=演员名` | 按名字搜演员，返回候选列表 |
| `GET /actor_titles?name=演员名` | 演员的热门作品列表（javdb-cli 原始 JSON 透传） |

## 部署

前置条件：一台能正常访问 JavDB 的服务器或 NAS（部分地区直连 JavDB 会受限，自行确认网络可达）。

### 方式一：Docker（推荐）

镜像构建时会自动下载并校验 javdb-cli（版本在 Dockerfile 里可调），登录态保存在数据卷里，重启不丢。

```bash
git clone https://github.com/amufeng/javdb-api.git
cd javdb-api

# 1. 设置接口令牌
echo "JAVDB_API_TOKEN=$(openssl rand -hex 24)" > .env

# 2. 构建并启动
docker compose up -d --build

# 3. 登录 JavDB（二选一，只需一次，会话存进数据卷）
#    A. 自动登录：把账号密码也写进 .env（JAVDB_USERNAME / JAVDB_PASSWORD），
#       容器首次启动时自动登录，之后不用再管；
#    B. 手动登录：不写账号密码，启动后执行一次——
docker compose exec javdb-api javdb auth login

# 4. 验证
curl http://127.0.0.1:18899/health
curl -H "Authorization: Bearer <你的令牌>" "http://127.0.0.1:18899/meta?code=STARS-979"
```

compose 默认只把端口发布到宿主机的 `127.0.0.1`，远程调用请再套一层反向代理加 HTTPS（见下方说明）。

**调用方也在容器里时**（例如 MoviePilot 容器要调本服务）：给本服务再加一张与调用方共享的 Docker 网络，即可按容器名直连，不必绕宿主机端口或域名：

```yaml
services:
  javdb-api:
    networks:
      - default
      - caller          # 调用方容器所在的网络
networks:
  caller:
    external: true
    name: <调用方的网络名>   # docker network ls 查看
```

调用方把服务地址填 `http://javdb-api:18899` 即可。注意：这类内部地址要**直连、不要走代理**——代理不认识容器名，会连不上。

**出站需要代理时**：如果所在网络直连外部站点（javtxt、JavDB）不通，在 compose 的 `environment` 里给容器设置 `HTTP_PROXY` / `HTTPS_PROXY`（含小写形式），容器内的 javdb-cli 与 javtxt 抓取都会经这个代理出站：

```yaml
    environment:
      HTTP_PROXY: http://<代理地址>:<端口>
      HTTPS_PROXY: http://<代理地址>:<端口>
      http_proxy: http://<代理地址>:<端口>
      https_proxy: http://<代理地址>:<端口>
```

### 方式二：直接运行

需要 Python 3.10+、curl、javdb-cli。

```bash
# 1. 安装 javdb-cli（见其仓库说明），并登录你自己的 JavDB 账号
javdb auth login

# 2. 放置服务文件
sudo mkdir -p /opt/javdb-api
sudo cp api.py /opt/javdb-api/

# 3. 生成一个随机令牌（二选一：写文件，或用环境变量 JAVDB_API_TOKEN）
openssl rand -hex 24 | sudo tee /opt/javdb-api/token.txt
sudo chmod 600 /opt/javdb-api/token.txt

# 4. 用 systemd 托管（仓库里有现成的单元文件模板）
sudo cp javdb-api.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now javdb-api

# 5. 验证
curl http://127.0.0.1:18899/health
curl -H "Authorization: Bearer <你的令牌>" "http://127.0.0.1:18899/meta?code=STARS-979"
```

服务只监听 `127.0.0.1`。客户端在本机时可直连；远程调用请套一层反向代理并启用 HTTPS，仓库里附了 Caddy 的示例（`Caddyfile.example`）。**不要把端口直接暴露到公网**：接口只有令牌校验、没有限流，令牌一旦泄露，他人即可凭它调用本服务。

## 配置

全部走环境变量，可选：

| 变量 | 默认 | 说明 |
|---|---|---|
| `JAVDB_API_TOKEN` | 读同目录 `token.txt` | 接口令牌；两者都没有时服务拒绝启动 |
| `JAVDB_API_PORT` | `18899` | 监听端口 |
| `JAVDB_API_BIND` | `127.0.0.1` | 绑定地址；Docker 镜像内为 `0.0.0.0`（由 compose 只发布到宿主机回环地址） |
| `JAVDB_CLI` | `javdb`（PATH 查找） | javdb-cli 可执行文件路径 |
| `JAVDB_USERNAME` / `JAVDB_PASSWORD` | 空 | 仅 Docker 方式使用：两者都设时，容器启动时自动登录 JavDB（已有有效会话则跳过） |

## 注意事项

- **控制查询节奏**：请遵守上游服务的频率要求，批量查询时放慢节奏（建议每部间隔 20 秒以上）、不要并发请求；频率过高时，上游可能暂时限制访问。服务端的 `/javtxt` 已内置 2 秒间隔与串行锁。
- **会话会过期**：javdb-cli 的登录态隔一段时间可能失效，表现为接口开始返回 502。到服务器上重新执行一次 `javdb auth login` 即可。
- **建议使用专用账号**：为本服务单独准备一个账号、只用于查询元数据，与日常使用的账号分开，会话管理更简单。

## 鸣谢

本项目站在以下开源项目的基础上，特此致谢：

- [javdb-cli](https://github.com/FlanChanXwO/javdb-cli)（MIT）——JavDB 官方接口的命令行客户端。本服务本质上是给它套的一层 HTTP 外壳，登录、搜索、详情、演员等核心能力都来自它。
- [AVHelper](https://github.com/ssmengyan/MoviePilot-Plugins-AV)（GPL-3.0）——`/javtxt` 的页面解析规则（搜索卡片、番号精确匹配、详情页选择器）借鉴自该项目作者对 javtxt 的实测契约。

## 许可

GPL-3.0，见 [LICENSE](LICENSE)。
