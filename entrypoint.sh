#!/bin/sh
# Optional automatic sign-in: when JAVDB_USERNAME and JAVDB_PASSWORD
# are set and there is no valid session yet, sign in once before
# starting the service. The session persists in ~/.javdb-cli (a
# volume in the compose setup), so this normally runs only on the
# very first start. A failed sign-in does not block startup — the
# /javtxt endpoint works without a JavDB session, and sign-in can be
# retried manually with: docker compose exec javdb-api javdb auth login
if [ -n "$JAVDB_USERNAME" ] && [ -n "$JAVDB_PASSWORD" ]; then
    if ! javdb auth check >/dev/null 2>&1; then
        echo "javdb-api: signing in as $JAVDB_USERNAME"
        javdb auth login -u "$JAVDB_USERNAME" -p "$JAVDB_PASSWORD" \
            || echo "javdb-api: sign-in failed; starting anyway"
    fi
fi
exec "$@"
