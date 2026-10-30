#!/bin/sh
# Runs the image job, the IPFS publish, the GitHub PR copy and the package
# sync every INTERVAL seconds (default 6 hours), one after the other so
# they never overlap. The publish runs only with a signing key
# (secrets/ipfs-sign.pem), the PR copy only with GITHUB_REPO set. The scheduler
# service runs this; it can also run on its own.
# While the file frozen exists (./freeze.sh on), every job is skipped.
cd "$(dirname "$0")"
interval=${INTERVAL:-21600}
job() {
	name=$1
	shift
	if [ -e frozen ]; then
		echo "$(date -u +%FT%TZ) $name skipped: frozen since $(cat frozen)"
		return
	fi
	echo "$(date -u +%FT%TZ) $name"
	"$@" || echo "$(date -u +%FT%TZ) $name failed"
}
while :; do
	start=$(date +%s)
	job images docker compose --profile sync run --rm --build images
	[ -s secrets/ipfs-sign.pem ] && job publish docker compose --profile sync run --rm publish
	[ -n "${GITHUB_REPO:-}" ] && job prs docker compose --profile sync run --rm prs
	job packages ./sync.sh
	left=$((start + interval - $(date +%s)))
	[ "$left" -gt 0 ] && sleep "$left"
done
