#!/bin/sh
# Start every role of the production image against real services.
# Usage: test.sh IMAGE
set -eu

image=$1
name=modoboa-image-test-$$
tmp=$(mktemp -d)

cleanup() {
    status=$?
    if [ $status -ne 0 ]; then
        for role in api scheduler policyd; do
            echo "--- $role logs"
            docker logs "$name-$role" 2>&1 | tail -30 || true
        done
    fi
    docker ps -aq --filter "name=$name" | xargs -r docker rm -fv >/dev/null
    docker volume rm "$name" >/dev/null 2>&1 || true
    docker network rm "$name" >/dev/null 2>&1 || true
    rm -rf "$tmp"
    exit $status
}
trap cleanup EXIT

wait_for() {
    for _ in $(seq 60); do
        if "$@" >/dev/null 2>&1; then
            return
        fi
        sleep 1
    done
    echo "Timeout: $*" >&2
    return 1
}

modoboa() {
    docker run --network "$name" --env-file "$tmp/env" \
        -v "$tmp/database_url:/run/secrets/database_url:ro" \
        -v "$name:/srv/modoboa/public" "$@"
}

# HTTP request sent as nginx would: request HOST PATH [CURL-LIKE DATA]
request() {
    docker exec -i "$name-api" python - "$@" <<'EOF'
import base64, sys, urllib.error, urllib.request

host, path, *data = sys.argv[1:]
request = urllib.request.Request(
    f"http://127.0.0.1:8000{path}",
    data=data[0].encode() if data else None,
    headers={
        "Host": host,
        "X-Forwarded-Proto": "https",
        "X-Forwarded-For": "192.0.2.1",
        "Authorization": "Basic " + base64.b64encode(b"dovecot:dovecot-secret").decode(),
    },
)
try:
    response = urllib.request.urlopen(request)
except urllib.error.HTTPError as error:
    response = error
print(response.status, response.read().decode())
EOF
}

expect() {
    case "$1" in
    *"$2"*) ;;
    *)
        echo "Expected '$2' in: $1" >&2
        exit 1
        ;;
    esac
}

# With a trailing newline, as most secret files
echo "postgres://postgres:test@db:5432/postgres" >"$tmp/database_url"
chmod 755 "$tmp"
chmod 644 "$tmp/database_url"
cat >"$tmp/env" <<EOF
MODOBOA_HOSTNAME=mail.example.test
SECRET_KEY=test-secret-key
OIDC_RSA_PRIVATE_KEY=$(openssl genrsa 2048 2>/dev/null | awk '{printf "%s\\n", $0}')
DATABASE_URL_FILE=/run/secrets/database_url
DOVEADM_API_KEY=test
DOVECOT_OAUTH2_SECRET=dovecot-secret
RADICALE_OAUTH2_SECRET=radicale-secret
EOF

docker network create "$name" >/dev/null
docker run -d --name "$name-db" --network "$name" --network-alias db \
    -e POSTGRES_PASSWORD=test postgres:17 >/dev/null
docker run -d --name "$name-redis" --network "$name" --network-alias redis \
    redis:8-alpine >/dev/null
# Over TCP: the temporary server of the first start only listens on a socket
wait_for docker exec "$name-db" pg_isready -h 127.0.0.1

echo "* init"
expect "$(modoboa --rm "$image" init)" "Initial password for admin"
echo "* init again"
modoboa --rm "$image" init >/dev/null

echo "* public files"
modoboa --rm "$image" sh -c '
    test ! -L public/frontend/index.html
    test -f public/frontend/index.html
    test -d public/sitestatic
    grep -q https://mail.example.test/api/v2 public/frontend/config.json'

echo "* api"
modoboa -d --name "$name-api" "$image" >/dev/null
wait_for request mail.example.test /
expect "$(request mail.example.test /api/o/.well-known/openid-configuration)" \
    '"issuer": "https://mail.example.test/api/o"'
expect "$(request mail.example.test /api/o/introspect/ token=unknown)" \
    '200 {"active": false}'
expect "$(request other.example.test /api/o/.well-known/openid-configuration)" "400 "

echo "* worker"
modoboa --rm "$image" worker modoboa privileged dkim dovecot --burst

echo "* scheduler and policyd"
modoboa -d --name "$name-scheduler" "$image" scheduler >/dev/null
modoboa -d --name "$name-policyd" "$image" policyd >/dev/null
wait_for docker exec "$name-policyd" python -c \
    'import socket; socket.create_connection(("127.0.0.1", 9999), 1)'
# The scheduler registers itself in Redis once its jobs are loaded
wait_for sh -c "docker exec $name-redis redis-cli --scan --pattern '*cron*' | grep ."

echo "OK"
