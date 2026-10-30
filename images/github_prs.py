"""Copies interzone's GitHub pull requests to Forgejo.

    github_prs.py            (DRY_RUN=1 only prints what it would do)

Every open GitHub PR gets its head pushed to the Forgejo branch github/pr-<N>
and a Forgejo PR from that branch into the same base, titled and described
like the GitHub one with a link back. New commits and edits follow on the
next run. When the GitHub PR is closed or merged, the Forgejo one is closed
and its branch deleted. Discussion stays on GitHub. GitHub's API is read
without a token (the repository is public; 60 requests an hour is plenty).
"""
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.request import Request, build_opener

from mdad_images import FORGEJO, WORK, api, log, secret

GITHUB = os.environ.get("GITHUB_REPO") or sys.exit("GITHUB_REPO isn't set: see .env.example")
REPO = os.environ.get("FORGEJO_REPO") or sys.exit("FORGEJO_REPO isn't set: see .env.example")
DRY = os.environ.get("DRY_RUN") == "1"
GIT = WORK / "github-prs.git"
PREFIX = "github/pr-"
MARK = "<!-- github-pr -->"  # marks the PRs this job made


def github(path):
    req = Request(f"https://api.github.com/repos/{GITHUB}{path}",
                  headers={"Accept": "application/vnd.github+json"})
    with build_opener().open(req, timeout=60) as r:  # through the proxy, if any
        return json.load(r)


def git(*args, token=False):
    """token=True sends the Forgejo token, through the environment so it is
    never in argv, a traceback or the URL; only ever for Forgejo."""
    env = dict(os.environ)
    if token:
        env |= {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": "Authorization: token " + secret("forgejo_token")}
    r = subprocess.run(["git", "-C", str(GIT), *args], env=env, stdout=subprocess.DEVNULL)
    if r.returncode:
        raise RuntimeError(f"git {args[0]} failed ({r.returncode})")


def body(p):
    return (f"{MARK}\nCopied from {p['html_url']}, by @{p['user']['login']} on GitHub. "
            f"Discuss it there; this copy follows its commits.\n\n{p['body'] or ''}")


def ours():
    """The open Forgejo PRs this job made, by GitHub number."""
    out, page = {}, 1
    while batch := api("GET", f"/repos/{REPO}/pulls?state=open&limit=50&page={page}"):
        for f in batch:
            ref = f["head"]["ref"]
            if ref.startswith(PREFIX) and MARK in (f["body"] or ""):
                out[int(ref[len(PREFIX):])] = f
        page += 1
    return out


def main():
    if not GIT.exists():
        subprocess.run(["git", "init", "-q", "--bare", str(GIT)], check=True)
    have = ours()
    pulls = github("/pulls?state=open&per_page=100")
    # Branches of PRs merged by a push to main (Forgejo marks those merged itself).
    for b in api("GET", f"/repos/{REPO}/branches?limit=50") or []:
        n = b["name"].removeprefix(PREFIX)
        if n != b["name"] and n.isdigit() and int(n) not in have | {p["number"]: p for p in pulls}:
            log(("would delete " if DRY else "deleted ") + b["name"])
            if not DRY:
                api("DELETE", f"/repos/{REPO}/branches/{b['name']}")
    for p in pulls:
        n, branch = p["number"], PREFIX + str(p["number"])
        title = f"{p['title']} (GitHub #{n})"
        f = have.pop(n, None)
        if DRY:
            log(f"would {'update' if f else 'open'} {branch}: {title}")
            continue
        git("fetch", "-q", "--force", f"https://github.com/{GITHUB}.git",
            f"refs/pull/{n}/head:refs/heads/{branch}")
        git("push", "-q", "--force", f"{FORGEJO}/{REPO}.git", f"refs/heads/{branch}", token=True)
        if f is None:
            api("POST", f"/repos/{REPO}/pulls",
                {"head": branch, "base": p["base"]["ref"], "title": title, "body": body(p)})
            log(f"opened {branch}: {title}")
        elif (f["title"], f["body"]) != (title, body(p)):
            api("PATCH", f"/repos/{REPO}/pulls/{f['number']}", {"title": title, "body": body(p)})
            log(f"updated {branch}")
    # Whatever is left was closed or merged on GitHub.
    for n, f in have.items():
        if DRY:
            log(f"would close {PREFIX}{n}")
            continue
        api("PATCH", f"/repos/{REPO}/pulls/{f['number']}", {"state": "closed"})
        api("DELETE", f"/repos/{REPO}/branches/{PREFIX}{n}")
        log(f"closed {PREFIX}{n}: closed on GitHub")


if __name__ == "__main__":
    main()
