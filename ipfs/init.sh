#!/bin/sh
# Runs before every start of the entry node (kubo's /container-init.d).
# A private swarm: no public bootstrap, no AutoConf lookups, no mDNS, and the
# transports a swarm key allows (TCP; WebSocket for wss through Traefik).
set -e
ipfs bootstrap rm --all >/dev/null
ipfs config --json AutoConf.Enabled false
ipfs config --json AutoTLS.Enabled false
ipfs config --json DNS.Resolvers '{}'
ipfs config --json Routing.DelegatedRouters '[]'
ipfs config --json Ipns.DelegatedPublishers '[]'
ipfs config Routing.Type dhtserver
ipfs config --json Discovery.MDNS.Enabled false
ipfs config --json Swarm.Transports.Network.Websocket true
ipfs config --json Addresses.Swarm '["/ip4/0.0.0.0/tcp/4001", "/ip4/0.0.0.0/tcp/4002/ws"]'
ipfs config --json Addresses.Announce "[\"/dns4/$PUBLIC_HOST/tcp/4001\", \"/dns4/$WSS_HOST/tcp/443/wss\"]"
# The publish job adds the mirror and the image layout in place (--nocopy).
ipfs config --json Experimental.FilestoreEnabled true
ipfs key list | grep -qx interzone || ipfs key gen interzone >/dev/null
