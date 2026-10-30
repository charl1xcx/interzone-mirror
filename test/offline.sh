#!/bin/bash
# Checks the synced mirror the way a server in a blackout would use it: each
# distro's container sits on a Docker network with no way out, points its
# package manager at the mirror, upgrades everything and installs what
# interzone needs. A pip client then installs Ansible from the PyPI index.
#
#   test/offline.sh [SYSTEM...]     (default: every synced system this CPU runs)
#
# Needs the images, so pull them while online: it does that first.
set -uo pipefail
cd "$(dirname "$0")/.."
DATA=${DATA:-./data}
mirror=$(realpath "$DATA/mirror")
net=izm-offline
web=izm-offline-web
host_arch=$(uname -m)
logs=${LOGS:-$(mktemp -d -t izm-offline.XXXXXX)}
mkdir -p "$logs"

[ -f "$mirror/interzone-mirror.json" ] || { echo "no synced mirror in $mirror; run ./sync.sh first" >&2; exit 1; }
systems=("$@")
[ ${#systems[@]} -gt 0 ] || mapfile -t systems < <(python3 -c 'import json,sys; print("\n".join(json.load(open(sys.argv[1]))["systems"]))' "$mirror/interzone-mirror.json")
packages() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["packages"][sys.argv[2]])' "$mirror/interzone-mirror.json" "$1"; }

cleanup() { docker rm -f "$web" >/dev/null 2>&1; docker ps -aq --filter name=izm-offline- | xargs -r docker rm -f >/dev/null; docker network rm "$net" >/dev/null 2>&1; }
cleanup
trap cleanup EXIT
docker network create --internal "$net" >/dev/null
docker run -d --name "$web" --network "$net" --network-alias web \
	-v "$mirror:/srv/mirror:ro" -v "$PWD/nginx.conf:/etc/nginx/conf.d/default.conf:ro" nginx:1.29-alpine >/dev/null

# The script each container runs, after the package sources are rewritten.
apt_script='
set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get -y dist-upgrade
apt-get -y install $PACKAGES
docker --version; python3 -c "import docker, apt, debian; print(\"python ok\")"'

pacman_script='
set -e
echo "Server = http://web/archlinux/\$repo/os/\$arch" >/etc/pacman.d/mirrorlist
pacman -Sy --noconfirm archlinux-keyring
pacman -Syu --noconfirm $PACKAGES
docker --version; python -c "import docker; print(\"python ok\")"'

pass=() fail=() skip=()
run() { # NAME IMAGE SCRIPT [ENV...]
	local name=$1 image=$2 script=$3
	shift 3
	echo "=== $name ($image)"
	docker pull -q "$image" >/dev/null || { fail+=("$name (pull)"); return; }
	local env=()
	for e in "$@"; do env+=(-e "$e"); done
	if docker run --rm --name "izm-offline-$name" --network "$net" "${env[@]}" "$image" sh -c "$script" >"$logs/$name.log" 2>&1; then
		tail -3 "$logs/$name.log"
		pass+=("$name")
	else
		tail -25 "$logs/$name.log"
		fail+=("$name")
	fi
}

for s in "${systems[@]}"; do
	arch=${s##*-}
	case $arch in amd64) arch=x86_64 ;; arm64) arch=aarch64 ;; esac
	if [ "$arch" != "$host_arch" ]; then
		skip+=("$s")
		continue
	fi
	pk="PACKAGES=$(packages "$s")"
	IFS=- read -r distro rel _ <<<"$s"
	case $s in
	debian-*)
		run "$s" "debian:$rel" "
			rm -f /etc/apt/sources.list.d/*
			mkdir -p /etc/apt/keyrings
			printf '%s\n' \
				'deb http://web/debian $rel main contrib non-free non-free-firmware' \
				'deb http://web/debian $rel-updates main contrib non-free non-free-firmware' \
				'deb http://web/debian-security $rel-security main contrib non-free non-free-firmware' \
				'deb [signed-by=/etc/apt/keyrings/docker.asc] http://web/docker/debian $rel stable' >/etc/apt/sources.list
			cat >/etc/apt/keyrings/docker.asc <<'KEY'
$(cat "$mirror/docker/debian/gpg")
KEY
			$apt_script" "$pk" ;;
	ubuntu-*)
		run "$s" "ubuntu:$rel" "
			rm -f /etc/apt/sources.list.d/*
			mkdir -p /etc/apt/keyrings
			for x in '' -updates -backports -security; do
				echo \"deb http://web/ubuntu $rel\$x main restricted universe multiverse\"
			done >/etc/apt/sources.list
			echo 'deb [signed-by=/etc/apt/keyrings/docker.asc] http://web/docker/ubuntu $rel stable' >>/etc/apt/sources.list
			cat >/etc/apt/keyrings/docker.asc <<'KEY'
$(cat "$mirror/docker/ubuntu/gpg")
KEY
			$apt_script" "$pk" ;;
	archlinux-*) run "$s" "archlinux:latest" "$pacman_script" "$pk" ;;
	*) skip+=("$s") ;;
	esac
done

if [ -d "$mirror/pypi/simple" ]; then
	for py in $(python3 -c 'import json,sys; print(" ".join(json.load(open(sys.argv[1]))["python"]))' "$mirror/interzone-mirror.json"); do
		run "pypi-python$py" "python:$py-slim" '
			set -e
			pip install --disable-pip-version-check --index-url http://web/pypi/simple --trusted-host web ansible passlib
			ansible --version | head -1'
	done
fi

echo
echo "passed: ${pass[*]:-none}"
[ ${#skip[@]} -eq 0 ] || echo "skipped (other CPU): ${skip[*]}"
[ ${#fail[@]} -eq 0 ] || { echo "FAILED: ${fail[*]} (logs in $logs)"; exit 1; }
