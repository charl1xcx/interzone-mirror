#!/bin/sh
# Freezes the mirror where it is, for a blackout: from then on every server
# gets the same packages, git, images and IPFS publish, all from one moment.
#
#   ./freeze.sh on       stop every sync job and Forgejo's pull mirrors
#   ./freeze.sh off      sync again (the next scheduler round catches up)
#   ./freeze.sh status
#
# Serving goes on: web, zot, Forgejo and the IPFS entry node (kubo keeps
# republishing the IPNS name) are untouched.
set -eu
cd "$(dirname "$0")"
flag=frozen
case "${1:-status}" in
on)
	[ -e $flag ] || date -u +%FT%TZ >$flag
	# The scheduler restarts to drop the round it is in (it then sees the
	# flag), then any job it had started is stopped; each leaves the last
	# state served.
	docker compose restart scheduler >/dev/null 2>&1
	ids=$(docker ps -q --filter label=com.docker.compose.project=interzone-mirror --filter label=com.docker.compose.oneoff=True)
	for s in plan resolve-apt resolve-archlinux fetch; do
		ids="$ids $(docker ps -q --filter label=com.docker.compose.project=interzone-mirror --filter label=com.docker.compose.service=$s)"
	done
	[ -z "$(echo $ids)" ] || docker stop $ids >/dev/null
	pause=True
	;;
off)
	rm -f $flag
	docker compose restart scheduler >/dev/null 2>&1 # catches up now, not after its sleep
	pause=False
	;;
status)
	if [ -e $flag ]; then echo "frozen since $(cat $flag)"; else echo "syncing"; fi
	exit 0
	;;
*)
	echo "usage: $0 on|off|status" >&2
	exit 2
	;;
esac
docker compose --profile sync run --rm --no-deps --workdir /app --entrypoint python3 images -c "import mdad_images as m; m.pause_mirrors($pause)"
"$0" status
