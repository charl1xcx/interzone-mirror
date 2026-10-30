"""interzone-mirror: a package mirror holding only what interzone needs.

    izmirror.py plan    copy the upstream indexes to /srv/staging and write
                        what each resolver should resolve to /srv/plan
    izmirror.py fetch   download the packages the resolvers listed, build the
                        PyPI index, move the indexes into /srv/mirror and
                        prune files nothing needs any more

The resolvers (resolve/resolve.sh) run between the two, each in a container
of its distro, and list the packages with all their dependencies.
"""
import bz2
import email.utils
import gzip
import hashlib
import html
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

SRV = Path(os.environ.get("IZM_ROOT", "/srv"))
LIVE, STAGE, PLAN = SRV / "mirror", SRV / "staging", SRV / "plan"
STATE = SRV / "state.json"
CONFIG = Path(os.environ.get("IZM_CONFIG", "/etc/izmirror/mirror.toml"))
UA = "interzone-mirror/1"

# What interzone and matrix-docker-ansible-deploy install on a server, per
# package manager. Each string is resolved on its own, so alternatives that
# conflict (ntp and systemd-timesyncd) go in separate strings. Names starting
# with "?" are skipped quietly where the release doesn't have them.
DOCKER = "docker-ce docker-ce-cli docker-ce-rootless-extras containerd.io docker-buildx-plugin docker-compose-plugin"
NEEDS = {
    "apt": [DOCKER + " ca-certificates python3 python3-apt python3-debian python3-docker fuse openssl git",
            "?systemd-timesyncd", "?ntp"],
    "archlinux": ["docker docker-compose python python-docker fuse3 openssl git systemd"],
}
# The packages a server already has, which installing the ones above can
# upgrade. APT plans add the required and important packages instead.
BASE = {
    "archlinux": "base",
}

# Index files, which are published after everything they refer to.
TOP = re.compile(r"(^|/)(InRelease|Release|Release\.gpg|[^/]+\.db(\.sig)?)$")
COMPRESSIONS = ["xz", "bz2", "lzma", "gz", "lz4", "zst", ""]  # APT's order of preference


def log(*a):
    print(*a, flush=True)


def warn(msg):
    log("! " + msg)


class Config:
    def __init__(self, path):
        with open(path, "rb") as f:
            c = tomllib.load(f)
        self.raw = c
        self.up = c["upstreams"]
        self.keep_days = c.get("mirror", {}).get("keep_days", 7)
        self.workers = c.get("mirror", {}).get("workers", 8)

    def get(self, section, key, default=None):
        return self.raw.get(section, {}).get(key, default)

    def upstream(self, rel):
        """The upstream URL of a path in the mirror."""
        root, _, rest = rel.partition("/")
        if root not in self.up:
            raise KeyError(f"no upstream for {root}")
        return self.up[root].rstrip("/") + "/" + urllib.parse.quote(rest, safe="/+~:@")


# ---------------------------------------------------------------- systems

@dataclass
class Apt:
    tree: str  # path in the mirror: debian, docker/debian…
    suite: str
    components: list


@dataclass
class Pac:
    path: str  # archlinux/core/os/x86_64
    name: str  # core


@dataclass
class System:
    """One release on one CPU, resolved by one resolver."""
    name: str
    resolver: str  # apt or archlinux
    arch: str
    release: str
    repos: list
    groups: list = field(default_factory=list)


def systems(cfg):
    out = []
    apt_extra = " ".join(cfg.get("extra", "apt", []))
    for distro in ("debian", "ubuntu", "raspbian"):
        for rel in cfg.get("apt", distro, []):
            arches = ["armhf"] if distro == "raspbian" else cfg.get("apt", "arches", ["amd64"])
            for arch in arches:
                if distro == "debian":
                    comps = ["main", "contrib", "non-free"] + (["non-free-firmware"] if rel != "bullseye" else [])
                    repos = [Apt("debian", rel, comps), Apt("debian", rel + "-updates", comps),
                             Apt("debian-security", rel + "-security", comps)]
                elif distro == "ubuntu":
                    tree = "ubuntu" if arch in ("amd64", "i386") else "ubuntu-ports"
                    comps = ["main", "restricted", "universe", "multiverse"]
                    repos = [Apt(tree, rel + s, comps) for s in ("", "-updates", "-backports", "-security")]
                else:
                    repos = [Apt("raspbian", rel, ["main", "contrib", "non-free", "rpi"])]
                repos.append(Apt("docker/" + distro, rel, ["stable"]))
                groups = NEEDS["apt"] + ([apt_extra] if apt_extra else [])
                out.append(System(f"{distro}-{rel}-{arch}", "apt", arch, rel, repos, groups))

    if cfg.get("archlinux", "enabled", False):
        groups = NEEDS["archlinux"] + [BASE["archlinux"]]
        if extra := " ".join(cfg.get("extra", "archlinux", [])):
            groups.append(extra)
        repos = [Pac(f"archlinux/{r}/os/x86_64", r) for r in ("core", "extra")]
        out.append(System("archlinux-x86_64", "archlinux", "x86_64", "", repos, groups))
    return out


# ---------------------------------------------------------------- downloads

def download(url, dest, optional=False, sha256=None):
    """Downloads url to dest, keeping the upstream Last-Modified time.
    Returns False if optional and upstream doesn't have it."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    for attempt in range(6):
        try:
            h = hashlib.sha256()
            with urlopen(Request(url, headers={"User-Agent": UA}), timeout=120) as r, open(tmp, "wb") as f:
                while chunk := r.read(1 << 20):
                    h.update(chunk)
                    f.write(chunk)
                modified = r.headers.get("Last-Modified")
            if sha256 and h.hexdigest() != sha256:
                raise OSError(f"checksum mismatch for {url}")
            os.replace(tmp, dest)
            if modified:
                t = email.utils.parsedate_to_datetime(modified).timestamp()
                os.utime(dest, (t, t))
            return True
        except HTTPError as e:
            if e.code in (403, 404, 410):
                if optional:
                    return False
                raise RuntimeError(f"{url}: HTTP {e.code}") from None
            err = e
        except (URLError, OSError, TimeoutError) as e:
            err = e
        time.sleep(min(2 ** attempt, 20))
    tmp.unlink(missing_ok=True)
    raise RuntimeError(f"{url}: {err}")


def link(src, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.unlink(missing_ok=True)
    os.link(src, dest)


def sha256sum(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def parallel(cfg, fn, items):
    with ThreadPoolExecutor(cfg.workers) as pool:
        return list(pool.map(fn, items))


def read_compressed(path):
    opener = {".xz": lzma.open, ".lzma": lzma.open, ".gz": gzip.open, ".bz2": bz2.open}.get(path.suffix, open)
    with opener(path, "rb") as f:
        return f.read().decode("utf-8", "replace")


# ---------------------------------------------------------------- indexes

def release_files(text):
    """The SHA256 section of an APT Release file: {name: (hash, size)}."""
    files, inside = {}, False
    for line in text.splitlines():
        if line.startswith("SHA256:"):
            inside = True
        elif inside and line.startswith(" "):
            h, size, name = line.split()
            files[name] = (h, int(size))
        else:
            inside = False
    return files


def unsign(text):
    """The signed text of an InRelease file."""
    if not text.startswith("-----BEGIN PGP SIGNED MESSAGE-----"):
        return text
    body = text.split("\n\n", 1)[1]
    return body.split("\n-----BEGIN PGP SIGNATURE-----", 1)[0]


def wanted_apt_files(files, components, arches):
    """Picks the index files APT downloads for these components and CPUs:
    one compression of each, no Contents, sources or installer files."""
    other = re.compile(r"(binary|Commands|Components|Contents|installer)-([a-z0-9]+)")
    best = {}
    for name in files:
        comp = name.split("/", 1)[0]
        if "/" not in name or comp not in components:
            continue
        if re.search(r"Contents-|/source/|debian-installer|/dep11/icons|\.diff/|/by-hash/", name):
            continue
        if any(m.group(2) not in arches for m in other.finditer(name)):
            continue
        base, dot, ext = name.rpartition(".")
        if ext not in COMPRESSIONS:
            base, ext = name, ""
        if base not in best or COMPRESSIONS.index(ext) < COMPRESSIONS.index(best[base][1]):
            best[base] = (name, ext)
    return sorted(n for n, _ in best.values())


def fetch_apt_suite(cfg, tree, suite, components, arches):
    """Copies one suite's indexes to staging, reusing unchanged files."""
    dists = f"{tree}/dists/{suite}"
    got = {}
    for f in ("InRelease", "Release", "Release.gpg"):
        got[f] = download(cfg.upstream(f"{dists}/{f}"), STAGE / dists / f, optional=True)
    src = "InRelease" if got["InRelease"] else "Release"
    if not got[src]:
        raise RuntimeError(f"{cfg.upstream(dists)} has no Release file")
    text = unsign((STAGE / dists / src).read_text())
    files = release_files(text)
    by_hash = re.search(r"^Acquire-By-Hash:\s*yes", text, re.M) is not None
    jobs = []
    for name in wanted_apt_files(files, components, arches):
        h, size = files[name]
        rel = f"{dists}/{name}"
        hashed = f"{os.path.dirname(rel)}/by-hash/SHA256/{h}"
        jobs.append((rel, hashed, h))

    def one(job):
        rel, hashed, h = job
        if (LIVE / hashed).exists():
            link(LIVE / hashed, STAGE / rel)
        elif (LIVE / rel).exists() and sha256sum(LIVE / rel) == h:
            link(LIVE / rel, STAGE / rel)
        else:
            download(cfg.upstream(rel), STAGE / rel, sha256=h)
        if by_hash:
            link(STAGE / rel, STAGE / hashed)

    parallel(cfg, one, jobs)
    log(f"  {dists}: {len(jobs)} index files")


def fetch_pacman_repo(cfg, repo):
    for f in (f"{repo.name}.db", f"{repo.name}.db.sig"):
        download(cfg.upstream(f"{repo.path}/{f}"), STAGE / repo.path / f, optional=f.endswith(".sig"))
    log(f"  {repo.path}: {repo.name}.db")


def apt_base(system):
    """Names of the required and important packages of a Debian-like system."""
    names = set()
    for r in system.repos:
        if r.tree.startswith("docker/") or r.suite != system.release:
            continue
        for comp in r.components:
            d = STAGE / r.tree / "dists" / r.suite / comp / f"binary-{system.arch}"
            for f in sorted(d.glob("Packages*")):
                pkg = None
                for line in read_compressed(f).splitlines():
                    if line.startswith("Package: "):
                        pkg = line[9:].strip()
                    elif line.startswith("Priority: ") and line[10:].strip() in ("required", "important"):
                        names.add(pkg)
                break
    return " ".join(sorted(names))


def write_plan(system):
    d = PLAN / system.name
    d.mkdir(parents=True)
    (d / "resolver").write_text(system.resolver + "\n")
    (d / "arch").write_text(system.arch + "\n")
    (d / "release").write_text(system.release + "\n")
    groups = list(system.groups)
    if system.resolver == "apt":
        groups.append(apt_base(system))
        (d / "sources.list").write_text("".join(
            f"deb [trusted=yes arch={system.arch}] file:{STAGE / r.tree} {r.suite} {' '.join(r.components)}\n"
            for r in system.repos))
    else:
        (d / "pacman.conf").write_text(
            f"[options]\nArchitecture = {system.arch}\nSigLevel = Never\n\n" + "".join(
                f"[{r.name}]\nServer = file://{STAGE}/archlinux/$repo/os/$arch\n\n" for r in system.repos))
    (d / "groups").write_text("\n".join(g for g in groups if g.strip()) + "\n")


def plan(cfg):
    for d in (STAGE, PLAN):
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
    LIVE.mkdir(parents=True, exist_ok=True)
    sys_list = systems(cfg)

    suites, pacs, keys = {}, {}, set()
    for s in sys_list:
        for r in s.repos:
            if isinstance(r, Apt):
                comps, arches = suites.setdefault((r.tree, r.suite), (set(), set()))
                comps.update(r.components)
                arches.add(s.arch)
            else:
                pacs[r.path] = r
            tree = getattr(r, "tree", None) or r.path
            if tree.startswith("docker/"):
                keys.add("/".join(tree.split("/")[:2]) + "/gpg")

    log(f"Copying the indexes of {len(suites)} APT suites and {len(pacs)} pacman repositories")
    failed = []

    def guard(fn, *a):
        try:
            fn(cfg, *a)
        except Exception as e:  # report every failure, not just the first
            failed.append(str(e))
            warn(str(e))

    with ThreadPoolExecutor(4) as pool:
        for (tree, suite), (comps, arches) in sorted(suites.items()):
            pool.submit(guard, fetch_apt_suite, tree, suite, comps, arches)
        for repo in pacs.values():
            pool.submit(guard, fetch_pacman_repo, repo)
        for key in sorted(keys):
            pool.submit(guard, lambda cfg, k: download(cfg.upstream(k), STAGE / k), key)
    if failed:
        sys.exit(f"{len(failed)} indexes couldn't be copied")

    for s in sys_list:
        write_plan(s)
    log(f"Planned {len(sys_list)} systems: " + ", ".join(s.name for s in sys_list))


# ---------------------------------------------------------------- packages

def resolved(sys_list):
    """The mirror paths of the packages every resolver listed."""
    paths, missing = set(), []
    for s in sys_list:
        f = PLAN / s.name / "urls"
        if not f.exists():
            missing.append(s.name)
            continue
        n = 0
        for line in f.read_text().split():
            path = urllib.parse.unquote(urllib.parse.urlsplit(line).path)
            rel = os.path.relpath(path, STAGE)
            if rel.startswith(".."):
                raise RuntimeError(f"{s.name}: {line} isn't in the staged mirror")
            paths.add(rel)
            if s.resolver == "archlinux":
                paths.add(rel + ".sig")
            n += 1
        log(f"  {s.name}: {n} packages")
    if missing:
        sys.exit("No package list for " + ", ".join(missing) + "; did its resolver fail?")
    return paths


def fetch_packages(cfg, paths):
    todo = sorted(p for p in paths if not (LIVE / p).exists())
    log(f"Downloading {len(todo)} of {len(paths)} packages")
    failed = []

    def one(rel):
        try:
            download(cfg.upstream(rel), LIVE / rel)
        except Exception as e:
            failed.append(rel)
            warn(str(e))

    parallel(cfg, one, todo)
    if failed:
        sys.exit(f"{len(failed)} packages couldn't be downloaded")


def wheel_ok(filename, arches):
    if not filename.endswith(".whl"):
        return True  # source distribution
    for plat in filename[:-4].split("-")[-1].split("."):
        if plat == "any":
            return True
        if plat.startswith(("manylinux", "musllinux", "linux")) and plat.endswith(tuple("_" + a for a in arches)):
            return True
    return False


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def fetch_pypi(cfg):
    """Downloads every release of Ansible and its dependencies that pip
    picks on the configured Python versions, and writes a simple index.
    uv resolves them: unlike pip --python-version, it evaluates markers
    such as python_full_version < "3.11" for the target Python."""
    packages = cfg.get("pypi", "packages", [])
    if not packages:
        return set()
    base = cfg.up["pypi"].rstrip("/")
    arches = cfg.get("pypi", "arches", ["x86_64"])
    want = set()
    for py in cfg.get("pypi", "python", []):
        for platform in [p for a in arches for p in (f"{a}-manylinux_2_28", f"{a}-unknown-linux-musl")]:
            with tempfile.TemporaryDirectory() as tmp:
                req = Path(tmp) / "requirements.in"
                req.write_text("\n".join(packages) + "\n")
                out = subprocess.run(
                    ["uv", "pip", "compile", "--quiet", "--no-header", "--no-annotate", "--no-cache",
                     "--python-version", py, "--python-platform", platform, "--only-binary", ":all:",
                     "--index-url", base + "/simple", str(req)],
                    check=True, capture_output=True, text=True).stdout
                for line in out.splitlines():
                    if "==" in line:
                        name, version = line.split(";")[0].strip().split("==")
                        want.add((name, version))
    log(f"PyPI: {len(want)} releases: " + ", ".join(f"{n} {v}" for n, v in sorted(want)))

    files = {}  # normalized name -> [(filename, sha256, requires_python)]
    jobs = []
    for name, version in sorted(want):
        with urlopen(Request(f"{base}/pypi/{name}/{version}/json", headers={"User-Agent": UA}), timeout=60) as r:
            info = json.load(r)
        for u in info["urls"]:
            if u.get("yanked") or not wheel_ok(u["filename"], arches):
                continue
            files.setdefault(normalize(name), []).append(
                (u["filename"], u["digests"]["sha256"], u.get("requires_python") or ""))
            dest = LIVE / "pypi/packages" / u["filename"]
            if not dest.exists():
                jobs.append((u["url"], dest, u["digests"]["sha256"]))
    log(f"PyPI: downloading {len(jobs)} files")
    parallel(cfg, lambda j: download(j[0], j[1], sha256=j[2]), jobs)

    marked = set()
    for name, entries in files.items():
        links = "".join(
            f'<a href="../../packages/{html.escape(f)}#sha256={h}"'
            + (f' data-requires-python="{html.escape(rp)}"' if rp else "") + f">{html.escape(f)}</a><br>\n"
            for f, h, rp in sorted(entries))
        write_atomic(LIVE / "pypi/simple" / name / "index.html",
                     f"<!DOCTYPE html>\n<html><head><meta name=\"pypi:repository-version\" content=\"1.0\">"
                     f"<title>Links for {name}</title></head><body><h1>Links for {name}</h1>\n{links}</body></html>\n")
        marked.add(f"pypi/simple/{name}/index.html")
        marked.update(f"pypi/packages/{f}" for f, _, _ in entries)
    write_atomic(LIVE / "pypi/simple/index.html",
                 "<!DOCTYPE html>\n<html><body>\n" + "".join(
                     f'<a href="{n}/">{n}</a><br>\n' for n in sorted(files)) + "</body></html>\n")
    marked.add("pypi/simple/index.html")
    return marked


def write_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(text)
    os.replace(tmp, path)


def publish():
    """Moves the staged indexes into the mirror, the top-level ones last so
    clients never see an index that refers to something missing."""
    staged = sorted(p.relative_to(STAGE).as_posix() for p in STAGE.rglob("*") if p.is_file())
    for top in (False, True):
        for rel in staged:
            if bool(TOP.search(rel)) == top:
                (LIVE / rel).parent.mkdir(parents=True, exist_ok=True)
                os.replace(STAGE / rel, LIVE / rel)
    log(f"Published {len(staged)} index files")
    return set(staged)


def prune(cfg, marked):
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    now = time.time()
    for rel in marked:
        state[rel] = now
    gone = [rel for rel, t in state.items() if now - t > cfg.keep_days * 86400]
    for rel in gone:
        (LIVE / rel).unlink(missing_ok=True)
        del state[rel]
    write_atomic(STATE, json.dumps(state, sort_keys=True))
    log(f"Pruned {len(gone)} files no index has needed for {cfg.keep_days} days")


def fetch(cfg):
    sys_list = systems(cfg)
    if not all((PLAN / s.name).is_dir() for s in sys_list):
        sys.exit("The plan doesn't match mirror.toml; run the plan step again")
    log("Packages the resolvers listed:")
    paths = resolved(sys_list)
    fetch_packages(cfg, paths)
    marked = paths | fetch_pypi(cfg)
    marked |= publish()
    prune(cfg, marked)
    write_atomic(LIVE / "interzone-mirror.json", json.dumps({
        "synced": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "systems": [s.name for s in sys_list],
        # what interzone installs on each, for test/offline.sh
        "packages": {s.name: s.groups[0] for s in sys_list},
        "python": cfg.get("pypi", "python", []),
    }, indent=1))
    log("Done")


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("plan", "fetch"):
        sys.exit(__doc__)
    cfg = Config(CONFIG)
    {"plan": plan, "fetch": fetch}[sys.argv[1]](cfg)


if __name__ == "__main__":
    main()
