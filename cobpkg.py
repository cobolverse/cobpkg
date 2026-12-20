#!/usr/bin/env python3
"""cobpkg: a cargo-style package manager for COBOL.

One file, Python 3.11+ standard library only. See README.md.

    cobpkg new hello            # create a package
    cobpkg add cobstd --git https://github.com/cobolverse/cobstd --version ^0.1
    cobpkg build                # resolve, lock, fetch, compile
    cobpkg run                  # build and run bin/<name>.cbl
    cobpkg test                 # build and run tests/*.cbl and tests/*.cut

Copybooks a package exports from copy/ are used as `COPY name OF package.`
and always resolve to the version recorded in cobpkg.lock.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

__version__ = "0.2.0"

MANIFEST = "cobpkg.toml"
LOCKFILE = "cobpkg.lock"
STATE_DIR = ".cobpkg"
COPY_EXTS = (".cpy", ".CPY", ".cbl", ".CBL", ".cob", ".COB", ".copy", ".COPY")
SRC_EXTS = (".cbl", ".CBL", ".cob", ".COB")
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,29}$")
COMPILERS = ("gnucobol", "gcobol")


class CobpkgError(Exception):
    pass


def die(msg: str) -> "NoReturn":  # noqa: F821
    raise CobpkgError(msg)


def status(verb: str, msg: str) -> None:
    color = sys.stderr.isatty() and not os.environ.get("NO_COLOR")
    v = f"\033[1;32m{verb:>12}\033[0m" if color else f"{verb:>12}"
    print(f"{v} {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# Semantic versions and requirements
# --------------------------------------------------------------------------

VER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$")


@dataclass(frozen=True, order=True)
class Version:
    major: int
    minor: int
    patch: int
    pre: tuple = ()  # empty sorts after any pre-release via key()

    @staticmethod
    def parse(s: str) -> "Version | None":
        m = VER_RE.match(s.strip())
        if not m:
            return None
        pre = tuple(m.group(4).split(".")) if m.group(4) else ()
        return Version(int(m.group(1)), int(m.group(2)), int(m.group(3)), pre)

    def key(self):
        pre = tuple((0, int(p)) if p.isdigit() else (1, p) for p in self.pre)
        return (self.major, self.minor, self.patch, 0 if self.pre else 1, pre)

    def __str__(self):
        s = f"{self.major}.{self.minor}.{self.patch}"
        return s + ("-" + ".".join(self.pre) if self.pre else "")


class VersionReq:
    """Cargo-style requirement: ^1.2, ~1.2.3, =1.0.0, >=1, <2, *, 1.2 (== ^1.2)."""

    PART = re.compile(r"^(\^|~|=|>=|<=|>|<)?\s*v?(\d+|\*)(?:\.(\d+|\*))?(?:\.(\d+|\*))?(?:-([0-9A-Za-z.-]+))?$")

    def __init__(self, text: str):
        self.text = text.strip() or "*"
        self.preds = []
        for part in self.text.split(","):
            part = part.strip()
            if part in ("*", ""):
                continue
            m = self.PART.match(part)
            if not m:
                die(f"bad version requirement `{text}`")
            op = m.group(1) or "^"
            nums = [m.group(i) for i in (2, 3, 4)]
            if "*" in [n for n in nums if n]:
                op, nums = "~", [n for n in nums if n and n != "*"] + [None] * 3
                nums = nums[:3]
                if not nums[0]:
                    continue
            given = [int(n) for n in nums if n is not None and n != "*"]
            self.preds.extend(self._expand(op, given))

    @staticmethod
    def _expand(op, g):
        maj = g[0]
        mi = g[1] if len(g) > 1 else 0
        pa = g[2] if len(g) > 2 else 0
        lo = (maj, mi, pa)
        if op == "=":
            if len(g) == 3:
                return [(">=", lo), ("<=", lo)]
            op = "~"
        if op == "^":
            if maj > 0 or len(g) == 1:
                hi = (maj + 1, 0, 0)
            elif mi > 0 or len(g) == 2:
                hi = (0, mi + 1, 0)
            else:
                hi = (0, 0, pa + 1)
            return [(">=", lo), ("<", hi)]
        if op == "~":
            hi = (maj + 1, 0, 0) if len(g) == 1 else (maj, mi + 1, 0)
            return [(">=", lo), ("<", hi)]
        return [(op, lo)]

    def matches(self, v: Version) -> bool:
        if v.pre:  # pre-releases only match an exact pin
            return any(op == "<=" for op, _ in self.preds) and all(self._cmp(op, (v.major, v.minor, v.patch), b) for op, b in self.preds)
        t = (v.major, v.minor, v.patch)
        return all(self._cmp(op, t, b) for op, b in self.preds)

    @staticmethod
    def _cmp(op, a, b):
        return {">=": a >= b, "<=": a <= b, ">": a > b, "<": a < b}[op]

    def __str__(self):
        return self.text


# --------------------------------------------------------------------------
# Manifests
# --------------------------------------------------------------------------


@dataclass
class DepSpec:
    name: str
    git: str | None = None
    path: str | None = None
    req: VersionReq | None = None
    tag: str | None = None
    rev: str | None = None
    branch: str | None = None
    dev: bool = False

    def ref_desc(self):
        for k in ("tag", "rev", "branch"):
            if getattr(self, k):
                return f"{k}={getattr(self, k)}"
        return f"version {self.req}" if self.req else "default branch"


@dataclass
class Manifest:
    root: Path
    name: str
    version: Version
    data: dict
    deps: list[DepSpec]
    dev_deps: list[DepSpec]
    fmt: str = "fixed"

    @property
    def copy_dir(self) -> Path:
        return self.root / self.data.get("lib", {}).get("copy", "copy")

    @property
    def src_dir(self) -> Path:
        return self.root / self.data.get("lib", {}).get("src", "src")

    def flags(self, compiler: str) -> list[str]:
        f = self.data.get("build", {}).get(f"{compiler}-flags", [])
        return [str(x) for x in f]

    def sources(self) -> list[Path]:
        d = self.src_dir
        return sorted(p for p in d.rglob("*") if p.suffix in SRC_EXTS and p.is_file()) if d.is_dir() else []

    def copybooks(self) -> list[Path]:
        d = self.copy_dir
        return sorted(p for p in d.rglob("*") if p.is_file() and (p.suffix in COPY_EXTS or p.suffix == "")) if d.is_dir() else []

    def bins(self) -> list[tuple[str, Path]]:
        out = []
        for b in self.data.get("bin", []):
            out.append((b["name"], self.root / b["path"]))
        bd = self.root / "bin"
        if not self.data.get("bin") and bd.is_dir():
            out = [(p.stem.lower(), p) for p in sorted(bd.iterdir()) if p.suffix in SRC_EXTS]
        return out


def parse_manifest_text(text: str, root: Path, where: str) -> Manifest:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        die(f"{where}: {e}")
    pkg = data.get("package")
    if not isinstance(pkg, dict):
        die(f"{where}: missing [package] table")
    name = pkg.get("name", "")
    if not NAME_RE.match(name):
        die(f"{where}: package name `{name}` must be a COBOL-safe word (letter first, letters/digits/hyphens, max 30)")
    ver = Version.parse(str(pkg.get("version", "")))
    if not ver:
        die(f"{where}: package.version `{pkg.get('version')}` is not MAJOR.MINOR.PATCH")
    fmt = pkg.get("format", "fixed")
    if fmt not in ("fixed", "free", "auto"):
        die(f"{where}: package.format must be fixed, free or auto")

    def deps(table, dev):
        out = []
        for dname, spec in (data.get(table) or {}).items():
            if isinstance(spec, str):
                die(f"{where}: dependency `{dname}` needs a source, e.g. {{ git = \"...\", version = \"{spec}\" }} (there is no registry yet)")
            if not isinstance(spec, dict):
                die(f"{where}: dependency `{dname}` must be a table")
            unknown = set(spec) - {"git", "path", "version", "tag", "rev", "branch"}
            if unknown:
                die(f"{where}: dependency `{dname}`: unknown key(s) {', '.join(sorted(unknown))}")
            if bool(spec.get("git")) == bool(spec.get("path")):
                die(f"{where}: dependency `{dname}` needs exactly one of git or path")
            refs = [k for k in ("tag", "rev", "branch") if k in spec]
            if len(refs) > 1:
                die(f"{where}: dependency `{dname}` can pin only one of tag, rev, branch")
            if spec.get("path") and refs:
                die(f"{where}: dependency `{dname}`: tag/rev/branch only apply to git")
            out.append(DepSpec(
                name=dname, git=spec.get("git"), path=spec.get("path"),
                req=VersionReq(spec["version"]) if "version" in spec else None,
                tag=spec.get("tag"), rev=spec.get("rev"), branch=spec.get("branch"), dev=dev))
        return out

    return Manifest(root=root, name=name, version=ver, data=data,
                    deps=deps("dependencies", False), dev_deps=deps("dev-dependencies", True), fmt=fmt)


def load_manifest(root: Path) -> Manifest:
    p = root / MANIFEST
    if not p.is_file():
        die(f"no {MANIFEST} in {root}")
    return parse_manifest_text(p.read_text(), root, str(p))


def find_root(start: Path) -> Path:
    p = start.resolve()
    for d in [p, *p.parents]:
        if (d / MANIFEST).is_file():
            return d
    die(f"could not find {MANIFEST} in {start} or any parent directory")


# --------------------------------------------------------------------------
# Git sources (git CLI, so SHA-1 and SHA-256 repositories both work)
# --------------------------------------------------------------------------


def home() -> Path:
    return Path(os.environ.get("COBPKG_HOME", Path.home() / ".cobpkg"))


def norm_url(url: str) -> str:
    u = url.strip().rstrip("/")
    if u.endswith(".git"):
        u = u[:-4]
    m = re.match(r"^([a-z+]+://)([^/]+)(.*)$", u)
    if m:
        u = m.group(1) + m.group(2).lower() + m.group(3)
    return u


def git(*args, cwd=None, capture=True, check=True, binary=False) -> str | bytes:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    r = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=capture)
    if check and r.returncode != 0:
        err = r.stderr.decode(errors="replace").strip() if capture else ""
        die(f"git {' '.join(args[:3])} failed: {err}")
    if not capture:
        return ""
    return r.stdout if binary else r.stdout.decode(errors="replace")


class GitDb:
    """A bare mirror of one remote under $COBPKG_HOME/git/db."""

    _fetched: set[str] = set()

    def __init__(self, url: str, offline: bool):
        self.url = url
        self.key = norm_url(url)
        slug = re.sub(r"[^A-Za-z0-9]+", "-", self.key.split("://")[-1]).strip("-")[-40:]
        self.dir = home() / "git" / "db" / f"{slug}-{hashlib.sha256(self.key.encode()).hexdigest()[:12]}"
        self.offline = offline

    def ensure(self, need_update=True):
        if not (self.dir / "HEAD").is_file():
            if self.offline:
                die(f"{self.url} is not in the cache and --offline was given")
            status("Fetching", self.url)
            self.dir.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.dir.with_name(self.dir.name + f".tmp{os.getpid()}")
            shutil.rmtree(tmp, ignore_errors=True)
            git("clone", "--bare", "--quiet", self.url, str(tmp))
            tmp.rename(self.dir)
            GitDb._fetched.add(self.key)
        elif need_update and not self.offline and self.key not in GitDb._fetched:
            status("Updating", self.url)
            git("-C", str(self.dir), "fetch", "--quiet", "--force", "--tags", "--prune", self.url,
                "+refs/heads/*:refs/heads/*")
            GitDb._fetched.add(self.key)

    def has(self, rev: str) -> bool:
        return (self.dir / "HEAD").is_file() and subprocess.run(
            ["git", "-C", str(self.dir), "cat-file", "-e", rev + "^{commit}"], capture_output=True).returncode == 0

    def rev_parse(self, ref: str) -> str:
        r = subprocess.run(["git", "-C", str(self.dir), "rev-parse", "--verify", "--quiet", ref + "^{commit}"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            die(f"{self.url}: no such ref or commit `{ref}`")
        return r.stdout.strip()

    def tags(self) -> list[tuple[Version, str]]:
        out = []
        for line in git("-C", str(self.dir), "tag", "-l").splitlines():
            v = Version.parse(line)
            if v:
                out.append((v, line))
        return sorted(out, key=lambda t: t[0].key(), reverse=True)

    def show(self, rev: str, path: str) -> str | None:
        r = subprocess.run(["git", "-C", str(self.dir), "show", f"{rev}:{path}"], capture_output=True)
        return r.stdout.decode() if r.returncode == 0 else None

    def object_format(self) -> str:
        r = subprocess.run(["git", "-C", str(self.dir), "rev-parse", "--show-object-format"], capture_output=True, text=True)
        return r.stdout.strip() or "sha1"

    def checkout(self, rev: str) -> Path:
        dest = home() / "git" / "checkouts" / self.dir.name / rev[:16]
        if (dest / ".cobpkg-ok").is_file():
            return dest
        status("Unpacking", f"{self.key} @ {rev[:12]}")
        shutil.rmtree(dest, ignore_errors=True)
        dest.mkdir(parents=True)
        data = git("-C", str(self.dir), "archive", "--format=tar", rev, binary=True)
        with tarfile.open(fileobj=io.BytesIO(data)) as tf:
            tf.extractall(dest, filter="data")
        (dest / ".cobpkg-ok").write_text(rev + "\n")
        return dest


# --------------------------------------------------------------------------
# Lockfile
# --------------------------------------------------------------------------


@dataclass
class Locked:
    name: str
    version: Version
    source: str  # "git+URL" | "path+REL" | "root"
    rev: str | None = None
    dependencies: list[str] = field(default_factory=list)
    root: Path | None = None
    manifest: Manifest | None = None
    pin: str | None = None  # "tag=..", "branch=..", "rev=..": how the git rev was chosen

    def source_desc(self):
        if self.source.startswith("git+"):
            return f"{self.source[4:]}" + (f"?{self.pin}" if self.pin else "") + f"#{self.rev[:12]}"
        if self.source.startswith("path+"):
            return self.source[5:]
        return "root"


def read_lock(root: Path) -> dict[str, Locked]:
    p = root / LOCKFILE
    if not p.is_file():
        return {}
    data = tomllib.loads(p.read_text())
    out = {}
    for e in data.get("package", []):
        src = e.get("source", "root")
        pin = None
        if src.startswith("git+") and "?" in src:
            src, pin = src.split("?", 1)
        out[e["name"]] = Locked(e["name"], Version.parse(e["version"]), src, e.get("rev"),
                                list(e.get("dependencies", [])), pin=pin)
    return out


def q(s: str) -> str:
    return json.dumps(s)


def write_lock(root: Path, pkgs: dict[str, Locked]) -> bool:
    lines = ["# This file is generated by cobpkg. It pins every dependency to an exact commit.",
             "# Commit it for programs; `cobpkg update` changes it.", "version = 1", ""]
    for name in sorted(pkgs):
        p = pkgs[name]
        lines += ["[[package]]", f"name = {q(p.name)}", f"version = {q(str(p.version))}"]
        if p.source != "root":
            src = p.source + (f"?{p.pin}" if p.pin else "")
            lines.append(f"source = {q(src)}")
        if p.rev:
            lines.append(f"rev = {q(p.rev)}")
        if p.dependencies:
            lines.append("dependencies = [" + ", ".join(q(d) for d in sorted(p.dependencies)) + "]")
        lines.append("")
    text = "\n".join(lines)
    path = root / LOCKFILE
    old = path.read_text() if path.is_file() else None
    if old != text:
        path.write_text(text)
        return True
    return False


# --------------------------------------------------------------------------
# Resolution
# --------------------------------------------------------------------------


class Resolver:
    def __init__(self, root: Manifest, lock: dict[str, Locked], update: set[str] | None, offline: bool,
                 include_dev: bool = True):
        self.root = root
        self.lock = lock
        self.update = update  # None = keep everything locked; empty set = update all
        self.offline = offline
        self.include_dev = include_dev
        self.extra: dict[str, list[tuple[VersionReq, str]]] = {}
        self.dbs: dict[str, GitDb] = {}

    def db(self, url) -> GitDb:
        k = norm_url(url)
        if k not in self.dbs:
            self.dbs[k] = GitDb(url, self.offline)
        return self.dbs[k]

    def may_reuse(self, name) -> bool:
        if self.update is None:
            return True
        return bool(self.update) and name not in self.update

    def resolve(self) -> dict[str, Locked]:
        for _ in range(100):
            try:
                return self._attempt()
            except _Retry:
                continue
        die("dependency resolution did not converge")

    def _attempt(self) -> dict[str, Locked]:
        rootl = Locked(self.root.name, self.root.version, "root", root=self.root.root, manifest=self.root)
        chosen: dict[str, Locked] = {self.root.name: rootl}
        reqs: dict[str, list[tuple[DepSpec, str]]] = {}
        queue = [rootl]
        while queue:
            pkg = queue.pop(0)
            m = pkg.manifest
            specs = list(m.deps) + (list(m.dev_deps) if pkg is rootl and self.include_dev else [])
            for spec in specs:
                pkg.dependencies.append(spec.name)
                reqs.setdefault(spec.name, []).append((spec, pkg.name))
                if spec.name == self.root.name:
                    die(f"`{pkg.name}` depends on the root package `{spec.name}` (cycle)")
                if spec.name in chosen:
                    self._check(chosen[spec.name], spec, pkg, reqs[spec.name])
                    continue
                c = self._select(spec, pkg)
                chosen[spec.name] = c
                queue.append(c)
        return chosen

    def _source_of(self, spec: DepSpec, parent: Locked) -> str:
        if spec.git:
            return "git+" + norm_url(spec.git)
        base = parent.root
        p = (base / spec.path).resolve()
        try:
            rel = os.path.relpath(p, self.root.root)
        except ValueError:
            rel = str(p)
        return "path+" + rel.replace(os.sep, "/")

    def _check(self, c: Locked, spec: DepSpec, parent: Locked, all_reqs):
        src = self._source_of(spec, parent)
        if c.source != src:
            die(f"package `{spec.name}` comes from two sources:\n  {c.source}\n  {src} (required by {parent.name})")
        pin_rev = None
        if spec.rev:
            pin_rev = self.db(spec.git).rev_parse(spec.rev) if self.db(spec.git).has(spec.rev) else spec.rev
        if spec.rev and not c.rev.startswith(pin_rev):
            die(f"package `{spec.name}` is pinned to two commits: {c.rev[:12]} and {spec.rev} (required by {parent.name})")
        if spec.req and not spec.req.matches(c.version):
            pinned = c.source.startswith("path+") or c.pin is not None
            known = [r.text for r, _ in self.extra.get(spec.name, [])]
            if pinned or spec.req.text in known:
                self._conflict(spec.name, all_reqs)
            self.extra.setdefault(spec.name, []).append((spec.req, parent.name))
            raise _Retry()

    def _conflict(self, name, all_reqs):
        lines = "\n".join(f"  {who} requires {s.req or s.ref_desc()}" for s, who in all_reqs)
        die(f"no version of `{name}` satisfies every requirement:\n{lines}")

    def _select(self, spec: DepSpec, parent: Locked) -> Locked:
        src = self._source_of(spec, parent)
        extra = [r for r, _ in self.extra.get(spec.name, [])]
        if spec.path:
            root = (parent.root / spec.path).resolve()
            m = load_manifest(root)
            self._name_check(m, spec)
            for r in ([spec.req] if spec.req else []) + extra:
                if not r.matches(m.version):
                    die(f"{spec.name} {m.version} at {root} does not satisfy `{r}`")
            return Locked(m.name, m.version, src, None, root=root, manifest=m)

        db = self.db(spec.git)
        locked = self.lock.get(spec.name)
        want_pin = (f"tag={spec.tag}" if spec.tag else f"rev={spec.rev}" if spec.rev
                    else f"branch={spec.branch}" if spec.branch else None)
        if locked and locked.source == src and locked.rev and self.may_reuse(spec.name) and locked.pin == want_pin \
                and all(r.matches(locked.version) for r in ([spec.req] if spec.req else []) + extra):
            if not db.has(locked.rev):
                db.ensure()
                if not db.has(locked.rev):
                    die(f"{spec.name}: locked commit {locked.rev[:12]} no longer exists in {spec.git}")
            rev = locked.rev
        else:
            db.ensure()
            if spec.tag:
                rev = db.rev_parse("refs/tags/" + spec.tag)
            elif spec.rev:
                rev = db.rev_parse(spec.rev)
            elif spec.branch:
                rev = db.rev_parse("refs/heads/" + spec.branch)
            elif spec.req is not None or extra:
                reqs = ([spec.req] if spec.req else []) + extra
                cands = [(v, t) for v, t in db.tags() if all(r.matches(v) for r in reqs)]
                if not cands:
                    have = ", ".join(str(v) for v, _ in db.tags()[:8]) or "no version tags"
                    die(f"{spec.name}: no tag in {spec.git} matches `{', '.join(map(str, reqs))}` (has: {have})")
                rev = db.rev_parse("refs/tags/" + cands[0][1])
            else:
                rev = db.rev_parse("HEAD")
        text = db.show(rev, MANIFEST)
        if text is None:
            die(f"{spec.name}: {spec.git} @ {rev[:12]} has no {MANIFEST}")
        dest = db.checkout(rev)
        m = parse_manifest_text(text, dest, f"{spec.name}@{rev[:12]}:{MANIFEST}")
        self._name_check(m, spec)
        for r in ([spec.req] if spec.req else []) + extra:
            if not r.matches(m.version):
                die(f"{spec.name}: {spec.git} @ {spec.ref_desc()} is version {m.version}, which does not satisfy `{r}`")
        return Locked(m.name, m.version, src, rev, root=dest, manifest=m, pin=want_pin)

    @staticmethod
    def _name_check(m: Manifest, spec: DepSpec):
        if m.name.lower() != spec.name.lower():
            die(f"dependency `{spec.name}` points at a package named `{m.name}`")


class _Retry(Exception):
    pass


# --------------------------------------------------------------------------
# Workspace state: the include tree that makes `COPY x OF pkg` work
# --------------------------------------------------------------------------


def install(root: Manifest, pkgs: dict[str, Locked]) -> dict:
    state = root.root / STATE_DIR
    inc = state / "include"
    tmp = state / f"include.tmp{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    meta = {"cobpkg": __version__, "root": str(root.root), "include_dirs": [str(inc)], "packages": []}
    for name in sorted(pkgs):
        p = pkgs[name]
        m = p.manifest
        books = {}
        variants = {name, name.lower(), name.upper()}
        main_dir = tmp / name.lower()
        main_dir.mkdir()
        for cb in m.copybooks():
            rel = cb.relative_to(m.copy_dir)
            stem = str(rel.with_suffix("")) if cb.suffix else str(rel)
            ext = cb.suffix or ""
            for nm in {stem, stem.lower(), stem.upper()}:
                for e in {ext, ext.lower(), ext.upper()}:
                    link = main_dir / (nm + e)
                    link.parent.mkdir(parents=True, exist_ok=True)
                    if not link.exists():
                        link.symlink_to(cb.resolve())
            books[stem.upper()] = str(cb.resolve())
        for v in variants - {name.lower()}:
            (tmp / v).symlink_to(name.lower())
        meta["packages"].append({
            "name": name, "version": str(p.version), "source": p.source, "rev": p.rev,
            "root": str(m.root.resolve()), "format": m.fmt, "copy_dir": str(m.copy_dir.resolve()),
            "copybooks": books, "sources": [str(s.resolve()) for s in m.sources()],
            "dependencies": sorted(p.dependencies),
        })
    if inc.exists() or inc.is_symlink():
        shutil.rmtree(inc) if inc.is_dir() and not inc.is_symlink() else inc.unlink()
    tmp.rename(inc)
    (state / "metadata.json").write_text(json.dumps(meta, indent=2) + "\n")
    gi = state / ".gitignore"
    if not gi.exists():
        gi.write_text("*\n")
    return meta


def prepare(args, update: set[str] | None = None, quiet_lock=False) -> tuple[Manifest, dict[str, Locked]]:
    rootdir = find_root(Path(args.manifest_path or "."))
    m = load_manifest(rootdir)
    lock = read_lock(rootdir)
    r = Resolver(m, lock, update, offline=getattr(args, "offline", False))
    pkgs = r.resolve()
    if getattr(args, "locked", False):
        old = {k: (str(v.version), v.rev) for k, v in lock.items() if v.source != "root"}
        new = {k: (str(v.version), v.rev) for k, v in pkgs.items() if v.source != "root"}
        if old != new:
            die(f"{LOCKFILE} needs to be updated but --locked was given")
    for name, p in sorted(pkgs.items()):
        o = lock.get(name)
        if p.source != "root" and (not o or o.rev != p.rev or o.version != p.version):
            verb = "Locking" if not o else "Updating"
            status(verb, f"{name} v{p.version} ({p.source_desc()})")
    for name in sorted(set(lock) - set(pkgs)):
        if lock[name].source != "root":
            status("Removing", f"{name} v{lock[name].version}")
    write_lock(rootdir, pkgs)
    install(m, pkgs)
    return m, pkgs


# --------------------------------------------------------------------------
# Compilers
# --------------------------------------------------------------------------


@dataclass
class Compiler:
    name: str
    exe: str

    @staticmethod
    def get(name: str) -> "Compiler":
        if name == "gnucobol":
            exe = os.environ.get("COBC", "cobc")
        elif name == "gcobol":
            exe = os.environ.get("GCOBOL") or next((c for c in ("gcobol", "gcobol-16", "gcobol-15") if shutil.which(c)), "gcobol")
        else:
            die(f"unknown compiler `{name}` (supported: {', '.join(COMPILERS)})")
        if not shutil.which(exe):
            die(f"{name}: `{exe}` not found on PATH")
        return Compiler(name, exe)

    def fmt_flags(self, fmt: str) -> list[str]:
        if fmt == "auto":
            return []
        if self.name == "gnucobol":
            return ["-free"] if fmt == "free" else ["-fixed"]
        return ["-ffree-form"] if fmt == "free" else ["-ffixed-form"]

    def compile_obj(self, src: Path, obj: Path, fmt: str, incs: list[Path], extra: list[str]) -> list[str]:
        i = [a for d in incs for a in ("-I", str(d))]
        if self.name == "gnucobol":
            return [self.exe, "-c", *self.fmt_flags(fmt), "-fstatic-call", *i, *extra, "-o", str(obj), str(src)]
        return [self.exe, "-c", *self.fmt_flags(fmt), *i, *extra, "-o", str(obj), str(src)]

    def link_exe(self, main: Path, objs: list[Path], exe: Path, fmt: str, incs: list[Path], extra: list[str]) -> list[str]:
        i = [a for d in incs for a in ("-I", str(d))]
        o = [str(x) for x in objs]
        if self.name == "gnucobol":
            return [self.exe, "-x", *self.fmt_flags(fmt), "-fstatic-call", *i, *extra, "-o", str(exe), str(main), *o]
        return [self.exe, "-main", *self.fmt_flags(fmt), *i, *extra, "-o", str(exe), str(main), *o]


def run_cmd(cmd: list[str], verbose: bool) -> None:
    if verbose:
        print("  $ " + shlex.join(cmd), file=sys.stderr)
    r = subprocess.run(cmd, capture_output=True, text=True)
    noise = re.compile(r"_FORTIFY_SOURCE|<command-line>: note: this is the location")
    out = "\n".join(l for l in (r.stdout + r.stderr).splitlines() if not noise.search(l))
    if r.returncode != 0:
        die(f"compile failed: {shlex.join(cmd)}\n{out}")
    if out.strip() and verbose:
        print(out, file=sys.stderr)


OBJ_SOURCES: dict[Path, Path] = {}


def topo(pkgs: dict[str, Locked], root: str) -> list[str]:
    order, seen = [], set()

    def visit(n):
        if n in seen:
            return
        seen.add(n)
        for d in sorted(pkgs[n].dependencies):
            if d in pkgs:
                visit(d)
        order.append(n)

    visit(root)
    return order


def build_libs(m: Manifest, pkgs: dict[str, Locked], comp: Compiler, profile: str, verbose: bool,
               with_dev: bool) -> tuple[list[Path], list[Path]]:
    target = m.root / "target" / comp.name
    inc = [m.root / STATE_DIR / "include"]
    objs = []
    dev_only = set()
    if not with_dev:
        reach, stack = set(), [d.name for d in m.deps]
        while stack:
            n = stack.pop()
            if n in reach or n not in pkgs:
                continue
            reach.add(n)
            stack.extend(pkgs[n].dependencies)
        dev_only = set(pkgs) - reach - {m.name}
    for name in topo(pkgs, m.name):
        if name in dev_only:
            continue
        p = pkgs[name]
        pm = p.manifest
        srcs = pm.sources()
        if not srcs:
            continue
        status("Compiling", f"{name} v{p.version}" + ("" if p.source == "root" else f" ({p.source_desc()})"))
        incs = inc + ([pm.copy_dir] if pm.copy_dir.is_dir() else [])
        for s in srcs:
            obj = target / "obj" / name / (s.relative_to(pm.src_dir).with_suffix(".o").as_posix().replace("/", "__"))
            obj.parent.mkdir(parents=True, exist_ok=True)
            run_cmd(comp.compile_obj(s, obj, pm.fmt, incs, pm.flags(comp.name)), verbose)
            objs.append(obj)
            OBJ_SOURCES[obj] = s.resolve()
    return objs, inc + ([m.copy_dir] if m.copy_dir.is_dir() else [])


def link(m: Manifest, comp: Compiler, main: Path, objs: list[Path], incs: list[Path], out: Path, verbose: bool):
    out.parent.mkdir(parents=True, exist_ok=True)
    run_cmd(comp.link_exe(main, objs, out, m.fmt, incs, m.flags(comp.name)), verbose)


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

TEMPLATE_MANIFEST = """[package]
name = "{name}"
version = "0.1.0"
description = ""
license = "MIT"
format = "fixed"          # fixed | free | auto: how this package's sources are compiled

[dependencies]
# cobstd = {{ git = "https://github.com/cobolverse/cobstd", version = "^0.1" }}
"""

TEMPLATE_MAIN = """      *> {name}: built with cobpkg
       IDENTIFICATION DIVISION.
       PROGRAM-ID. {prog}.
       PROCEDURE DIVISION.
           DISPLAY "Hello from {name}!"
           STOP RUN.
"""


def cmd_new(args):
    d = Path(args.path)
    if d.exists() and any(d.iterdir()):
        die(f"{d} already exists and is not empty")
    d.mkdir(parents=True, exist_ok=True)
    args.path = str(d)
    cmd_init(args)


def cmd_init(args):
    d = Path(args.path).resolve()
    name = args.name or d.name
    if not NAME_RE.match(name):
        die(f"`{name}` is not a valid package name; pass --name")
    if (d / MANIFEST).exists():
        die(f"{d / MANIFEST} already exists")
    (d / MANIFEST).write_text(TEMPLATE_MANIFEST.format(name=name))
    for sub in ("copy", "src", "tests"):
        (d / sub).mkdir(exist_ok=True)
    if not args.lib:
        (d / "bin").mkdir(exist_ok=True)
        mp = d / "bin" / f"{name.lower()}.cbl"
        if not mp.exists():
            mp.write_text(TEMPLATE_MAIN.format(name=name, prog=name.upper()[:30]))
    gi = d / ".gitignore"
    lines = gi.read_text().splitlines() if gi.exists() else []
    for l in ("/target/", "/.cobpkg/"):
        if l not in lines:
            lines.append(l)
    gi.write_text("\n".join(lines) + "\n")
    status("Created", f"{'library' if args.lib else 'program'} package `{name}`")


def edit_deps(root: Path, table: str, name: str, value: str | None):
    """Add/replace/remove one entry in a dependency table, keeping the rest of the file."""
    p = root / MANIFEST
    lines = p.read_text().splitlines()
    hdr = f"[{table}]"
    start = next((i for i, l in enumerate(lines) if l.strip() == hdr), None)
    if start is None:
        if value is None:
            return False
        lines += ["", hdr, f"{name} = {value}"]
        p.write_text("\n".join(lines) + "\n")
        return True
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"^\s*\[", lines[i])), len(lines))
    key = re.compile(rf"^\s*{re.escape(name)}\s*=")
    idx = next((i for i in range(start + 1, end) if key.match(lines[i])), None)
    if idx is not None:
        if value is None:
            del lines[idx]
        else:
            lines[idx] = f"{name} = {value}"
    elif value is None:
        return False
    else:
        ins = end
        while ins > start + 1 and not lines[ins - 1].strip():
            ins -= 1
        lines.insert(ins, f"{name} = {value}")
    p.write_text("\n".join(lines) + "\n")
    return True


def cmd_add(args):
    root = find_root(Path(args.manifest_path or "."))
    if bool(args.git) == bool(args.path):
        die("give exactly one of --git URL or --path DIR")
    parts = [f"git = {q(args.git)}" if args.git else f"path = {q(args.path)}"]
    for k in ("tag", "rev", "branch"):
        if getattr(args, k):
            parts.append(f"{k} = {q(getattr(args, k))}")
    if args.version:
        VersionReq(args.version)
        parts.append(f"version = {q(args.version)}")
    elif args.git and not (args.tag or args.rev or args.branch):
        # cargo-like default: newest release tag, caret requirement
        db = GitDb(args.git, offline=False)
        db.ensure()
        tags = [v for v, _ in db.tags() if not v.pre]
        if tags:
            v = tags[0]
            req = f"^{v.major}.{v.minor}" if v.major == 0 else f"^{v.major}"
            parts.append(f"version = {q(req)}")
    edit_deps(root, "dev-dependencies" if args.dev else "dependencies", args.name, "{ " + ", ".join(parts) + " }")
    status("Adding", f"{args.name} ({', '.join(parts)})")
    prepare(args)


def cmd_remove(args):
    root = find_root(Path(args.manifest_path or "."))
    if not (edit_deps(root, "dependencies", args.name, None) or edit_deps(root, "dev-dependencies", args.name, None)):
        die(f"`{args.name}` is not a dependency")
    status("Removing", args.name)
    prepare(args)


def cmd_fetch(args):
    prepare(args)


def cmd_update(args):
    prepare(args, update=set(args.packages))


def cmd_build(args, with_dev=False) -> tuple[Manifest, dict, Compiler, list[Path], list[Path]]:
    m, pkgs = prepare(args)
    comp = Compiler.get(args.compiler)
    objs, incs = build_libs(m, pkgs, comp, "debug", args.verbose, with_dev)
    bins = m.bins()
    if getattr(args, "bin", None):
        bins = [b for b in bins if b[0] == args.bin.lower()]
        if not bins:
            die(f"no binary named `{args.bin}`")
    if not getattr(args, "lib_only", False):
        for name, path in bins:
            status("Linking", f"target/{comp.name}/bin/{name}")
            link(m, comp, path, objs, incs, m.root / "target" / comp.name / "bin" / name, args.verbose)
    return m, pkgs, comp, objs, incs


def cmd_run(args):
    m, pkgs, comp, objs, incs = cmd_build(args)
    bins = m.bins()
    if args.bin:
        bins = [b for b in bins if b[0] == args.bin.lower()]
    if len(bins) != 1:
        die("pick a binary with --bin: " + ", ".join(b[0] for b in m.bins()) if bins else "this package has no bin/ programs")
    exe = m.root / "target" / comp.name / "bin" / bins[0][0]
    status("Running", str(exe.relative_to(m.root)))
    rest = args.args[1:] if args.args[:1] == ["--"] else args.args
    sys.stdout.flush()
    os.execv(str(exe), [str(exe), *rest])


def cmd_test(args):
    args.lib_only = True
    m, pkgs, comp, objs, incs = cmd_build(args, with_dev=True)
    tdir = m.root / "tests"
    tests = sorted(p for p in tdir.glob("*") if p.suffix in SRC_EXTS) if tdir.is_dir() else []
    suites = sorted(tdir.rglob("*.cut")) if tdir.is_dir() else []
    if args.filter:
        tests = [t for t in tests if args.filter in t.stem]
        suites = [t for t in suites if args.filter in t.stem]
    passed = failed = 0
    results = []
    for t in tests:
        exe = m.root / "target" / comp.name / "tests" / t.stem
        t0 = time.time()
        try:
            link(m, comp, t, objs, incs, exe, args.verbose)
        except CobpkgError as e:
            failed += 1
            results.append((t.stem, False, str(e), time.time() - t0))
            print(f"  FAIL  {t.stem} (does not compile)\n{indent(str(e))}")
            continue
        env = dict(os.environ, COBPKG_TEST_DIR=str(tdir))
        try:
            r = subprocess.run([str(exe)], capture_output=True, text=True, cwd=m.root, timeout=args.timeout, env=env)
            out, rc = r.stdout, r.returncode
        except subprocess.TimeoutExpired:
            out, rc = "", "timeout"
        expect = t.with_suffix(".out")
        why = None
        if rc != 0:
            why = f"exit status {rc}"
        elif expect.is_file() and norm_out(expect.read_text()) != norm_out(out):
            why = "output differs from " + expect.name + "\n" + diff(expect.read_text(), out)
        elif re.search(r"^\s*(FAIL|NOT OK)\b", out, re.M):
            why = "test printed FAIL"
        dt = time.time() - t0
        if why:
            failed += 1
            print(f"  FAIL  {t.stem}  ({why.splitlines()[0]})")
            body = why.split("\n", 1)[1] if "\n" in why else out
            print(indent(body.rstrip()))
        else:
            passed += 1
            print(f"  PASS  {t.stem}")
            if args.verbose and out.strip():
                print(indent(out.rstrip()))
        results.append((t.stem, why is None, why or out, dt))
    if tests:
        print(f"\n{len(tests)} tests [{comp.name}]: {passed} passed, {failed} failed")
    junit_parts = []
    cut_failed = False
    if suites:
        cut_failed = run_cutlass(m, comp, objs, incs, suites, args, junit_parts)
    if args.junit:
        write_junit(Path(args.junit), m.name, comp.name, results, junit_parts)
    if failed or cut_failed or (not tests and not suites and not args.allow_empty):
        if not tests and not suites:
            print("no tests found in tests/ (*.cbl programs or *.cut cutlass suites)")
        sys.exit(1)


# --------------------------------------------------------------------------
# cutlass suites (tests/*.cut): https://github.com/cobolverse/cutlass
# --------------------------------------------------------------------------

CUTLASS_GIT = "https://github.com/cobolverse/cutlass"


def find_cutlass(m: Manifest, args) -> list[str]:
    """The command that runs cutlass: --cutlass, $CUTLASS, [test] cutlass in
    the manifest, cutlass on PATH, or else cobolverse/cutlass fetched into the
    git cache."""
    py = [sys.executable or "python3"]
    given = getattr(args, "cutlass", None) or os.environ.get("CUTLASS")
    if given:
        p = Path(given)
        return py + [str(p)] if p.suffix == ".py" else shlex.split(given)
    spec = m.data.get("test", {}).get("cutlass")
    if isinstance(spec, str):
        p = (m.root / spec).resolve()
        if not p.is_file():
            die(f"[test] cutlass = {spec!r}: no such file")
        return py + [str(p)]
    if spec is None:
        for name in ("cutlass", "cutlass.py"):
            w = shutil.which(name)
            if w:
                return py + [w] if w.endswith(".py") else [w]
        spec = {"git": CUTLASS_GIT}
    if not isinstance(spec, dict) or not spec.get("git"):
        die("[test] cutlass must be a path, or { git = URL, rev / tag / branch = ... }")
    db = GitDb(spec["git"], offline=getattr(args, "offline", False))
    ref = (f"refs/tags/{spec['tag']}" if spec.get("tag") else spec.get("rev")
           or (f"refs/heads/{spec['branch']}" if spec.get("branch") else "HEAD"))
    if not (ref == spec.get("rev") and db.has(ref)):
        db.ensure()
    rev = db.rev_parse(ref)
    tool = db.checkout(rev) / "cutlass.py"
    if not tool.is_file():
        die(f"{spec['git']} @ {rev[:12]} has no cutlass.py")
    status("Using", f"cutlass ({norm_url(spec['git'])}#{rev[:12]})")
    return py + [str(tool)]


def suite_program(suite: Path) -> Path | None:
    """The program a .cut suite tests: its PROGRAM line, or NAME.cbl/.cob."""
    for line in suite.read_text(errors="replace").splitlines():
        mt = re.match(r'^\s*PROGRAM\s+["\']([^"\']+)["\']', line, re.I)
        if mt:
            return (suite.parent / mt.group(1)).resolve()
    for ext in SRC_EXTS:
        p = suite.with_suffix(ext)
        if p.is_file():
            return p.resolve()
    return None


def run_cutlass(m: Manifest, comp: Compiler, objs: list[Path], incs: list[Path], suites: list[Path],
                args, junit_parts: list[Path]) -> bool:
    """Run each suite with cutlass, linking every compiled src/ object except
    the program under test (cutlass compiles that one itself). Returns True if
    anything failed."""
    cmd0 = find_cutlass(m, args)
    env = dict(os.environ)
    env["COBC" if comp.name == "gnucobol" else "GCOBOL"] = comp.exe
    failed = False
    outdir = m.root / "target" / comp.name / "cutlass"
    outdir.mkdir(parents=True, exist_ok=True)
    for suite in suites:
        prog = suite_program(suite)
        link_objs = [o for o in objs if OBJ_SOURCES.get(o) != prog]
        if comp.name == "gnucobol":
            # cutlass puts these flags before the program, and cobc -x makes
            # its first input the main program, so objects go to the linker
            extra = ["-fstatic-call"] + m.flags(comp.name) + [a for o in link_objs for a in ("-Q", str(o))]
        else:
            # gcobol: -main names the next source file's program as main
            extra = m.flags(comp.name) + [str(o) for o in link_objs] + ["-main"]
        flag = "--cobc-flags" if comp.name == "gnucobol" else "--gcobol-flags"
        cmd = cmd0 + [str(suite), "-c", comp.name, f"{flag}={shlex.join(extra)}",
                      "--timeout", str(args.timeout)]
        for d in incs:
            cmd += ["-I", str(d)]
        if m.fmt in ("fixed", "free"):
            cmd += ["--format", m.fmt]
        if args.junit:
            part = outdir / (suite.stem + ".xml")
            cmd += ["--junit", str(part)]
            junit_parts.append(part)
        if args.verbose:
            cmd.append("-v")
            print("  $ " + shlex.join(cmd), file=sys.stderr)
        sys.stdout.flush()
        r = subprocess.run(cmd, cwd=m.root, env=env)
        if r.returncode != 0:
            failed = True
    return failed


def norm_out(s: str) -> list[str]:
    return [l.rstrip() for l in s.rstrip("\n").splitlines()]


def diff(a: str, b: str) -> str:
    import difflib
    return "\n".join(difflib.unified_diff(norm_out(a), norm_out(b), "expected", "actual", lineterm="", n=1))


def indent(s: str, n=8) -> str:
    return "\n".join(" " * n + l for l in s.splitlines())


def write_junit(path: Path, suite: str, comp: str, results, parts=()):
    """One JUnit file: the tests/*.cbl suite plus every cutlass suite."""
    import xml.etree.ElementTree as ET
    root = ET.Element("testsuites")
    if results:
        fails = sum(1 for r in results if not r[1])
        ts = ET.SubElement(root, "testsuite", name=f"{suite} [{comp}]", tests=str(len(results)),
                           failures=str(fails), errors="0")
        for name, ok, msg, dt in results:
            tc = ET.SubElement(ts, "testcase", classname=suite, name=name, time=f"{dt:.3f}")
            if not ok:
                f = ET.SubElement(tc, "failure", message=msg.splitlines()[0] if msg else "failed")
                f.text = msg
    for part in parts:
        try:
            other = ET.parse(part).getroot()
        except (OSError, ET.ParseError):
            continue
        for ts in ([other] if other.tag == "testsuite" else other.findall("testsuite")):
            root.append(ts)
    for k in ("tests", "failures", "errors"):
        root.set(k, str(sum(int(ts.get(k, "0")) for ts in root.findall("testsuite"))))
    path.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(path, encoding="UTF-8", xml_declaration=True)


def cmd_tree(args):
    m, pkgs = prepare(args)

    def show(n, prefix, last, seen, top=False):
        p = pkgs[n]
        label = f"{n} v{p.version}" + ("" if p.source == "root" else f" ({p.source_desc()})")
        if top:
            print(label)
        else:
            print(prefix + ("└── " if last else "├── ") + label + (" (*)" if n in seen else ""))
        if n in seen and not top:
            return
        seen.add(n)
        kids = sorted(d for d in p.dependencies if d in pkgs)
        for i, k in enumerate(kids):
            show(k, prefix + ("" if top else ("    " if last else "│   ")), i == len(kids) - 1, seen)

    show(m.name, "", True, set(), top=True)


def cmd_metadata(args):
    m, pkgs = prepare(args)
    print((m.root / STATE_DIR / "metadata.json").read_text(), end="")


def cmd_flags(args):
    m, pkgs = prepare(args)
    inc = m.root / STATE_DIR / "include"
    if args.kind == "include":
        print(inc)
        return
    comp = args.compiler
    print(shlex.join(["-I", str(inc)] + (["-I", str(m.copy_dir)] if m.copy_dir.is_dir() else [])))


def cmd_clean(args):
    root = find_root(Path(args.manifest_path or "."))
    for d in ("target", STATE_DIR):
        shutil.rmtree(root / d, ignore_errors=True)
    status("Removed", "target/ and .cobpkg/")


def cmd_package(args):
    """Check a library is ready to tag: manifest, copybooks, sources, and a clean build."""
    m, pkgs = prepare(args)
    books = m.copybooks()
    srcs = m.sources()
    if not books and not srcs:
        die("nothing to publish: copy/ and src/ are both empty")
    long = [b for b in books if len(b.stem) > 30]
    if long:
        die("copybook names longer than 30 characters: " + ", ".join(b.name for b in long))
    tag = f"v{m.version}"
    print(f"{m.name} v{m.version}: {len(books)} copybooks, {len(srcs)} source files")
    print(f"publish by pushing a tag:  git tag {tag} && git push origin {tag}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="cobpkg", description="A cargo-style package manager for COBOL")
    ap.add_argument("--version", action="version", version=f"cobpkg {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, compile=False):
        p.add_argument("--manifest-path", metavar="DIR", help="package directory (default: search upward from .)")
        p.add_argument("--offline", action="store_true", help="use only the local git cache")
        p.add_argument("--locked", action="store_true", help=f"fail if {LOCKFILE} would change")
        if compile:
            p.add_argument("-c", "--compiler", default=os.environ.get("COBPKG_COMPILER", "gnucobol"),
                           choices=COMPILERS)
            p.add_argument("-v", "--verbose", action="store_true")
        return p

    p = sub.add_parser("new", help="create a package in a new directory")
    p.add_argument("path")
    p.add_argument("--name")
    p.add_argument("--lib", action="store_true", help="a library (no bin/)")
    p.set_defaults(fn=cmd_new)
    p = sub.add_parser("init", help="create a package in an existing directory")
    p.add_argument("path", nargs="?", default=".")
    p.add_argument("--name")
    p.add_argument("--lib", action="store_true")
    p.set_defaults(fn=cmd_init)
    p = common(sub.add_parser("add", help="add a dependency"))
    p.add_argument("name")
    p.add_argument("--git")
    p.add_argument("--path")
    p.add_argument("--version", dest="version", metavar="REQ")
    p.add_argument("--tag")
    p.add_argument("--rev")
    p.add_argument("--branch")
    p.add_argument("--dev", action="store_true", help="add to [dev-dependencies] (tests only)")
    p.set_defaults(fn=cmd_add)
    p = common(sub.add_parser("remove", help="remove a dependency"))
    p.add_argument("name")
    p.set_defaults(fn=cmd_remove)
    common(sub.add_parser("fetch", help="resolve, lock and download dependencies")).set_defaults(fn=cmd_fetch)
    common(sub.add_parser("lock", help="alias for fetch")).set_defaults(fn=cmd_fetch)
    p = common(sub.add_parser("update", help="move locked dependencies to the newest allowed versions"))
    p.add_argument("packages", nargs="*", help="only these packages (default: all)")
    p.set_defaults(fn=cmd_update)
    p = common(sub.add_parser("build", help="compile the package and its dependencies"), compile=True)
    p.add_argument("--bin")
    p.add_argument("--lib-only", action="store_true", help="compile src/ only, link no bin/")
    p.set_defaults(fn=cmd_build)
    p = common(sub.add_parser("run", help="build and run a bin/ program"), compile=True)
    p.add_argument("--bin")
    p.add_argument("args", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_run)
    p = common(sub.add_parser("test", help="build and run tests/*.cbl and cutlass suites tests/*.cut"), compile=True)
    p.add_argument("filter", nargs="?")
    p.add_argument("--junit", metavar="FILE")
    p.add_argument("--timeout", type=float, default=60)
    p.add_argument("--allow-empty", action="store_true")
    p.add_argument("--cutlass", metavar="PATH", help="cutlass.py to run tests/*.cut with (or $CUTLASS)")
    p.set_defaults(fn=cmd_test)
    common(sub.add_parser("tree", help="show the dependency tree")).set_defaults(fn=cmd_tree)
    common(sub.add_parser("metadata", help="print resolved packages and copybook paths as JSON")).set_defaults(fn=cmd_metadata)
    p = common(sub.add_parser("flags", help="print compiler flags for COPY ... OF <package>"))
    p.add_argument("kind", nargs="?", default="compile", choices=["compile", "include"])
    p.add_argument("-c", "--compiler", default="gnucobol", choices=COMPILERS)
    p.set_defaults(fn=cmd_flags)
    p = sub.add_parser("clean", help="remove target/ and .cobpkg/")
    p.add_argument("--manifest-path", metavar="DIR")
    p.set_defaults(fn=cmd_clean)
    common(sub.add_parser("package", help="check a library is ready to tag")).set_defaults(fn=cmd_package)

    args = ap.parse_args(argv)
    try:
        args.fn(args)
    except CobpkgError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(101)


if __name__ == "__main__":
    main()
