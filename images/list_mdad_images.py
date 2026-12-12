#!/usr/bin/env python3
"""Build images.txt for mirror-images.sh straight from a matrix-docker-ansible-deploy checkout.

It loads every role's defaults (roles/custom/* and roles/galaxy/*), the playbook's group_vars
(which wire versions and defaults together), and optionally your own vars.yml, then renders
each `*_container_image` / `*_docker_image` variable with Jinja2, resolving variable references
the way Ansible does (lazily, on demand). No target host needed.

Usage:
  ./list-mdad-images.py /path/to/matrix-docker-ansible-deploy -o images.txt
  ./list-mdad-images.py PLAYBOOK --vars inventory/host_vars/matrix.example.ir/vars.yml --enabled-only

Run `just roles` in the playbook first, or the images of the galaxy roles (traefik, postgres, ...)
will be missing. Needs: python3, PyYAML, Jinja2 (both come with Ansible).

Default mode lists EVERY component's image (a "kitchen sink" mirror, ignoring *_enabled).
--enabled-only keeps just the components your vars (plus the defaults) enable.

Safety: matrix_container_global_registry_prefix_override is forced to "" while resolving, so a
vars.yml that already points at YOUR mirror still yields the real upstream sources.
"""
import argparse
import ast
import json
import os
import re
import shlex
import sys
from pathlib import Path

import jinja2
import jinja2.meta
import yaml

# Also matches per-major-version variables such as postgres_container_image_v18
# (the postgres role has no plain postgres_container_image).
IMAGE_VAR = re.compile(r"_(container|docker)_image(_v\d+)?$")
VERSIONED = re.compile(r"^(.*_(?:container|docker)_image)_v(\d+)$")
SELF_BUILD_FLAG = re.compile(r"_(container|docker)_image_self_build$")
SELF_BUILD_REPO = re.compile(r"_(container|docker)_image_self_build_repo$")
ARCH_FACTS = {"amd64": "x86_64", "arm64": "aarch64", "arm32": "armv7l"}


class ResolveError(Exception):
    pass


# ---------- YAML loading (tolerates !vault, !unsafe and other custom tags) ----------
class Loader(yaml.SafeLoader):
    pass


def _any_tag(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_mapping(node, deep=True)


Loader.add_multi_constructor("!", _any_tag)


def load_yaml(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.load(fh, Loader=Loader)  # noqa: S506 (custom SafeLoader subclass)
    except (OSError, yaml.YAMLError) as exc:
        print(f"WARN: cannot read {path}: {exc}", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


# ---------- minimal stand-ins for common Ansible filters ----------
def _bool(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "yes", "true", "on")


def _regex_replace(value, pattern="", replacement="", **_):
    return re.sub(pattern, replacement, str(value))


def _regex_search(value, pattern, *_, **__):
    match = re.search(pattern, str(value))
    return match.group(0) if match else ""


def _ternary(value, true_val, false_val=None, *_):
    return true_val if value else false_val


ANSIBLE_FILTERS = {
    "bool": _bool,
    "regex_replace": _regex_replace,
    "regex_search": _regex_search,
    "ternary": _ternary,
    "to_json": json.dumps,
    "to_nice_json": lambda v, **_: json.dumps(v, indent=4),
    "from_json": json.loads,
    "quote": lambda v: shlex.quote(str(v)),
    "basename": os.path.basename,
    "dirname": os.path.dirname,
}


def coerce(text):
    """Mimic Ansible: only True/False and literals starting with [ or { become native types."""
    stripped = text.strip()
    if stripped in ("True", "False"):
        return stripped == "True"
    if stripped and stripped[0] in "[{":
        try:
            return ast.literal_eval(stripped)
        except (ValueError, SyntaxError):
            return text
    return text


def truthy(value):
    if isinstance(value, str):
        return value.strip().lower() not in ("", "false", "no", "0", "none")
    return bool(value)


class Resolver:
    def __init__(self, variables):
        self.raw = variables
        self.cache = {}
        self.stack = []
        self.env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        self.env.filters.update(ANSIBLE_FILTERS)

    def get(self, name):
        if name in self.cache:
            return self.cache[name]
        if name in self.stack:
            raise ResolveError("circular reference: " + " -> ".join(self.stack + [name]))
        self.stack.append(name)
        try:
            value = self.render(self.raw[name])
        finally:
            self.stack.pop()
        self.cache[name] = value
        return value

    def render(self, value):
        if isinstance(value, list):
            return [self.render(v) for v in value]
        if isinstance(value, dict):
            return {k: self.render(v) for k, v in value.items()}
        if not isinstance(value, str) or not re.search(r"\{[{%#]", value):
            return value
        try:
            deps = jinja2.meta.find_undeclared_variables(self.env.parse(value))
        except jinja2.TemplateError as exc:
            raise ResolveError(f"template error: {exc}") from exc
        context, failed = {}, {}
        for dep in deps:
            if dep in self.raw:
                try:
                    context[dep] = self.get(dep)
                except ResolveError as exc:
                    failed[dep] = str(exc)  # only fatal if the template really uses it
        try:
            return coerce(self.env.from_string(value).render(**context))
        except Exception as exc:  # noqa: BLE001 (filters/tests can raise anything)
            detail = f" (unresolvable inputs: {failed})" if failed else ""
            raise ResolveError(f"{exc}{detail}") from exc


def role_files(root, kind):
    seen = set()
    for pattern in (f"roles/**/{kind}/main.yml", f"roles/**/{kind}/main.yaml", f"roles/**/{kind}/main/*.yml"):
        seen.update(root.glob(pattern))
    return sorted(seen)


def group_var_files(root):
    folder = root / "group_vars"
    if not folder.is_dir():
        return []
    files = [p for p in folder.iterdir() if p.is_file() and p.suffix in ("", ".yml", ".yaml")]
    return sorted(files, key=lambda p: (p.name != "all", p.name))


def valid_image(ref):
    return (
        isinstance(ref, str)
        and ref.strip() == ref
        and ref != ""
        and " " not in ref
        and "{{" not in ref
        and "@" not in ref
        and ":" in ref.rsplit("/", 1)[-1]
        and not ref.startswith("localhost/")
    )


def main():
    ap = argparse.ArgumentParser(description="List all container images of a matrix-docker-ansible-deploy checkout.")
    ap.add_argument("playbook_dir")
    ap.add_argument("--vars", action="append", default=[], metavar="FILE", help="your vars.yml (repeatable)")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="extra variable override")
    ap.add_argument("--arch", default="amd64", choices=sorted(ARCH_FACTS), help="target architecture (default amd64)")
    ap.add_argument("--enabled-only", action="store_true", help="only components whose *_enabled resolves truthy")
    ap.add_argument("--all-majors", action="store_true",
                    help="list every per-major image (postgres 9.6 ... latest), not just the newest")
    ap.add_argument("--annotate", action="store_true", help="append '# variable names' to each line")
    ap.add_argument("-o", "--output", help="write the image list here (default: stdout)")
    ap.add_argument("--git-repos-out", metavar="FILE", help="also write self-build source repo URLs here")
    ap.add_argument("--strict", action="store_true", help="exit 1 if any image variable could not be resolved")
    ap.add_argument("-v", "--verbose", action="store_true", help="print every unresolved variable with its reason")
    args = ap.parse_args()

    root = Path(args.playbook_dir)
    if not (root / "roles").is_dir():
        sys.exit(f"{root} does not look like a matrix-docker-ansible-deploy checkout (no roles/ directory)")
    if not (root / "roles" / "galaxy").is_dir():
        print("WARN: roles/galaxy is missing; run `just roles` first or traefik/postgres/... images "
              "will not be listed.", file=sys.stderr)

    variables = {}
    for path in role_files(root, "defaults"):
        variables.update(load_yaml(path))
    for path in role_files(root, "vars"):
        variables.update(load_yaml(path))
    for path in group_var_files(root):
        variables.update(load_yaml(path))
    for path in args.vars:
        variables.update(load_yaml(path))

    # Forced overrides: neutralise the mirror prefix, never self-build, fake the arch facts.
    for name in list(variables):
        if SELF_BUILD_FLAG.search(name):
            variables[name] = False
    variables["matrix_container_global_registry_prefix_override"] = ""
    variables["matrix_architecture"] = args.arch
    variables["ansible_architecture"] = ARCH_FACTS[args.arch]
    variables["ansible_facts"] = {"architecture": ARCH_FACTS[args.arch]}
    for item in args.set:
        key, sep, value = item.partition("=")
        if not sep:
            sys.exit(f"--set expects KEY=VALUE, got: {item}")
        variables[key] = value

    resolver = Resolver(variables)

    def enabled(name, suffix_re):
        flag = suffix_re.sub("", name) + "_enabled"
        if not args.enabled_only or flag not in variables:
            return True
        try:
            return truthy(resolver.get(flag))
        except ResolveError:
            return True  # cannot tell: keep it

    # Per-major variables (postgres_container_image_v9 ... _v18): keep only the newest
    # major of each family unless --all-majors is given.
    newest = {}
    for name in variables:
        m = VERSIONED.match(name)
        if m:
            newest[m[1]] = max(newest.get(m[1], 0), int(m[2]))

    images, unresolved, invalid = {}, {}, {}
    for name in sorted(variables):
        if not IMAGE_VAR.search(name) or not enabled(name, IMAGE_VAR):
            continue
        m = VERSIONED.match(name)
        if m and not args.all_majors and int(m[2]) < newest[m[1]]:
            continue
        try:
            ref = resolver.get(name)
        except ResolveError as exc:
            unresolved[name] = str(exc)
            continue
        if valid_image(ref):
            images.setdefault(ref, []).append(name)
        else:
            invalid[name] = ref

    repos = {}
    for name in sorted(variables):
        if not SELF_BUILD_REPO.search(name) or not enabled(name, SELF_BUILD_REPO):
            continue
        try:
            url = resolver.get(name)
        except ResolveError:
            continue
        if isinstance(url, str) and url.startswith("http"):
            repos.setdefault(url, []).append(name)

    lines = [f"{ref}  # {', '.join(sorted(vs))}" if args.annotate else ref for ref, vs in sorted(images.items())]
    text = "\n".join(lines) + ("\n" if lines else "")
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    if args.git_repos_out:
        Path(args.git_repos_out).write_text("".join(f"{u}\n" for u in sorted(repos)), encoding="utf-8")

    print(f"{len(images)} images from {sum(len(v) for v in images.values())} variables; "
          f"{len(unresolved)} unresolved, {len(invalid)} skipped (empty/untagged/self-built).",
          file=sys.stderr)
    if repos:
        target = args.git_repos_out or "(use --git-repos-out to save)"
        print(f"{len(repos)} self-build source repos {target}", file=sys.stderr)
    if unresolved:
        shown = unresolved.items() if args.verbose else list(unresolved.items())[:10]
        for name, reason in shown:
            print(f"  UNRESOLVED {name}: {reason[:300]}", file=sys.stderr)
        if not args.verbose and len(unresolved) > 10:
            print(f"  ... {len(unresolved) - 10} more (use -v)", file=sys.stderr)
        print("  Fix with --set KEY=VALUE or --vars, or add the image by hand.", file=sys.stderr)
    if args.verbose:
        for name, ref in invalid.items():
            print(f"  SKIPPED {name}: {ref!r}", file=sys.stderr)
    sys.exit(1 if (args.strict and unresolved) else 0)


if __name__ == "__main__":
    main()
