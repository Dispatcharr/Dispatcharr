#!/bin/bash
# Check nginx listeners after running the real init script in both network modes.
# Usage: bash docker/tests/test-ipv6-listener.sh [base-image]
# Requires Docker and an image containing the Dispatcharr runtime dependencies.

set -euo pipefail
export MSYS_NO_PATHCONV=1

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
IMAGE=${1:-ghcr.io/dispatcharr/dispatcharr:base}

run_case() {
    local mode=$1
    shift
    echo "Testing IPv6 $mode"
    docker run --rm -i --network none "$@" \
        -v "$ROOT/docker/init/03-init-dispatcharr.sh:/test-init.sh:ro" \
        -v "$ROOT/docker/nginx.conf:/test-nginx.conf:ro" \
        -e EXPECT_IPV6="$mode" --entrypoint /bin/bash "$IMAGE" -se <<'CONTAINER'
set -euo pipefail
export PUID=0 PGID=0 DISPATCHARR_PORT=9191
mkdir -p /app/static /etc/nginx/sites-enabled
printf 'ok\n' > /app/static/ipv6-test.txt
cp /test-nginx.conf /etc/nginx/sites-enabled/default

if [ "$EXPECT_IPV6" = enabled ]; then
    grep -qs . /proc/net/if_inet6 || { echo 'IPv6 is not available in the test container'; exit 1; }
else
    if grep -qs . /proc/net/if_inet6; then
        echo 'IPv6 addresses remain in the disabled test container'
        exit 1
    fi
fi

. /test-init.sh
if [ "$EXPECT_IPV6" = enabled ]; then
    grep -Fq 'listen [::]:9191;' /etc/nginx/sites-enabled/default
else
    if grep -Fq 'listen [::]:9191;' /etc/nginx/sites-enabled/default; then
        echo 'IPv6 listener was not removed'
        exit 1
    fi
fi

nginx -t
nginx
trap 'nginx -s quit' EXIT
python3.13 - <<'PY'
import os
import socket

def request(family, address):
    with socket.socket(family, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect((address, 9191))
        client.sendall(b'GET /static/ipv6-test.txt HTTP/1.0\r\nHost: localhost\r\n\r\n')
        response = client.recv(4096)
        if not response.startswith(b'HTTP/1.1 200 '):
            raise AssertionError(f'Invalid nginx response from {address}: {response!r}')

request(socket.AF_INET, '127.0.0.1')
if os.environ['EXPECT_IPV6'] == 'enabled':
    request(socket.AF_INET6, '::1')
PY
CONTAINER
}

run_case enabled
run_case disabled --sysctl net.ipv6.conf.all.disable_ipv6=1
echo 'IPv6 listener tests passed'
