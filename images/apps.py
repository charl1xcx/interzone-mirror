"""Keeps Matrix apps for Android under /srv/mirror/apps (served as
https://<mirror>/apps/, and in the IPFS publish's packages part), for
people who can't reach an app store in a blackout:

    apps/index.html                 a page to download them from, in
                                    Persian and English (interzone's
                                    invite cards point at it)
    apps/apps.json                  what's here: name, version, file, SHA-256
    apps/<package>_<code>.apk       each app's newest stable F-Droid build
    apps/sable-<version>-…apk       Sable's newest stable release, from
                                    git.sable.moe, checked against its SHA256SUMS

Each F-Droid APK is checked against the SHA-256 in F-Droid's index before
it's kept, and the index against entry.json. Older builds are deleted once a
newer one is here. Nothing is fetched when F-Droid hasn't changed.
"""
import hashlib
import html
import json
from pathlib import Path
from urllib.request import build_opener

from mdad_images import log

APPS_DIR = Path("/srv/mirror/apps")
FDROID = "https://f-droid.org/repo"
APPS = {  # package: name, in the order the page lists them
    "io.element.android.x": "Element X",
    "im.vector.app": "Element",
    "chat.fluffy.fluffychat": "FluffyChat",
}
SABLE = "https://git.sable.moe"  # Sable isn't on F-Droid: its own Forgejo's releases
SABLE_REPO = "SableClient/sable-next"


def fetch(web, url, dest, sha256):
    """Streams url to dest, keeping it only if it has the given SHA-256."""
    part = dest.with_name(dest.name + ".part")  # never published (link_packages)
    h = hashlib.sha256()
    with web.open(url, timeout=1800) as r, part.open("wb") as f:
        while chunk := r.read(1 << 20):
            h.update(chunk)
            f.write(chunk)
    if h.hexdigest() != sha256:
        part.unlink()
        raise ValueError(f"{url} doesn't match F-Droid's SHA-256")
    part.replace(dest)


def page(apps):
    rows = "\n".join(
        f'<li><a href="{html.escape(a["file"])}">{html.escape(a["name"])} {html.escape(a["version"])}</a>'
        f' <small>({a["size"] // 1_000_000} MB)</small><br><code dir="ltr">sha256 {a["sha256"]}</code></li>'
        for a in apps)
    return f"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>برنامه‌های ماتریکس برای اندروید</title>
<style>body{{font-family:sans-serif;max-width:40em;margin:2em auto;padding:0 1em;line-height:1.7}}
li{{margin:1em 0}}a{{font-size:1.2em}}code{{font-size:.75em;word-break:break-all;color:#555}}</style></head>
<body>
<h1>برنامه‌های ماتریکس برای اندروید</h1>
<p>برای گفت‌وگو در سرور ماتریکس، یکی از این برنامه‌ها را دریافت و نصب کنید. اگر نخستین بار است، Element X پیشنهاد می‌شود.
هنگام نصب، اندروید ممکن است اجازهٔ نصب از منابع ناشناس را بخواهد.</p>
<ul>
{rows}
</ul>
<div dir="ltr" lang="en">
<h2>Matrix apps for Android</h2>
<p>Download one and install it to chat on a Matrix server; Element X if you're new. Android may ask you to allow
installing from this source. Element X, Element and FluffyChat are F-Droid's builds, checked against F-Droid's
index; Sable is its developers' own release.</p>
</div>
</body>
</html>
"""


def fdroid_apps(web, old):
    """F-Droid's newest stable build of each of APPS, as page entries."""
    with web.open(f"{FDROID}/entry.json", timeout=60) as r:
        entry = json.load(r)
    if old.get("fdroid") == entry["timestamp"]:
        return [a for a in old["apps"] if a["package"] in APPS], entry["timestamp"], []
    # shortcut: trusts f-droid.org's TLS for entry.json instead of checking entry.jar's
    # signature; check the jar if the mirror ever fetches from somewhere less trusted.
    with web.open(FDROID + entry["index"]["name"], timeout=600) as r:
        raw = r.read()
    if hashlib.sha256(raw).hexdigest() != entry["index"]["sha256"]:
        raise ValueError("F-Droid's index doesn't match entry.json")
    index = json.loads(raw)
    kept, failed = [], []
    for pkg, name in APPS.items():
        try:
            stable = [v for v in index["packages"][pkg]["versions"].values() if not v.get("releaseChannels")]
            v = max(stable, key=lambda v: v["manifest"]["versionCode"])
            f = v["file"]
            dest = APPS_DIR / f["name"].lstrip("/")
            if not dest.exists():
                log(f"apps: {name} {v['manifest']['versionName']} ({f['size'] // 1_000_000} MB)")
                fetch(web, FDROID + f["name"], dest, f["sha256"])
            kept.append({"name": name, "package": pkg, "version": v["manifest"]["versionName"],
                         "file": dest.name, "sha256": f["sha256"], "size": f["size"]})
        except Exception as e:
            log(f"apps: {name}: {e}")
            failed.append(f"android app {name}")
            kept += [a for a in old.get("apps", []) if a["package"] == pkg]  # the build it had stays
    # The timestamp is saved only when everything came, so a failed app is tried again next time.
    return kept, None if failed else entry["timestamp"], failed


def sable_app(web):
    """Sable's newest stable release that has its universal APK and SHA256SUMS."""
    with web.open(f"{SABLE}/api/v1/repos/{SABLE_REPO}/releases?limit=20", timeout=60) as r:
        releases = json.load(r)
    for rel in releases:
        assets = {a["name"]: a for a in rel["assets"]}
        apk = next((a for n, a in assets.items() if n.endswith("-android-universal.apk")), None)
        if rel["prerelease"] or rel["draft"] or not apk or "SHA256SUMS" not in assets:
            continue
        dest = APPS_DIR / apk["name"]
        with web.open(assets["SHA256SUMS"]["browser_download_url"], timeout=60) as r:
            sums = dict(reversed(line.split()) for line in r.read().decode().splitlines() if len(line.split()) == 2)
        # shortcut: SHA256SUMS comes from the same server as the APK, so this catches a broken
        # download, not a tampered release; there's no signature to check on stable releases.
        if not dest.exists():
            log(f"apps: Sable {rel['tag_name']} ({apk['size'] // 1_000_000} MB)")
            fetch(web, apk["browser_download_url"], dest, sums[apk["name"]])
        return {"name": "Sable", "package": "sable", "version": rel["tag_name"].lstrip("v"),
                "file": dest.name, "sha256": sums[apk["name"]], "size": apk["size"]}
    raise ValueError("no stable release with an APK and SHA256SUMS")


def update_apps():
    """Brings the apps up to their newest stable builds; returns what failed."""
    web = build_opener()  # through the proxy
    listing = APPS_DIR / "apps.json"
    old = json.loads(listing.read_text()) if listing.exists() else {}
    APPS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        kept, stamp, failed = fdroid_apps(web, old)
    except Exception as e:
        log(f"apps: F-Droid: {e}")
        kept, stamp, failed = [a for a in old.get("apps", []) if a["package"] in APPS], None, ["android apps (F-Droid)"]
    try:
        kept.append(sable_app(web))
    except Exception as e:
        log(f"apps: Sable: {e}")
        failed.append("android app Sable")
        kept += [a for a in old.get("apps", []) if a["package"] == "sable"]
    for p in APPS_DIR.glob("*.apk"):
        if p.name not in {a["file"] for a in kept}:
            p.unlink()
    (APPS_DIR / "index.html").write_text(page(kept))
    listing.write_text(json.dumps({"fdroid": stamp, "apps": kept}, indent=1))
    log(f"apps: {len(kept)} Android apps, {sum(a['size'] for a in kept) // 1_000_000} MB")
    return failed
