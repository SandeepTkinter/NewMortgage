#!/usr/bin/env bash
set -Eeuo pipefail

cd "$(dirname "$0")"

KEY_FILE="${SSH_KEY_FILE:-valargen-staging_key.pem}"
TUNNEL_TARGET="${SSH_TUNNEL_TARGET:-vg-stg-user@4.227.184.143}"
SOCKS_PORT="${SOCKS_PORT:-1080}"
STARTUP_TIMEOUT=15

if [[ ! -f "$KEY_FILE" ]]; then
    echo "SSH key not found: $KEY_FILE" >&2
    exit 1
fi

if ! command -v ssh >/dev/null 2>&1; then
    echo "OpenSSH client (ssh) is required to start the tunnel." >&2
    exit 1
fi

chmod 600 "$KEY_FILE"

cleanup() {
    local exit_code=$?
    trap - EXIT INT TERM

    if [[ -n "${TUNNEL_PID:-}" ]] && kill -0 "$TUNNEL_PID" 2>/dev/null; then
        kill "$TUNNEL_PID" 2>/dev/null || true
        wait "$TUNNEL_PID" 2>/dev/null || true
    fi

    exit "$exit_code"
}

trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

socks_ready() {
    python -c '
import socket
import sys

try:
    with socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=1) as sock:
        sock.sendall(b"\x05\x01\x00")
        sys.exit(0 if sock.recv(2) == b"\x05\x00" else 1)
except OSError:
    sys.exit(1)
' "$SOCKS_PORT" >/dev/null 2>&1
}

if socks_ready; then
    echo "Using the existing SOCKS tunnel on 127.0.0.1:$SOCKS_PORT."
else
    ssh -i "$KEY_FILE" \
        -o ExitOnForwardFailure=yes \
        -N -D "127.0.0.1:$SOCKS_PORT" \
        "$TUNNEL_TARGET" &
    TUNNEL_PID=$!

    echo "Waiting for SSH tunnel on 127.0.0.1:$SOCKS_PORT..."
    tunnel_ready=false
    for ((elapsed = 0; elapsed < STARTUP_TIMEOUT; elapsed++)); do
        if ! kill -0 "$TUNNEL_PID" 2>/dev/null; then
            wait "$TUNNEL_PID" 2>/dev/null || true
            echo "SSH tunnel exited before it became ready." >&2
            exit 1
        fi

        if socks_ready && kill -0 "$TUNNEL_PID" 2>/dev/null; then
            tunnel_ready=true
            break
        fi
        sleep 1
    done

    if [[ "$tunnel_ready" != true ]]; then
        echo "SSH tunnel did not become ready within ${STARTUP_TIMEOUT}s." >&2
        exit 1
    fi
fi

echo "Tunnel is ready. Starting the mortgage app..."
SOCKS_PROXY="socks5h://127.0.0.1:$SOCKS_PORT" python main.py
