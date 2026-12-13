"""Keeps the git mirrors and the image registry in step with
matrix-docker-ansible-deploy.

    mdad_images.py

Every run:
  1. makes every Forgejo pull mirror re-sync every 6 hours, and creates
     mirrors for roles that requirements.yml names but Forgejo lacks
     (interzone rewrites github.com/<org>/<repo> to <forgejo>/<org>/<repo>);
  2. syncs the playbook's mirror now and, if its commit changed, every role
     mirror too;
  3. checks the playbook and its roles out at that commit, lists every
     image they can run (list_mdad_images.py, amd64 and arm64), and copies
     each tag the registry lacks, for every architecture, from upstream to
     <registry>/<path without the upstream host>, which is what
     matrix_container_global_registry_prefix_override expects.

Images in EXCLUDED are left out, and deleted from the registry.

Tags without a digit (latest, main) move, so those are re-copied when
upstream's digest differs. Images that fail are retried on the next run.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import yaml

FORGEJO = (os.environ.get("FORGEJO_URL") or sys.exit("FORGEJO_URL isn't set: see .env.example")).rstrip("/")
PLAYBOOK = os.environ.get("PLAYBOOK_REPO", "spantaleev/matrix-docker-ansible-deploy")
BRANCH = os.environ.get("PLAYBOOK_BRANCH", "master")
REGISTRY = os.environ.get("REGISTRY", "127.0.0.1:5000")
INTERVAL = os.environ.get("MIRROR_INTERVAL", "6h")
WORKERS = int(os.environ.get("WORKERS", "3"))
ARCHES = os.environ.get("ARCHES", "amd64 arm64").split()
WORK = Path(os.environ.get("IZM_IMAGES", "/srv/images"))
STATE = WORK / "state.json"
SECRETS = Path("/run/secrets")
LISTER = Path(__file__).with_name("list_mdad_images.py")

# Forgejo and the registry are ours: never send them through a proxy.
direct = build_opener(ProxyHandler({}))


def log(*a):
    print(*a, flush=True)


def secret(name):
    return (SECRETS / name).read_text().rstrip("\n")


def api(method, path, body=None):
    """Calls the Forgejo API; None for 404."""
    req = Request(FORGEJO + "/api/v1" + path, method=method,
                  data=None if body is None else json.dumps(body).encode(),
                  headers={"Authorization": "token " + secret("forgejo_token"),
                           "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with direct.open(req, timeout=300) as r:
            text = r.read()
            return json.loads(text) if text else None
    except HTTPError as e:
        if e.code == 404:
            return None
        raise RuntimeError(f"{method} {path}: HTTP {e.code} {e.read()[:300]!r}") from None


def git(*args, cwd=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.DEVNULL)


# ---------------------------------------------------------------- git mirrors

def requirements(playbook_dir):
    """(org, repo, version, role name) for every github role the playbook uses."""
    out = []
    for r in yaml.safe_load((playbook_dir / "requirements.yml").read_text()) or []:
        m = re.match(r"(?:git\+)?https://github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$", r.get("src", ""))
        if not m:
            log(f"! skipping role {r.get('src')}: only github.com roles are mirrored")
            continue
        out.append((m[1], m[2], str(r.get("version", "")), r.get("name") or m[2]))
    return out


def all_repos():
    page, out = 1, []
    while True:
        d = api("GET", f"/repos/search?limit=50&page={page}")
        out += d["data"]
        if len(d["data"]) < 50:
            return out
        page += 1


def ensure_mirror(org, repo):
    """Creates a pull mirror of github.com/org/repo if Forgejo lacks it."""
    if api("GET", f"/repos/{org}/{repo}") is not None:
        return False
    if api("GET", f"/orgs/{org}") is None:
        api("POST", "/orgs", {"username": org, "visibility": "public"})
        log(f"created organization {org}")
    api("POST", "/repos/migrate", {
        "clone_addr": f"https://github.com/{org}/{repo}.git", "repo_owner": org, "repo_name": repo,
        "mirror": True, "mirror_interval": INTERVAL, "service": "git"})
    log(f"created mirror {org}/{repo}")
    return True


def set_intervals():
    changed = 0
    for r in all_repos():
        if r["mirror"] and r.get("mirror_interval") != want_interval():
            api("PATCH", f"/repos/{r['full_name']}", {"mirror_interval": INTERVAL})
            changed += 1
    if changed:
        log(f"set {changed} mirrors to sync every {INTERVAL}")


def pause_mirrors(pause):
    """Stops every pull mirror's periodic sync (Forgejo reads 0 as off), or
    restores INTERVAL; freeze.sh calls this."""
    n = 0
    for r in all_repos():
        if r["mirror"]:
            api("PATCH", f"/repos/{r['full_name']}", {"mirror_interval": "0" if pause else INTERVAL})
            n += 1
    log(f"{n} mirrors " + ("paused" if pause else f"sync every {INTERVAL} again"))


def want_interval():
    """INTERVAL as Forgejo prints it: 30m -> 30m0s, 8h -> 8h0m0s."""
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", INTERVAL)
    h, mi, s = (int(x or 0) for x in m.groups())
    return (f"{h}h" if h else "") + f"{mi}m{s}s"


def sync_now(full_name, wait=180):
    """Asks Forgejo to sync a mirror and waits until it has."""
    before = (api("GET", f"/repos/{full_name}") or {}).get("mirror_updated")
    api("POST", f"/repos/{full_name}/mirror-sync")
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(5)
        if (api("GET", f"/repos/{full_name}") or {}).get("mirror_updated") != before:
            return True
    log(f"! {full_name} didn't finish syncing within {wait}s; using what Forgejo has")
    return False


def checkout(url, dest, ref):
    """Fetches url into dest and checks out ref (a branch, tag or commit)."""
    if not (dest / ".git").is_dir():
        shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir(parents=True)
        git("init", "-q", cwd=dest)
        git("remote", "add", "origin", url, cwd=dest)
    git("fetch", "-q", "--tags", "--force", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*", cwd=dest)
    git("checkout", "-q", "--force", "--detach", ref if ref else "origin/HEAD", cwd=dest)
    git("clean", "-q", "-fdx", "-e", "roles/galaxy", cwd=dest)


# ---------------------------------------------------------------- images

def list_images(playbook_dir):
    refs = set()
    for arch in ARCHES:
        out = subprocess.run([sys.executable, str(LISTER), str(playbook_dir), "--arch", arch],
                             check=True, capture_output=True, text=True)
        refs.update(l.strip() for l in out.stdout.splitlines() if l.strip())
        log(f"{arch}: {out.stderr.strip().splitlines()[0] if out.stderr.strip() else ''}")
    return sorted(refs)


def split(ref):
    """docker.io/matrixdotorg/synapse:v1 -> (docker://docker.io/matrixdotorg/synapse:v1,
    matrixdotorg/synapse, v1); docker.io/postgres:18 -> (…/library/postgres:18, postgres, 18)."""
    name, tag = ref.rsplit(":", 1)
    first = name.split("/", 1)[0]
    if "/" in name and ("." in first or ":" in first or first == "localhost"):
        host, path = name.split("/", 1)
    else:
        host, path = "docker.io", name
    if host in ("index.docker.io", "registry-1.docker.io"):
        host = "docker.io"
    if host == "docker.io" and "/" not in path:
        path = "library/" + path
    dest = path.removeprefix("library/") if host == "docker.io" else path
    return f"docker://{host}/{path}:{tag}", dest, tag


ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"])


def local_digest(path, tag):
    """The digest the registry has for path:tag, or None."""
    req = Request(f"http://{REGISTRY}/v2/{path}/manifests/{urllib.parse.quote(tag)}", method="HEAD",
                  headers={"Accept": ACCEPT})
    try:
        with direct.open(req, timeout=30) as r:
            return r.headers.get("Docker-Content-Digest") or "present"
    except HTTPError:
        return None


def upstream_digest(src):
    r = subprocess.run(["skopeo", "inspect", "--raw", "--retry-times", "3", src], capture_output=True)
    return "sha256:" + hashlib.sha256(r.stdout).hexdigest() if r.returncode == 0 else None


def mutable(tag):
    """Tags like latest or main move; version tags (v1.2, 18-alpine) don't."""
    return not any(c.isdigit() for c in tag)


def needs_copy(ref, digests):
    """Whether ref is missing, or is a moving tag upstream has changed
    since it was copied. digests holds upstream's digest at copy time:
    the registry's own differs, since copies are staged as OCI."""
    src, path, tag = split(ref)
    if local_digest(path, tag) is None:
        return True
    if mutable(tag):
        new = upstream_digest(src)
        return new is not None and new != digests.get(ref)
    return False


def copy(ref, authfile):
    """Downloads ref to disk, then pushes it: streaming a slow upstream
    straight into zot leaves the upload idle until zot drops it."""
    src, path, tag = split(ref)
    stage = Path(tempfile.mkdtemp(dir=WORK / "stage"))
    try:
        subprocess.run(["skopeo", "copy", "--quiet", "--all", "--retry-times", "3", src, f"oci:{stage}:x"],
                       check=True, capture_output=True, text=True)
        for attempt in range(3):
            r = subprocess.run(["skopeo", "copy", "--quiet", "--all", "--retry-times", "3",
                                "--dest-authfile", authfile, "--dest-tls-verify=false",
                                f"oci:{stage}:x", f"docker://{REGISTRY}/{path}:{tag}"],
                               capture_output=True, text=True)
            if r.returncode == 0:
                return None
            time.sleep(5)
        return r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "push failed"
    except subprocess.CalledProcessError as e:
        return e.stderr.strip().splitlines()[-1] if e.stderr and e.stderr.strip() else "download failed"
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def zot_authfile():
    """A 0600 skopeo auth file for the registry; the caller deletes it."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        os.chmod(f.name, 0o600)
        auth = base64.b64encode(f"{secret('zot_user')}:{secret('zot_password')}".encode()).decode()
        json.dump({"auths": {REGISTRY: {"auth": auth}}}, f)
        return f.name


# Images left out of the registry and the IPFS publish (paths as in the
# registry: upstream host dropped). Already-copied tags are deleted from zot.
EXCLUDED = {
    "mautrix/bluesky", "mautrix/googlechat", "mautrix/gvoice", "mautrix/linkedin", "beeper/linkedin",
    "mautrix/meta", "mautrix/slack", "cactuscomments/cactus-appservice", "crispyduck/beeper-line",
    "icewind1991/mx-puppet-steam", "matrix-org/rageshake", "xangelix-pub/matrix/mx-puppet-groupme",
    "lxduo/matrix-wechat-agent", "lxduo/matrix-wechat", "jasonlaguidice/imessage", "jasonlaguidice/matrix-steam-bridge",
}


# Images interzone runs itself, besides the playbook's (backup buddies,
# internal/deploy/buddy.go); keep in step with its tags.
EXTRA = {"docker.io/restic/restic:0.20.0", "docker.io/restic/rest-server:0.15.0"}


def drop_excluded():
    """Deletes every tag of an excluded image from the registry; zot's GC
    frees the blobs."""
    authfile, n = zot_authfile(), 0
    try:
        for path in sorted(EXCLUDED):
            r = subprocess.run(["skopeo", "list-tags", "--authfile", authfile, "--tls-verify=false",
                                f"docker://{REGISTRY}/{path}"], capture_output=True, text=True)
            if r.returncode:
                continue  # not in the registry
            for tag in json.loads(r.stdout).get("Tags") or []:
                d = subprocess.run(["skopeo", "delete", "--authfile", authfile, "--tls-verify=false",
                                    f"docker://{REGISTRY}/{path}:{tag}"], capture_output=True, text=True)
                if d.returncode:
                    log(f"  ! deleting {path}:{tag}: {d.stderr.strip()}")
                else:
                    n += 1
    finally:
        os.unlink(authfile)
    if n:
        log(f"deleted {n} excluded tags from {REGISTRY}")


def mirror_images(refs, digests):
    """Copies what needs copying; returns the refs that failed and records
    the upstream digest of each moving tag copied in digests."""
    with ThreadPoolExecutor(8) as pool:
        missing = [ref for ref, need in zip(refs, pool.map(lambda r: needs_copy(r, digests), refs)) if need]
    log(f"{len(refs)} images, {len(missing)} missing or outdated in {REGISTRY}")
    if not missing:
        return []
    shutil.rmtree(WORK / "stage", ignore_errors=True)
    (WORK / "stage").mkdir(parents=True)
    authfile = zot_authfile()
    failed = []
    try:
        def one(ref):
            before = upstream_digest(split(ref)[0]) if mutable(split(ref)[2]) else None
            err = copy(ref, authfile)
            if err is None and before:
                digests[ref] = before
            log(f"  {'copied' if err is None else 'FAILED'} {ref}" + (f": {err}" if err else ""))
            return ref, err
        with ThreadPoolExecutor(WORKERS) as pool:
            failed = [ref for ref, err in pool.map(one, missing) if err]
    finally:
        os.unlink(authfile)
    return failed


# ---------------------------------------------------------------- main

def main():
    WORK.mkdir(parents=True, exist_ok=True)
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    set_intervals()
    sync_now(PLAYBOOK)
    head = api("GET", f"/repos/{PLAYBOOK}/branches/{BRANCH}")["commit"]["id"]
    changed = head != state.get("commit")
    log(f"{PLAYBOOK} at {head[:12]}" + (f" (was {state['commit'][:12]})" if changed and state.get("commit") else
                                        " (unchanged)" if not changed else ""))

    playbook = WORK / "playbook"
    checkout(f"{FORGEJO}/{PLAYBOOK}.git", playbook, head)
    roles = requirements(playbook)
    created = [f"{o}/{r}" for o, r, _, _ in roles if ensure_mirror(o, r)]
    # Roles that failed last time need a fresh sync even if the playbook commit
    # is unchanged: otherwise they only recover at the next 6-hourly mirror sync.
    stale = {f[len("role "):].rpartition("@")[0] for f in state.get("failed", []) if f.startswith("role ")}
    to_sync = [f"{o}/{r}" for o, r, _, _ in roles
               if f"{o}/{r}" not in created and (changed or f"{o}/{r}" in stale)]
    if to_sync:
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(sync_now, to_sync))
    failed = []
    for org, repo, version, name in roles:
        url, dest = f"{FORGEJO}/{org}/{repo}.git", playbook / "roles/galaxy" / name
        try:
            try:
                checkout(url, dest, version)
            except subprocess.CalledProcessError:
                # Forgejo's copy may predate the tag (sync raced or timed out):
                # sync this one mirror again, with more patience, and retry once.
                log(f"  {org}/{repo}: {version or 'default branch'} not on Forgejo yet, re-syncing")
                sync_now(f"{org}/{repo}", wait=300)
                checkout(url, dest, version)
        except subprocess.CalledProcessError:
            log(f"! role {name}: {org}/{repo} has no {version or 'default branch'} on Forgejo, even after a re-sync")
            failed.append(f"role {org}/{repo}@{version}")
    log(f"checked out {len(roles) - len(failed)} of {len(roles)} roles")

    digests = state.get("digests", {})
    refs = [r for r in sorted(set(list_images(playbook)) | EXTRA) if split(r)[1] not in EXCLUDED]
    drop_excluded()
    failed += mirror_images(refs, digests)
    STATE.write_text(json.dumps({"commit": head, "failed": failed, "digests": digests, "refs": refs, "checked": time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, indent=1))
    log(f"done: {len(failed)} failed" + (", retrying next run" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
