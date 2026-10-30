"""Keeps what building interzone needs without the internet under
/srv/mirror/go (served as https://<mirror>/go/, and in the IPFS
publish's packages part):

    go/dl/go1.27.1.linux-amd64.tar.gz    Go itself, as go.dev ships it, for
                                          the version go.mod asks for (Linux
                                          and macOS, x86 and ARM)
    go/<module>/@v/...                    a GOPROXY of every module in go.sum
                                          of the latest release and of main,
                                          and the version info (.info) of
                                          every module their go.mod files
                                          require, which go.sum leaves out
                                          but go list -m all and go mod tidy
                                          still ask for

    tar -C /usr/local -xzf go1.27.1.linux-amd64.tar.gz
    GOPROXY=https://<mirror>/go GOSUMDB=off GOTOOLCHAIN=local go build

go.sum still checks every module; this job checks them too, and the Go
archives against go.dev's SHA-256, before keeping anything. Versions never
change, so ones already here aren't fetched again. (Go's own toolchain
download can't be offered: it insists on sum.golang.org.)
"""
import base64
import hashlib
import io
import json
import re
import zipfile
from pathlib import Path
from urllib.parse import quote
from urllib.request import build_opener

from mdad_images import FORGEJO, api, direct, log

GO = Path("/srv/mirror/go")
REPO = "vvvomit/interzone"
UPSTREAM = "https://proxy.golang.org"
GO_DL = "https://dl.google.com/go/"
PLATFORMS = ("linux-amd64", "linux-arm64", "darwin-amd64", "darwin-arm64")


def escape(path):
    """The proxy protocol's case-encoding: Foo -> !foo."""
    return re.sub(r"[A-Z]", lambda m: "!" + m.group().lower(), path)


def h1(files):
    """Go's dirhash Hash1 over (name, bytes) pairs."""
    summary = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files))
    return "h1:" + base64.b64encode(hashlib.sha256(summary.encode()).digest()).decode()


def zip_h1(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return h1([(f.filename, z.read(f)) for f in z.infolist() if not f.is_dir()])


def raw(ref, path):
    with direct.open(f"{FORGEJO}/{REPO}/raw/{ref}/{path}", timeout=60) as r:
        return r.read().decode()


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def keep(web, mod, ver, mod_sum, zip_sum):
    """Fetches one module version unless it's here; False if a file doesn't
    match its sum."""
    d = GO / escape(mod) / "@v"
    names = [f"{ver}.info", f"{ver}.mod"] + ([f"{ver}.zip"] if zip_sum else [])
    if all((d / n).exists() for n in names):
        return True
    base = f"{UPSTREAM}/{quote(escape(mod))}/@v/{quote(ver)}"
    got = {n: web.open(base + n[len(ver):], timeout=600).read() for n in names}
    if h1([("go.mod", got[f"{ver}.mod"])]) != mod_sum or (zip_sum and zip_h1(got[f"{ver}.zip"]) != zip_sum):
        log(f"  ! {mod}@{ver} doesn't match its sum; not kept")
        return False
    for n in names:
        write(d / n, got[n])
    relist(d)
    return True


def relist(d):
    """Rewrites a module's list of versions from the .info files there."""
    versions = sorted({p.name[:-5] for p in d.glob("*.info")})
    write(d / "list", ("\n".join(versions) + "\n").encode())


def requires(gomod):
    """The module versions a go.mod requires."""
    out, block = set(), False
    for line in gomod.splitlines():
        line = line.split("//")[0].strip()
        if line.startswith("require ("):
            block = True
            continue
        if block and line == ")":
            block = False
            continue
        f = line.removeprefix("require ").split() if block or line.startswith("require ") else []
        if len(f) == 2:
            out.add((f[0].strip('"'), f[1].strip('"')))  # paths may be quoted
    return out


def keep_info(web, mod, ver):
    """Fetches just a module version's .info: its version and date, nothing
    a build runs, so there's no sum to check it against."""
    d = GO / escape(mod) / "@v"
    if (d / f"{ver}.info").exists():
        return True
    try:
        data = web.open(f"{UPSTREAM}/{quote(escape(mod))}/@v/{quote(ver)}.info", timeout=60).read()
        if json.loads(data).get("Version") != ver:
            raise ValueError("names another version")
    except Exception as e:
        log(f"  ! {mod}@{ver}.info: {e}")
        return False
    write(d / f"{ver}.info", data)
    relist(d)
    return True


def update_go():
    web = build_opener()  # through the proxy
    rel = None
    try:
        rel = api("GET", f"/repos/{REPO}/releases/latest")["tag_name"]
    except Exception as e:
        log(f"go: no latest release ({e}); main only")
    sums, gos = {}, set()
    for ref in ["branch/main"] + ([f"tag/{rel}"] if rel else []):
        for line in raw(ref, "go.sum").splitlines():
            f = line.split()
            if len(f) == 3:
                ver, _, kind = f[1].partition("/")
                sums.setdefault((f[0], ver), {})["mod" if kind else "zip"] = f[2]
        for m in re.finditer(r"(?m)^(?:go|toolchain go)\s*(\d+\.\d+(?:\.\d+)?)\s*$", raw(ref, "go.mod")):
            gos.add(m.group(1))
    bad = [f"{m}@{v}" for (m, v), s in sorted(sums.items()) if "mod" in s and not keep(web, m, v, s["mod"], s.get("zip"))]
    # The rest of the module graph: what those go.mod files require.
    graph = set()
    for (m, v), s in sums.items():
        f = GO / escape(m) / "@v" / f"{v}.mod"
        if "mod" in s and f.exists():
            graph |= requires(f.read_text())
    bad += [f"{m}@{v}.info" for m, v in sorted(graph) if (m, v) not in sums and not keep_info(web, m, v)]

    releases = None
    for v in sorted(gos):
        if v.count(".") < 2:
            continue  # "go 1.27" names no release to fetch
        for plat in PLATFORMS:
            name = f"go{v}.{plat}.tar.gz"
            if (GO / "dl" / name).exists():
                continue
            if releases is None:
                releases = json.loads(web.open("https://go.dev/dl/?mode=json&include=all", timeout=60).read())
            want = next((f["sha256"] for r in releases for f in r["files"] if f["filename"] == name), None)
            data = web.open(GO_DL + name, timeout=900).read() if want else b""
            if not want or hashlib.sha256(data).hexdigest() != want:
                log(f"  ! {name} " + ("isn't on go.dev" if not want else "doesn't match its SHA-256"))
                bad.append(name)
                continue
            write(GO / "dl" / name, data)
    size = sum(p.stat().st_size for p in GO.rglob("*") if p.is_file())
    log(f"go: {len(sums)} modules and {len(graph - sums.keys())} more in the graph, Go {', '.join(sorted(gos))}, {size / 1e6:.0f} MB"
        + (f", {len(bad)} failed" if bad else ""))
    return bad
