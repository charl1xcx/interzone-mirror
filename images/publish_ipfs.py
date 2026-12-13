"""Publishes everything interzone needs to its IPFS swarm (see IPFS.md).

    publish_ipfs.py

Runs after the images job, from what it left: the playbook checked out at
its commit with the roles, and the list of images. Builds the parts

    packages  /srv/mirror, hard-linked file by file      (added in place), with
              go/, the Go modules and toolchain interzone builds with
    oci       one OCI layout with every image, from zot   (added in place)
    git       the playbook and its roles, dumb-HTTP clonable
    bin       interzone's latest release and kubo, both arches (also
              served at https://<mirror>/.ipfs/bin/)

adds each to the entry node (a part whose files haven't changed keeps its
CID and isn't read again), signs index.json, and points the IPNS name
`interzone` and https://<mirror>/.ipfs/ at the new root.
"""
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from urllib.request import build_opener

from cryptography.hazmat.primitives.serialization import load_pem_private_key

from apps import update_apps
from go_proxy import update_go
from mdad_images import (FORGEJO, PLAYBOOK, REGISTRY, STATE, WORK, api, direct, git, log, requirements,
                         secret, split, zot_authfile)

KUBO = os.environ.get("KUBO_VERSION", "v0.43.1")
ARCHES = ("amd64", "arm64")
SRV = Path("/srv")
PARTS = SRV / "ipfs-parts"
OCI = PARTS / "oci"
PACKAGES = PARTS / "packages"
LAST = PARTS / "last.json"
PUBLIC = SRV / "mirror" / ".ipfs"  # hidden, so not part of packages
MFS = "/interzone"


API = os.environ.get("IPFS_API", "/ip4/127.0.0.1/tcp/5001")


def ipfs(*args, data=None, check=True):
    r = subprocess.run(["ipfs", "--api", API, *args], capture_output=True, input=data)
    if check and r.returncode:
        raise RuntimeError(f"ipfs {args[0]} {args[1] if len(args) > 1 else ''}: {r.stderr.decode().strip()}")
    return r.stdout.decode().strip()


def fingerprint(path):
    """Changes when any file under path (hidden ones aside) does."""
    h = hashlib.sha256()
    for d, dirs, files in sorted(os.walk(path)):
        dirs[:] = sorted(x for x in dirs if not x.startswith("."))
        for f in sorted(x for x in files if not x.startswith(".")):
            st = os.lstat(os.path.join(d, f))
            h.update(f"{os.path.relpath(os.path.join(d, f), path)}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
    return h.hexdigest()


def stale_blocks(listing, since):
    """Blocks in `filestore ls --file-order` output whose file is gone or
    too short, and the blocks of files changed after `since` (ctime), which
    need hashing to tell. Paths are the node's, relative to /data."""
    bad, check, seen = [], [], {}
    for line in listing.splitlines():
        cid, size, path, offset = line.split()
        if path not in seen:
            try:
                seen[path] = os.stat(SRV.parent / path)
            except OSError:
                seen[path] = None
        st = seen[path]
        if st is None or st.st_size < int(offset) + int(size):
            bad.append(cid)
        elif since is None or st.st_ctime > since:
            check.append(cid)
    return bad, check


def drop_stale():
    """Forgets filestore blocks whose file changed or went away since it
    was added (the package sync replaces files); kubo refuses to add a file
    over a stale reference. Hashing all of it took two hours of the node's
    CPU, so only files changed since the last publish are hashed: OCI blobs
    are named by their hash and never change, they only go away. Pins hold
    stale blocks, so they all go first (the new root is pinned before
    anything is collected)."""
    since = LAST.stat().st_ctime if LAST.exists() else None
    bad, check = stale_blocks(ipfs("filestore", "ls", "--file-order"), since)
    for i in range(0, len(check), 500):
        out = ipfs("filestore", "verify", *check[i:i + 500], check=False)
        bad += [l.split()[1] for l in out.splitlines() if l.split() and l.split()[0] != "ok"]
    log(f"filestore: {len(bad)} stale blocks, {len(check)} hashed to check")
    if not bad:
        return
    unpin_all()
    for i in range(0, len(bad), 500):
        ipfs("block", "rm", "--force", "--quiet", *bad[i:i + 500], check=False)


def unpin_all(keep=None):
    """Only the publish pins on this node; a failed one used to leave its
    root pinned, holding stale blocks no run could drop."""
    for line in ipfs("pin", "ls", "--type=recursive", "-q").splitlines():
        if line != keep:
            ipfs("pin", "rm", line, check=False)


def add(name, path, last, nocopy=False):
    fp = fingerprint(path)
    if last.get(name, {}).get("fp") == fp and last[name].get("nocopy", True) == nocopy:
        return last[name]
    if nocopy:  # the node's view of /srv
        path = Path("/data/srv") / path.relative_to(SRV)
    cid = ipfs("add", "-r", "-Q", "--pin=false", "--cid-version=1", *(["--nocopy"] if nocopy else []), str(path))
    log(f"{name}: {cid}")
    return {"cid": cid, "fp": fp, "nocopy": nocopy}


def link_packages():
    """Brings PACKAGES up to the mirror with hard links: no second copy on
    disk, and, as the sync only ever replaces files (never rewrites one),
    a file here keeps the bytes the node references (--nocopy) until the
    next publish links its successor."""
    src, want = SRV / "mirror", set()
    for d, dirs, files in os.walk(src):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        rel = Path(d).relative_to(src)
        want.add(rel)
        (PACKAGES / rel).mkdir(parents=True, exist_ok=True)
        for f in files:
            if f.startswith(".") or f.endswith(".part"):
                continue
            want.add(rel / f)
            t = PACKAGES / rel / f
            if not (t.exists() and os.path.samefile(src / rel / f, t)):
                t.unlink(missing_ok=True)
                os.link(src / rel / f, t)
    for d, dirs, files in os.walk(PACKAGES, topdown=False):
        rel = Path(d).relative_to(PACKAGES)
        for f in files:
            if rel / f not in want:
                os.unlink(Path(d) / f)
        if rel not in want:
            os.rmdir(d)


# ---------------------------------------------------------------- oci

def blob(digest):
    return OCI / "blobs" / "sha256" / digest.removeprefix("sha256:")


def update_oci(refs):
    """Copies every image into the layout (skopeo reuses blobs it has),
    then drops refs and blobs the current images no longer use."""
    authfile, failed = zot_authfile(), []
    try:
        for ref in refs:
            _, path, tag = split(ref)
            r = subprocess.run(["skopeo", "copy", "--quiet", "--all", "--src-authfile", authfile,
                                "--src-tls-verify=false", f"docker://{REGISTRY}/{path}:{tag}", f"oci:{OCI}:{path}:{tag}"],
                               capture_output=True, text=True)
            if r.returncode:
                failed.append(ref)
                log(f"  ! {ref}: {r.stderr.strip().splitlines()[-1] if r.stderr.strip() else 'copy failed'}")
    finally:
        os.unlink(authfile)
    want = {f"{split(r)[1]}:{split(r)[2]}" for r in refs}
    index = json.loads((OCI / "index.json").read_text())
    index["manifests"] = [m for m in index["manifests"]
                          if m.get("annotations", {}).get("org.opencontainers.image.ref.name") in want]
    (OCI / "index.json").write_text(json.dumps(index))
    keep, todo = set(), [m["digest"] for m in index["manifests"]]
    while todo:
        d = todo.pop()
        if d in keep or not blob(d).exists():
            continue
        keep.add(d)
        if blob(d).stat().st_size < 4 << 20:
            try:
                m = json.loads(blob(d).read_bytes())
            except ValueError:
                continue  # a layer
            if isinstance(m, dict):
                todo += [x["digest"] for x in m.get("manifests", []) + m.get("layers", []) + [m.get("config") or {}]
                         if isinstance(x, dict) and "digest" in x]
    dropped = 0
    for f in (OCI / "blobs" / "sha256").iterdir():
        if "sha256:" + f.name not in keep:
            f.unlink()
            dropped += 1
    log(f"oci: {len(index['manifests'])} images, {len(keep)} blobs" + (f", {dropped} dropped" if dropped else "")
        + (f", {len(failed)} failed" if failed else ""))
    return failed


# ---------------------------------------------------------------- git

def update_git(playbook):
    """Bare mirrors of the playbook and its roles, as Forgejo has them."""
    repos = [PLAYBOOK] + [f"{o}/{r}" for o, r, _, _ in requirements(playbook)]
    for full in repos:
        dest = PARTS / "git" / f"{full}.git"
        if not dest.is_dir():
            dest.parent.mkdir(parents=True, exist_ok=True)
            git("clone", "-q", "--mirror", f"{FORGEJO}/{full}.git", str(dest))
        else:
            git("remote", "update", "--prune", cwd=dest)
        git("gc", "--auto", "-q", cwd=dest)
        git("update-server-info", cwd=dest)  # what dumb HTTP clones read
    log(f"git: {len(repos)} repositories")


# ---------------------------------------------------------------- bin

def download(opener, url):
    with opener.open(url, timeout=600) as r:
        return r.read()


def update_bin():
    """interzone's latest release and kubo, for both arches; returns the
    interzone version."""
    out = PUBLIC / "bin"  # served over HTTPS too, for servers without IPFS yet
    out.mkdir(parents=True, exist_ok=True)
    rel = api("GET", "/repos/vvvomit/interzone/releases/latest")
    if not ((out / "interzone.version").exists() and (out / "interzone.version").read_text() == rel["tag_name"]):
        for a in rel["assets"]:
            if a["name"] in [f"interzone-linux-{x}" for x in ARCHES] + ["SHA256SUMS"]:
                (out / a["name"]).write_bytes(download(direct, a["browser_download_url"]))
        sums = dict(reversed(l.split()) for l in (out / "SHA256SUMS").read_text().splitlines() if l.strip())
        for x in ARCHES:
            if hashlib.sha256((out / f"interzone-linux-{x}").read_bytes()).hexdigest() != sums[f"interzone-linux-{x}"]:
                raise RuntimeError(f"interzone-linux-{x} doesn't match its SHA256SUMS")
        (out / "interzone.version").write_text(rel["tag_name"])
    if not ((out / "kubo.version").exists() and (out / "kubo.version").read_text() == KUBO):
        web = build_opener()  # through the proxy
        for x in ARCHES:
            url = f"https://github.com/ipfs/kubo/releases/download/{KUBO}/kubo_{KUBO}_linux-{x}.tar.gz"
            tgz = download(web, url)
            if hashlib.sha512(tgz).hexdigest() != download(web, url + ".sha512").split()[0].decode():
                raise RuntimeError(f"{url} doesn't match its .sha512")
            tmp = out / f".kubo-{x}.tar.gz"
            tmp.write_bytes(tgz)
            with tarfile.open(tmp) as t:
                (out / f"ipfs-linux-{x}").write_bytes(t.extractfile("kubo/ipfs").read())
            tmp.unlink()
            os.chmod(out / f"ipfs-linux-{x}", 0o755)
        (out / "kubo.version").write_text(KUBO)
    for x in ARCHES:
        os.chmod(out / f"interzone-linux-{x}", 0o755)
    return rel["tag_name"]


# ---------------------------------------------------------------- main

def main():
    state = json.loads(STATE.read_text())
    if state.get("commit") is None or "refs" not in state:
        log("the images job hasn't run yet")
        return 1
    last = json.loads(LAST.read_text()) if LAST.exists() else {}
    OCI.mkdir(parents=True, exist_ok=True)
    playbook = WORK / "playbook"

    failed = update_oci(state["refs"])
    update_git(playbook)
    version = update_bin()
    try:
        failed += update_go()  # under packages, so it's published with them
    except Exception as e:
        log(f"go: {e}")
        failed.append("go modules")
    try:
        failed += update_apps()  # under packages too
    except Exception as e:
        log(f"apps: {e}")
        failed.append("android apps")
    link_packages()
    drop_stale()
    # packages and oci are read in place: they only change here, just before
    # a new publish replaces the old.
    parts = {"packages": add("packages", PACKAGES, last, nocopy=True),
             "oci": add("oci", OCI, last, nocopy=True),
             "git": add("git", PARTS / "git", last),
             "bin": add("bin", PUBLIC / "bin", last)}
    cids = {k: v["cid"] for k, v in parts.items()}
    if cids == last.get("cids") and state["commit"] == last.get("commit"):
        log(f"unchanged: {last['root']}")
        return 1 if failed else 0

    index = json.dumps({
        "version": int(time.time()),
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "playbook": {"repo": PLAYBOOK, "commit": state["commit"]},
        "interzone": version,
        "kubo": KUBO,
        "parts": cids,
        "bin": {f.name: hashlib.sha256(f.read_bytes()).hexdigest()
                for f in sorted((PUBLIC / "bin").iterdir()) if not f.name.startswith(".")},
    }, indent=1).encode() + b"\n"
    key = load_pem_private_key(Path("/run/secrets/ipfs_sign").read_bytes(), None)
    sig = base64.b64encode(key.sign(index)) + b"\n"

    ipfs("files", "rm", "-r", MFS + ".next", check=False)
    ipfs("files", "mkdir", "--cid-version=1", MFS + ".next")
    for name, cid in cids.items():
        ipfs("files", "cp", f"/ipfs/{cid}", f"{MFS}.next/{name}")
    ipfs("files", "write", "--create", "--cid-version=1", f"{MFS}.next/index.json", data=index)
    ipfs("files", "write", "--create", "--cid-version=1", f"{MFS}.next/index.json.sig", data=sig)
    root = ipfs("files", "stat", "--hash", MFS + ".next")
    ipfs("pin", "add", "-r", root)
    ipfs("name", "publish", "--key=interzone", "--allow-offline", "--lifetime=168h", "--ttl=10m", "-Q", f"/ipfs/{root}")
    PUBLIC.mkdir(exist_ok=True)
    (PUBLIC / "index.json").write_bytes(index)
    (PUBLIC / "index.json.sig").write_bytes(sig)
    (PUBLIC / "root").write_text(root + "\n")
    unpin_all(keep=root)
    ipfs("repo", "gc", "-q")
    ipfs("files", "rm", "-r", MFS, check=False)
    ipfs("files", "mv", MFS + ".next", MFS)
    LAST.write_text(json.dumps({**parts, "cids": cids, "commit": state["commit"], "root": root}, indent=1))
    log(f"published {root} (interzone {version}, playbook {state['commit'][:12]})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
