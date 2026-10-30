#!/bin/sh
# Lists the packages each system in /srv/plan needs, with every dependency,
# as if nothing were installed. Runs in a container of its package manager:
#
#   resolve.sh apt|archlinux
#
# Each plan directory holds the repositories (pointing at the indexes in
# /srv/staging), the CPU, and "groups": one line of package names per
# resolution. The result goes to urls, one staged file:// URL per package.
set -eu
flavor=$1

warn() { echo "! $*" >&2; }

# available NAMES-FILE PACKAGES: the packages that exist, warning about the
# rest unless their name starts with "?" (alternatives only some releases have).
available() {
	names=$1
	shift
	for p in "$@"; do
		if grep -qxF "${p#\?}" "$names"; then
			printf '%s ' "${p#\?}"
		elif [ "${p#\?}" = "$p" ]; then
			warn "$sys: no package $p"
		fi
	done
}

resolve_apt() {
	mkdir -p "$t/lists/partial" "$t/cache/archives/partial"
	: >"$t/status"
	mkdir "$t/empty"
	# [trusted=yes] in sources.list: the clients check the signatures.
	o="-o Dir::Etc::SourceList=$d/sources.list -o Dir::Etc::SourceParts=$t/empty
	   -o Dir::Etc::Preferences=$t/empty/none -o Dir::Etc::PreferencesParts=$t/empty
	   -o APT::Sandbox::User=root
	   -o Dir::State::Lists=$t/lists -o Dir::State::status=$t/status -o Dir::Cache=$t/cache
	   -o APT::Architecture=$arch -o APT::Architectures::=$arch -o Acquire::Languages=none
	   -o Acquire::Check-Valid-Until=false -o Debug::NoLocking=1 -o APT::Install-Recommends=true"
	apt-get $o -qq update 2>&1 | grep -v "OpenPGP signature verification failed" >&2 || :
	apt-cache $o pkgnames >"$t/names"
	while read -r group; do
		pkgs=$(available "$t/names" $group)
		[ -n "$pkgs" ] || continue
		apt-get $o -qq -y --print-uris install $pkgs | sed -n "s/^'\([^']*\)'.*/\1/p" >>"$t/urls"
	done <"$d/groups"
}

resolve_pacman() {
	mkdir -p "$t/db" "$t/cache"
	o="--config $d/pacman.conf --dbpath $t/db --cachedir $t/cache --noconfirm"
	pacman $o -Sy >/dev/null
	pacman $o -Sl | awk '{print $2}' | sort -u >"$t/names"
	while read -r group; do
		pkgs=$(available "$t/names" $group)
		[ -n "$pkgs" ] || continue
		pacman $o -Sp $pkgs | grep -E '^file:' >>"$t/urls"
	done <"$d/groups"
}

found=
dirs=$(echo /srv/plan/*/)
set -f # package names like ?ntp aren't patterns
for d in $dirs; do
	d=${d%/}
	[ "$(cat "$d/resolver")" = "$flavor" ] || continue
	found=1
	sys=$(basename "$d")
	arch=$(cat "$d/arch")
	t=$(mktemp -d)
	case $flavor in
	apt) resolve_apt ;;
	*) resolve_pacman ;;
	esac
	sort -u "$t/urls" >"$d/urls.part"
	mv "$d/urls.part" "$d/urls"
	echo "$sys: $(wc -l <"$d/urls") packages"
	rm -rf "$t"
done
[ -n "$found" ] || echo "nothing for $flavor to resolve"
