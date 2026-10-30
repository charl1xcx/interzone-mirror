#!/bin/sh
# Updates the mirror: copies the indexes, resolves, downloads, publishes.
# The web service keeps serving the previous state until the new one is in.
set -eu
cd "$(dirname "$0")"
# A proxy on the host's localhost is only reachable from the host network.
case "${https_proxy:-}${http_proxy:-}" in
*://127.0.0.1*|*://localhost*|*://\[::1\]*) export SYNC_NETWORK=${SYNC_NETWORK:-host} ;;
esac
docker compose --profile sync build --quiet
docker compose --profile sync up --no-color --attach-dependencies fetch 2>/dev/null || true
code=$(docker compose --profile sync ps -a --format '{{.Service}} {{.ExitCode}}' |
	awk '$1 != "web" && $2 != 0 { print $1 " exited " $2 }')
docker compose --profile sync rm -f -s plan resolve-apt resolve-archlinux fetch >/dev/null 2>&1
if [ -n "$code" ]; then
	echo "sync failed: $code" >&2
	exit 1
fi
