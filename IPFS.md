# Everything interzone needs, over IPFS

Goal: set up, upgrade or share a Matrix server from scratch when
infamous.g0th.ir, itsjustadream.g0th.ir and mechatok.g0th.ir can't be reached,
by fetching from any server that has the files. Decided 2026-10-30.

## Decisions

- **Private swarm.** A swarm key (`secrets/ipfs-swarm.key`) keeps the public
  IPFS network out; it ships inside interzone, so it is public by design and
  only keeps crawlers away. Private swarms have no QUIC: transports are TCP
  4001 and WebSocket (wss on 443 through Traefik).
- **Entry node:** this machine, for now. Bootstrap addresses are built into
  interzone.
- **Seeding** is asked during setup, with no default, and says what it reveals:
  that the server holds Matrix software, to anyone in the swarm.
- **Integrity doesn't depend on IPFS.** The publish job writes `index.json`
  (the playbook commit, versions, the CID of each part and the SHA-256 of each
  binary) signed with an ed25519 key (`secrets/ipfs-sign.pem`, public half in
  `ipfs-sign.pub`); interzone carries the public key and refuses an unsigned
  index, or one older than the server last used. Any root, from any peer, bundle or USB
  stick, is checked the same way.

## The root (one IPFS directory per publish)

```
index.json, index.json.sig   versions, the playbook commit, the parts' CIDs
packages/                    data/mirror as served at infamous.g0th.ir
git/<org>/<repo>.git         bare repositories, dumb-HTTP clonable (update-server-info)
oci/                         one OCI image layout with every image, both arches,
                             ref names as in zot (path without the upstream host)
bin/                         interzone-linux-{amd64,arm64}, ipfs-linux-{amd64,arm64}
```

`oci` and `packages` are added with `--nocopy` (the filestore), so the
node doesn't hold a second copy: their files only change in the publish
job, just before a new root replaces the old. `packages` (which includes
`go/`, Go and the modules interzone builds with) is `data/ipfs-parts/packages`,
the mirror hard-linked file by file: the package sync replaces files and
never rewrites one, so the linked file keeps the bytes the node reads
until the publish links its successor. A publish therefore writes only
what changed (megabytes), not the 3.7 GB a copy into the node did each
time content first came in. `oci` and `git` are built under `data/ipfs-parts` too.
The newest root is published under the IPNS key `interzone`, and its index
and binaries at `https://infamous.g0th.ir/.ipfs/` (`index.json`,
`index.json.sig`, `root`, `bin/`; hidden, so not part of `packages`).

## On a server

interzone puts the IPFS binary (ipfs, the kubo daemon) in `/opt/interzone`
and runs it as the systemd unit `interzone-ipfs` (user `interzone-ipfs`, repo
`/var/lib/interzone-ipfs`) with the swarm key and the entry nodes. Its API
(45001) and gateway (48080) listen on 127.0.0.1 only.

| Need | Served as |
|---|---|
| OS, Docker CE packages | `http://127.0.0.1:<gw>/ipfs/<root>/packages/...` (the mirror URLs, rebased) |
| Images | `interzone serve-registry`: a registry on 127.0.0.1:45050 (a `systemd-run` unit, `interzone-registry`) reading `oci/` through the gateway; the registry prefix points at it |
| Playbook, roles, PyPI (used where Ansible runs) | the same URLs, through an SSH forward to the server's gateway (direct in local mode) |
| The server-arch interzone for serve-registry | itself if the arch matches, else `bin/` through the gateway |

Docker checks every blob's digest; apt and pacman check upstream signatures;
pip checks the index's hashes; git checks object ids against the signed
commits.

After the deploy, serve-registry stops. With seeding on, the daemon keeps
running (enabled at boot, listening on 4001) and serves what it fetched until
its cache is collected; otherwise it stops and is disabled.

## From scratch

The admin needs interzone (shared out of band, like today). The IPFS binary for
the server comes, in order, from interzone's cache (an offline bundle fills it),
`https://infamous.g0th.ir/.ipfs/bin/` (checked against the signed index),
GitHub's kubo releases, or dist.ipfs.tech (both checked against their .sha512).

## Steps

1. Mirror: the entry node (compose service), keys, the publish job.
2. interzone: `serve-registry` with tests.
3. interzone: the IPFS source: deploy step, tunnels, URL rebasing, index check,
   the seeding question, preflight checks.
4. Bundles carry the IPFS binary; docs (README, wiki EN and FA); release.

1 to 3 and bundles are done (2026-10-30); docs and the release are left.

## Phase 0 (2026-10-30, this machine only)

Two kubo 0.43.1 containers with a swarm key, no bootstrap, no mDNS: connected
over WebSocket, moved a 59 MB image tarball intact; a node without the key is
refused ("failed to negotiate security protocol"). Not tested: reachability
between Iranian networks during throttling.

## End to end (2026-10-30, this machine only)

A fresh node bootstrapped over wss resolved the IPNS name and fetched apt,
PyPI, git (dumb HTTP) and an image through `serve-registry`. The deploy step
itself ran against a throwaway Debian trixie container (systemd and sshd)
over SSH: kubo installed from the HTTPS copy, joined, found the publish,
started the registry and the forwards; git clone, PyPI, the registry and
apt (Debian, Docker) answered through them; after the run the daemon was
stopped and disabled, or kept enabled and listening on 4001 when seeding. A
full playbook run over IPFS hasn't been done yet.
