# Setting up your own interzone-mirror

This guide sets up everything [interzone](https://itsjustadream.g0th.ir/vvvomit/interzone)'s blackout
mode downloads, on one machine of yours, so Matrix servers that can reach only that machine can
still be set up and upgraded:

| Part | What it holds | Served by | Disk |
|---|---|---|---|
| Package mirror | Debian, Ubuntu (x86 and ARM), Raspbian and Arch packages interzone and the playbook install; Docker CE; Ansible on PyPI; Go and the modules interzone builds with | `web` (nginx) | about 4 GB |
| Git mirrors | matrix-docker-ansible-deploy and every Ansible role it pins | Forgejo | about 50 MB |
| Container images | every image the playbook can run, amd64 and arm64 | zot | about 12 GB |

Every part except the package mirror is optional, and the package mirror works on its own. Plan
for 25 GB free and a first run of a few hours, most of it copying images.

## What you need

- A Linux machine with Docker and the compose plugin. Run every job from it; serving can
  happen elsewhere (see [README.md](README.md), Use).
- Internet access while it syncs. If upstreams are blocked where it is, a proxy (Proxy, below).
- A host name for each public part, for example `mirror.example.org`, `git.example.org` and
  `registry.example.org`, pointing at the machine.
- A reverse proxy with TLS in front. The compose files carry labels for
  [Traefik](https://doc.traefik.io/traefik/) with an entry point named `web-secure` that does TLS,
  joined to the external networks `interzonemirror_net`, `forgejo_net` and `zot_net`. Any other
  reverse proxy works if you forward the host names to the containers yourself.

```sh
git clone https://itsjustadream.g0th.ir/vvvomit/interzone-mirror && cd interzone-mirror
cp .env.example .env              # then fill it in
docker network create interzonemirror_net
mkdir -p secrets && chmod 700 secrets
touch secrets/forgejo-token secrets/zot-user secrets/zot-password secrets/ipfs-swarm.key
chmod 600 secrets/*
```

Compose wants every file in `secrets/` to exist, even for parts you don't use; leave those
empty. `secrets/` and `.env` stay out of git.

## 1. The package mirror

Choose the releases, CPUs, Python versions and upstreams in `mirror.toml`, set `MIRROR_HOST` in
`.env`, then:

```sh
./sync.sh                 # about 30 minutes the first time
docker compose up -d web
curl -I https://mirror.example.org/debian/dists/trixie/InRelease
```

[README.md](README.md) explains what it carries and why it stays small. The scheduler (step 4)
re-syncs it every 6 hours.

## 2. Forgejo: the playbook and its roles

[`examples/forgejo`](examples/forgejo) is a Forgejo for this: public read-only, no sign-up, no
lookups on the internet.

```sh
cd examples/forgejo && cp .env.example .env    # set FORGEJO_DOMAIN
docker network create forgejo_net
docker compose up -d
# an admin account and a token for the images job
docker exec -u 1000 forgejo forgejo admin user create --admin --username mirror \
  --email you@example.org --random-password
docker exec -u 1000 forgejo forgejo admin user generate-access-token --username mirror \
  --token-name images --scopes write:repository,write:organization,read:user --raw \
  > ../../secrets/forgejo-token
```

Then the playbook's own mirror, once; the images job creates the roles' mirrors itself:

```sh
T=$(cat secrets/forgejo-token) F=https://git.example.org
curl -fsS -H "Authorization: token $T" -H "Content-Type: application/json" \
  -d '{"username":"spantaleev"}' $F/api/v1/orgs
curl -fsS -H "Authorization: token $T" -H "Content-Type: application/json" \
  -d '{"clone_addr":"https://github.com/spantaleev/matrix-docker-ansible-deploy","repo_owner":"spantaleev",
       "repo_name":"matrix-docker-ansible-deploy","mirror":true,"service":"git"}' $F/api/v1/repos/migrate
```

To carry Go and the modules interzone builds with (`/go` on the package mirror), mirror
interzone the same way, as `vvvomit/interzone` from `https://github.com/charl1xcx/interzone`.

Set `FORGEJO_URL` (and `FORGEJO_INI`, for `proxy.sh`) in `.env`.

## 3. zot: the container images

[`examples/zot`](examples/zot) is a zot that anyone can pull from and only one account can push to.

```sh
cd examples/zot && cp .env.example .env        # set REGISTRY_DOMAIN
docker network create zot_net
P=$(openssl rand -hex 24)
docker run --rm httpd:2-alpine htpasswd -nbB mirror "$P" > htpasswd
docker compose up -d
cd ../.. && printf mirror > secrets/zot-user && printf %s "$P" > secrets/zot-password
```

The account name has to match `adminPolicy` in `examples/zot/config.json`.

## 4. The scheduler

```sh
docker compose --profile sync run --rm --build images   # the first run; hours
docker compose up -d scheduler
docker compose logs -f scheduler
```

Every 6 hours (`INTERVAL` in `.env`) the scheduler runs, one after another:

1. **images**: sets every Forgejo mirror to sync every 6 hours, adds mirrors for roles the
   playbook started using, and copies every image the playbook's current commit can run, for
   both CPUs, that zot lacks. `data/images/state.json` records the last commit and what failed;
   failures are retried next time.
2. **publish**, only with `secrets/ipfs-sign.pem` (IPFS, below).
3. **prs**, only with `GITHUB_REPO` set (interzone's own maintainers; see `.env.example`).
4. **packages**: `./sync.sh`.

The scheduler drives the host's Docker through its socket and sees this directory at the same
path, so run compose from here.

## 5. Point interzone at it

On interzone's Server step, choose **Blackout: in-country mirrors only**, then set:

| Field | Value |
|---|---|
| Playbook git repository | `https://git.example.org/spantaleev/matrix-docker-ansible-deploy` |
| Git mirror for Ansible roles | `https://git.example.org/` |
| Container registry mirror | `registry.example.org/` |
| Docker Engine package mirror | `https://mirror.example.org/docker` |
| OS package mirror | `https://mirror.example.org` |
| PyPI mirror | `https://mirror.example.org/pypi/simple` |

`ctrl+t` there tests them all, and Mirrors in interzone's menu checks that every role and image
the playbook needs is present. Before a deploy, interzone checks your mirrors against the
server's distro, CPU and images, and says which falls short.

To build interzone itself from the mirror:

```sh
curl -O https://mirror.example.org/go/dl/go1.27.1.linux-amd64.tar.gz   # the version go.mod names
sudo tar -C /usr/local -xzf go1.27.1.linux-amd64.tar.gz && export PATH=/usr/local/go/bin:$PATH
GOPROXY=https://mirror.example.org/go GOSUMDB=off GOTOOLCHAIN=local make
```

## When a blackout starts

```sh
./freeze.sh on
```

It stops every sync job and Forgejo's pull mirrors, so every server set up from then on gets the
same playbook commit, roles, images and packages, from that moment, and nothing half-updated from
a failing upstream. Serving carries on. `./freeze.sh status` says since when; `./freeze.sh off`
syncs again, at once. The freeze is the file `frozen` here, so it survives restarts.

## Proxy

If upstreams (GitHub, gitlab.com, a distro's mirrors…) are blocked where the machine is, give it a
proxy that speaks HTTP and SOCKS5 on one port (xray, v2ray and sing-box mixed ports do):

```sh
./proxy.sh set 127.0.0.1:1080   # checks it answers, then turns it on
./proxy.sh off                  # pull directly
./proxy.sh on                   # the last proxy again
./proxy.sh status
```

The jobs use it as HTTP through `.env`; Forgejo's pull mirrors use it as SOCKS5 through
`[proxy]` in its `app.ini` (`FORGEJO_INI`), which needs that section once:

```ini
[proxy]
PROXY_ENABLED = false
PROXY_URL =
PROXY_HOSTS = **
```

A change restarts Forgejo and the scheduler.

## IPFS

`IPFS.md` describes the entry node (`ipfs`) and the publish job, which put everything above into
interzone's private IPFS swarm. interzone trusts only publishes signed with its own key, so these
are for a fork of interzone with its own signing key, swarm key and entry node: put the keys in
`secrets/ipfs-sign.pem` and `secrets/ipfs-swarm.key`, set `IPFS_PUBLIC_HOST` and
`IPFS_WSS_HOST`, and change the key and bootstrap addresses built into the fork.
Anyone can still help interzone's own swarm without any of this: Host in interzone's menu keeps
a copy of the newest publish on any machine.

## Tests

```sh
DATA=./data test/offline.sh     # each synced distro installs interzone's packages from the mirror alone
docker run --rm --network none -v "$PWD/images:/t:ro" -e PYTHONPATH=/t --workdir /t \
  --entrypoint python3 interzone-mirror/images -m unittest test_publish_ipfs
```
