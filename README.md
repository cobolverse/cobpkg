# cobpkg

**[cobolverse.github.io/cobpkg](https://cobolverse.github.io/cobpkg/)**: how it works, and a place to try version requirements.

**A cargo-style package manager for COBOL.** A manifest, a lockfile,
dependencies straight from git, and copybooks that resolve to the exact
version you locked:

```cobol
       WORKING-STORAGE SECTION.
       COPY JSON OF COBSTD.
       COPY DATE OF COBSTD.
```

```console
$ cobpkg new invoices && cd invoices
$ cobpkg add cobstd --git https://github.com/cobolverse/cobstd
      Adding cobstd (git = "https://github.com/cobolverse/cobstd", version = "^0.1")
     Locking cobstd v0.1.0 (https://github.com/cobolverse/cobstd#ed833b9d7d1c)
$ cobpkg run
   Compiling cobstd v0.1.0 (https://github.com/cobolverse/cobstd#ed833b9d7d1c)
     Linking target/gnucobol/bin/invoices
     Running target/gnucobol/bin/invoices
Hello from invoices!
```

One Python file, standard library only (3.11+). It drives GnuCOBOL (`cobc`) or
gcobol (GCC's COBOL front end), and it fetches with the `git` command, so
dependencies can live in SHA-1 **or SHA-256** repositories.

## Install

```sh
curl -fsSLo ~/.local/bin/cobpkg https://raw.githubusercontent.com/cobolverse/cobpkg/main/cobpkg.py
chmod +x ~/.local/bin/cobpkg
```

Or copy `cobpkg.py` into your repository and run `python3 cobpkg.py`.

## How `COPY x OF package` works

COBOL has always had library-qualified copybooks: `COPY text-name OF
library-name`. Compilers look for `library-name/text-name` under their include
path. cobpkg builds that path for you.

On every build, cobpkg resolves the dependency graph, writes `cobpkg.lock`, and
generates `.cobpkg/include/`, one directory per package, linking each
copybook under its lower- and upper-case names (`json.cpy`, `JSON.cpy`,
`JSON.CPY`), so `COPY JSON OF COBSTD` and `COPY json OF cobstd` both work on a
case-sensitive file system. Every compile gets `-I .cobpkg/include`.

Because the include tree points at the locked commit, two projects that lock
different versions of the same package each see their own copybooks.

## Packages

```
mypkg/
├── cobpkg.toml      the manifest
├── cobpkg.lock      generated; commit it for programs
├── copy/            copybooks other packages use as COPY name OF mypkg
├── src/             subprograms, compiled and linked into every consumer
├── bin/             main programs: bin/report.cbl -> target/<compiler>/bin/report
└── tests/           NAME.cbl test programs: pass = exit 0 (+ matching NAME.out)
                     NAME.cut cutlass suites: unit tests of any paragraph
```

### cobpkg.toml

```toml
[package]
name = "invoices"          # a COBOL word: letters, digits, hyphens, max 30
version = "0.1.0"          # semver; a git tag vX.Y.Z publishes it
format = "fixed"           # fixed | free | auto: how THIS package compiles

[dependencies]
cobstd  = { git = "https://github.com/cobolverse/cobstd", version = "^0.1" }
legacy  = { git = "https://example.com/team/legacy.git", tag = "release-7" }
pinned  = { git = "https://example.com/team/pinned.git", rev = "9f1c2e4" }
nightly = { git = "https://example.com/team/nightly.git", branch = "main" }
shared  = { path = "../shared-copybooks" }

[dev-dependencies]         # only for tests/
fixtures = { path = "../fixtures" }

[build]
gnucobol-flags = ["-std=ibm"]
gcobol-flags = ["-dialect", "ibm"]

[test]                     # which cutlass runs tests/*.cut (optional)
cutlass = { git = "https://github.com/cobolverse/cutlass", rev = "a47dd94048e5" }
```

Each package compiles with its own `format` and flags, so a free-format
library can serve a fixed-format program.

**Versions.** `version` is a requirement over the repository's tags
(`v1.2.3` or `1.2.3`): `^1.2` (default for a bare `1.2`), `~1.2.3`, `=1.0.0`,
`>=1.0, <2`, `*`. Pre-release tags only match an exact `=` requirement. There
is one version of each package in a build; when two packages ask for
different ranges, cobpkg backs off to the newest version both accept, or
names everyone's requirement when none does.

**Lockfile.** `cobpkg.lock` records every package's version, source and full
commit id. Builds reuse it, `cobpkg update [name]` moves it forward, and
`--locked` makes CI fail if the lockfile would change.

## Commands

| Command | |
|---|---|
| `cobpkg new PATH [--lib]` / `init` | create a package |
| `cobpkg add NAME --git URL [--version REQ \| --tag T \| --rev R \| --branch B] [--dev]` | add a dependency (defaults to `^` the newest tag) |
| `cobpkg add NAME --path DIR` | add a local dependency |
| `cobpkg remove NAME` | |
| `cobpkg fetch` | resolve, lock, download, build the include tree |
| `cobpkg update [NAME...]` | newest allowed versions |
| `cobpkg build [-c gnucobol\|gcobol] [--bin NAME]` | compile `src/` of every package, link `bin/` |
| `cobpkg run [--bin NAME] [-- ARGS]` | build and run |
| `cobpkg test [FILTER] [--junit FILE] [--cutlass PATH]` | build and run `tests/*.cbl`, then `tests/*.cut` with cutlass |
| `cobpkg tree` | the dependency tree |
| `cobpkg metadata` | JSON: packages, commits, copybook paths, include dirs |
| `cobpkg flags [include]` | `-I` flags for other tools |
| `cobpkg package` | check a library is ready to tag |
| `cobpkg clean` | remove `target/` and `.cobpkg/` |

Common flags: `--offline` (cache only), `--locked`, `--manifest-path DIR`,
`-v` (show compiler commands). Set `COBPKG_COMPILER=gcobol` to change the
default compiler, `COBC` / `GCOBOL` to pick the executables, and `COBPKG_HOME`
(default `~/.cobpkg`) for the git cache.

## Testing

`cobpkg test` runs two kinds of test, after compiling every package's `src/`:

- **`tests/NAME.cbl`** is a main program. It passes if it exits 0, prints no
  line starting `FAIL`, and its output matches `tests/NAME.out` when that
  file exists.
- **`tests/NAME.cut`** is a [cutlass](https://github.com/cobolverse/cutlass) suite:
  unit tests that `PERFORM` a program's own paragraphs and `EXPECT` its
  `WORKING-STORAGE`, with no changes to the program.

```cobol
       TESTSUITE "STD-STR internals"
       PROGRAM "../src/str.cbl"

       TESTCASE "SPLIT keeps empty parts"
           MOVE ",a,,b," TO STD-STR-TEXT
           MOVE "," TO STD-STR-ARG
           PERFORM SET-LENGTHS
           PERFORM DO-SPLIT
           EXPECT STD-STR-PART-COUNT TO BE 5
```

cobpkg gives cutlass the include tree, so `COPY x OF pkg` works in the program
under test, and links every compiled `src/` object except the program under
test itself, so its `CALL`s into dependencies resolve. `--junit FILE` writes one
file with both kinds of test.

cutlass comes from `--cutlass PATH`, then `$CUTLASS`, then `[test] cutlass` in
the manifest (a path, or a git source pinned by `rev`, `tag` or `branch`), then
`cutlass` on `PATH`, and otherwise the latest cobolverse/cutlass, fetched into the
git cache. Pin a `rev` for reproducible CI. (cutlass's repository uses SHA-256
object ids, which cobpkg fetches like any other.)

## Publishing a package

Push the repository, then tag it:

```sh
cobpkg package          # checks names and builds
git tag v0.2.0 && git push origin v0.2.0
```

There is no registry: a package is a git repository with a `cobpkg.toml`, and
a version is a tag.

## Other tools

- **cobls** (the COBOL language server) resolves `COPY x OF pkg` when its
  `copybookPaths` include `.cobpkg/include`; `cobpkg metadata` lists every
  copybook's real path.
- **Any compiler**: `cobpkg flags` prints the include flags, and `cobpkg
  metadata` lists each package's `src/` files in dependency order.

## Why not cargo?

cargo's git fetching can't read SHA-256 repositories, it would need a Rust
crate around every COBOL library, and it doesn't know about copybooks. cobpkg
keeps the parts that matter (semver, a lockfile, git sources) and adds the one
COBOL needs: `COPY ... OF` that follows the lockfile.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The suite builds real SHA-1 and SHA-256 git repositories as fixtures and, when
`cobc` or `gcobol` is installed, compiles and runs programs against them. CI
runs it on GnuCOBOL 3.1 (Ubuntu 24.04), GnuCOBOL 3.2 and gcobol 16.2
(Ubuntu 26.10), and builds `examples/order-report` against the published
[cobstd](https://github.com/cobolverse/cobstd).
