#!/bin/sh
# Turns the proxy every upstream pull goes through on or off, or changes it.
#
#   ./proxy.sh on               pull through the proxy again
#   ./proxy.sh off              pull directly
#   ./proxy.sh set HOST:PORT    use another proxy, and turn it on
#   ./proxy.sh status
#
# The proxy has to speak HTTP and SOCKS5 on one port, as xray, v2ray and
# sing-box mixed ports do: the jobs use it as HTTP (.env; Python's urllib
# can't do SOCKS), Forgejo's pull mirrors as SOCKS5 (FORGEJO_INI's [proxy];
# the container named forgejo, on the network forgejo_net, as in
# examples/forgejo). A change restarts Forgejo and recreates the scheduler,
# which drops the round it is in and starts a new one with the new setting.
set -eu
cd "$(dirname "$0")"
ini=${FORGEJO_INI:-$(sed -n 's/^FORGEJO_INI=//p' .env)}
[ -n "$ini" ] || { echo "$0: set FORGEJO_INI in .env to Forgejo's app.ini" >&2; exit 2; }
saved=$(sed -n 's/^IZ_PROXY=//p' .env)
case "${1:-status}" in
on) proxy=$saved ;;
off) proxy= ;;
set) proxy=${2:-} ;;
status)
	now=$(sed -n 's|^http_proxy=http://||p' .env)
	if [ -n "$now" ]; then echo "on: $now"; else echo "off (on would use $saved)"; fi
	echo "forgejo: $(grep -E '^PROXY_(ENABLED|URL)' "$ini" | tr -d ' ' | tr '\n' ' ')"
	exit 0
	;;
*)
	echo "usage: $0 on|off|set HOST:PORT|status" >&2
	exit 2
	;;
esac
if [ -n "$proxy" ] || [ "$1" = set ]; then
	echo "$proxy" | grep -qE '^[A-Za-z0-9.-]+:[0-9]+$' || { echo "$0: want HOST:PORT, got '$proxy'" >&2; exit 2; }
	# A dead proxy would fail every pull: check it before switching.
	curl -s -m 15 -o /dev/null -x "socks5h://$proxy" https://github.com/ ||
		{ echo "$0: no SOCKS5 proxy answers at $proxy" >&2; exit 1; }
	sed -i "s|^IZ_PROXY=.*|IZ_PROXY=$proxy|" .env
fi

url=${proxy:+http://$proxy}
sed -i -e "s|^http_proxy=.*|http_proxy=$url|" -e "s|^https_proxy=.*|https_proxy=$url|" .env
if [ -n "$proxy" ]; then
	host=${proxy%:*}
	# Forgejo is on its own network: the host's localhost is its gateway there.
	case $host in 127.0.0.1 | localhost)
		host=$(docker network inspect forgejo_net -f '{{range .IPAM.Config}}{{.Gateway}}{{end}}') ;;
	esac
	sed -i -e 's/^PROXY_ENABLED *=.*/PROXY_ENABLED = true/' \
		-e "s|^PROXY_URL *=.*|PROXY_URL = socks5h://$host:${proxy##*:}|" "$ini"
else
	sed -i 's/^PROXY_ENABLED *=.*/PROXY_ENABLED = false/' "$ini"
fi
docker restart forgejo >/dev/null
# .env decides, not whatever this shell has exported.
env -u http_proxy -u https_proxy -u no_proxy docker compose up -d scheduler >/dev/null 2>&1
"$0" status
