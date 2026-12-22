#!/usr/bin/env python3
"""Build the GitHub Pages site: python3 site/build.py [--out _site]

Runs cobpkg the way the page shows it, against cobstd on GitHub, and records what it said.
Needs cobc, git and the network.
"""
import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
import cobpkg  # noqa: E402

PAGE = ["index.html", "kit.css", "theme.css", "kit.js", "app.js", "versions.js", "fonts"]
SHELF = ["0.9.0", "1.0.0", "1.2.0", "1.2.5", "1.3.0", "1.10.0", "2.0.0-rc.1", "2.0.0", "2.1.0"]
# check.mjs holds versions.js to cobpkg's answers for these.
REQUIREMENTS = ["*", "1", "1.2", "1.2.0", "^1.2", "^1.2.3", "^0.9", "^0.9.1", "^0", "0.0.3", "~1", "~1.2", "~1.2.3", "=1.2", "=1.2.5", "=2.0.0",
                "=2.0.0-rc.1", ">1.2", ">=1.2", "<2", "<=1.3.0", ">=1.0, <2", ">=1.2, <1.10", "1.*", "1.2.*", "=1.2.*", "v1.2", " ^ 1.2 ",
                ">=2.0.0", "<1.0.0", "", "1,2", "one", "1.2.3.4", "=>1", "^", "1.x"]


def accepts(text):
    try:
        req = cobpkg.VersionReq(text)
    except cobpkg.CobpkgError:
        return None
    return [v for v in SHELF if req.matches(cobpkg.Version.parse(v))]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="_site")
    out = pathlib.Path(ap.parse_args().out).resolve()
    shutil.rmtree(out, ignore_errors=True)
    (out / "data").mkdir(parents=True)
    for name in PAGE:
        (shutil.copytree if (HERE / name).is_dir() else shutil.copy)(HERE / name, out / name)

    session = []
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "COBPKG_HOME": f"{tmp}/home", "NO_COLOR": "1"}

        def say(cwd, *args, show=True):
            run = subprocess.run([sys.executable, str(ROOT / "cobpkg.py"), *args], cwd=cwd, env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True)
            said = "\n".join(line for line in run.stdout.splitlines() if "_FORTIFY_SOURCE" not in line and "<command-line>" not in line)
            if run.returncode:
                sys.exit(f"cobpkg {' '.join(args)} failed:\n{run.stdout}")
            if show:
                session.append({"cmd": "cobpkg " + " ".join(args), "out": said})
            return said

        say(tmp, "new", "invoices")
        say(f"{tmp}/invoices", "add", "cobstd", "--git", "https://github.com/cobolverse/cobstd")
        say(f"{tmp}/invoices", "run")
        lock = tomllib.loads(pathlib.Path(f"{tmp}/invoices/cobpkg.lock").read_text())
        shutil.copytree(ROOT / "examples/order-report", f"{tmp}/order-report", ignore=shutil.ignore_patterns("target", ".cobpkg", "cobpkg.lock"))
        say(f"{tmp}/order-report", "tree")
        invoice = say(f"{tmp}/order-report", "run", show=False)

    expected = (ROOT / "examples/order-report/expected.txt").read_text().strip()
    assert expected in invoice, invoice
    source = (ROOT / "examples/order-report/bin/order-report.cbl").read_text()
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    (out / "data/site.json").write_text(json.dumps({
        "commit": commit, "session": session, "package": next(p for p in lock["package"] if p["name"] == "cobstd"),
        "invoice": expected, "source": source, "order": (ROOT / "examples/order-report/order.json").read_text(),
        "calls": len(re.findall(r'CALL "STD-', source)), "shelf": SHELF, "accepts": {r: accepts(r) for r in REQUIREMENTS}}))
    print(f"built {out}: {len(session)} commands")


if __name__ == "__main__":
    main()
