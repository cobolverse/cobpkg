"""Tests for cobpkg. Run: python3 -m unittest discover -s tests -v

Dependencies are real git repositories (SHA-1 and SHA-256) built in a
temporary directory and fetched over file:// URLs. The compile tests run
when cobc (GnuCOBOL) or gcobol is on PATH and are skipped otherwise.
"""
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import cobpkg  # noqa: E402

GIT_ENV = {
    "GIT_AUTHOR_NAME": "cobpkg-test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "cobpkg-test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
}


def sh(*args, cwd=None):
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, env={**os.environ, **GIT_ENV})
    if r.returncode:
        raise RuntimeError(f"{args}: {r.stderr}")
    return r.stdout


class Repo:
    """A library package in its own git repository."""

    def __init__(self, root: Path, name: str, fmt="sha1"):
        self.dir = root / f"{name}-{fmt}"
        self.name = name
        self.dir.mkdir(parents=True)
        sh("git", "init", "-q", f"--object-format={fmt}", "-b", "main", cwd=self.dir)
        self.url = "file://" + str(self.dir)

    def release(self, version, deps="", greeting=None, tag=True):
        greeting = greeting or f"{self.name} {version}"
        (self.dir / "copy").mkdir(exist_ok=True)
        (self.dir / "src").mkdir(exist_ok=True)
        (self.dir / "cobpkg.toml").write_text(
            f'[package]\nname = "{self.name}"\nversion = "{version}"\n\n[dependencies]\n{deps}')
        (self.dir / "copy" / "greeting.cpy").write_text(
            f'       01 GREETING PIC X(30) VALUE "{greeting}".\n')
        prog = (self.name.upper().replace("-", "") + "-HELLO")[:30]
        (self.dir / "src" / "hello.cbl").write_text(
            "       IDENTIFICATION DIVISION.\n"
            f"       PROGRAM-ID. {prog}.\n"
            "       DATA DIVISION.\n"
            "       WORKING-STORAGE SECTION.\n"
            f"       COPY GREETING OF {self.name.upper()}.\n"
            "       PROCEDURE DIVISION.\n"
            "           DISPLAY GREETING\n"
            "           GOBACK.\n")
        sh("git", "add", "-A", cwd=self.dir)
        sh("git", "commit", "-q", "-m", f"v{version}", cwd=self.dir)
        if tag:
            sh("git", "tag", f"v{version}", cwd=self.dir)
        return sh("git", "rev-parse", "HEAD", cwd=self.dir).strip()


def run(*argv, cwd):
    """Run the cobpkg CLI in-process; return (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    old = os.getcwd()
    os.chdir(cwd)
    code = 0
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cobpkg.main(list(argv))
            except SystemExit as e:
                code = e.code or 0
    finally:
        os.chdir(old)
        cobpkg.GitDb._fetched.clear()
    return code, out.getvalue(), err.getvalue()


class VersionTests(unittest.TestCase):
    def m(self, req, ver):
        return cobpkg.VersionReq(req).matches(cobpkg.Version.parse(ver))

    def test_caret(self):
        self.assertTrue(self.m("^1.2", "1.9.0"))
        self.assertFalse(self.m("^1.2", "2.0.0"))
        self.assertFalse(self.m("^1.2", "1.1.9"))
        self.assertTrue(self.m("^0.2", "0.2.7"))
        self.assertFalse(self.m("^0.2", "0.3.0"))
        self.assertTrue(self.m("^0.0.3", "0.0.3"))
        self.assertFalse(self.m("^0.0.3", "0.0.4"))
        self.assertTrue(self.m("1.2", "1.5.0"))  # bare = caret

    def test_tilde_exact_ranges(self):
        self.assertTrue(self.m("~1.2.3", "1.2.9"))
        self.assertFalse(self.m("~1.2.3", "1.3.0"))
        self.assertTrue(self.m("=1.0.0", "1.0.0"))
        self.assertFalse(self.m("=1.0.0", "1.0.1"))
        self.assertTrue(self.m(">=1.0, <1.4", "1.3.9"))
        self.assertFalse(self.m(">=1.0, <1.4", "1.4.0"))
        self.assertTrue(self.m("*", "7.0.0"))
        self.assertTrue(self.m("1.*", "1.8.0"))

    def test_prerelease_needs_exact(self):
        self.assertFalse(self.m("^1.0", "1.1.0-beta.1"))
        self.assertTrue(self.m("=1.1.0-beta.1", "1.1.0-beta.1"))

    def test_ordering(self):
        vs = sorted(["1.0.0", "1.0.0-rc.1", "0.9.10", "0.9.9"], key=lambda s: cobpkg.Version.parse(s).key())
        self.assertEqual(vs, ["0.9.9", "0.9.10", "1.0.0-rc.1", "1.0.0"])

    def test_bad_req(self):
        with self.assertRaises(cobpkg.CobpkgError):
            cobpkg.VersionReq("^one")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cobpkg-test-"))
        os.environ["COBPKG_HOME"] = str(self.tmp / "home")
        os.environ.update({k: v for k, v in GIT_ENV.items()})
        self.app = self.tmp / "app"
        code, _, err = run("new", str(self.app), "--name", "app", cwd=self.tmp)
        self.assertEqual(code, 0, err)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def deps(self, text):
        p = self.app / "cobpkg.toml"
        s = p.read_text()
        head = s.split("[dependencies]")[0]
        p.write_text(head + "[dependencies]\n" + text)

    def lock(self):
        return cobpkg.read_lock(self.app)

    def ok(self, *argv):
        code, out, err = run(*argv, cwd=self.app)
        self.assertEqual(code, 0, err)
        return out, err

    def fails(self, *argv):
        code, out, err = run(*argv, cwd=self.app)
        self.assertNotEqual(code, 0, f"expected failure\n{err}")
        return err


class ResolveTests(Fixture):
    def test_version_selects_newest_matching_tag(self):
        a = Repo(self.tmp, "liba")
        a.release("0.1.0")
        r011 = a.release("0.1.1")
        a.release("0.2.0")
        self.deps(f'liba = {{ git = "{a.url}", version = "^0.1" }}\n')
        self.ok("fetch")
        lk = self.lock()["liba"]
        self.assertEqual(str(lk.version), "0.1.1")
        self.assertEqual(lk.rev, r011)

    def test_lock_is_kept_until_update(self):
        a = Repo(self.tmp, "liba")
        a.release("1.0.0")
        self.deps(f'liba = {{ git = "{a.url}", version = "^1" }}\n')
        self.ok("fetch")
        a.release("1.1.0")
        self.ok("fetch")
        self.assertEqual(str(self.lock()["liba"].version), "1.0.0")
        self.ok("update", "liba")
        self.assertEqual(str(self.lock()["liba"].version), "1.1.0")

    def test_locked_flag(self):
        a = Repo(self.tmp, "liba")
        a.release("1.0.0")
        self.deps(f'liba = {{ git = "{a.url}", version = "^1" }}\n')
        err = self.fails("fetch", "--locked")
        self.assertIn("--locked", err)
        self.ok("fetch")
        self.ok("fetch", "--locked")

    def test_offline_uses_cache(self):
        a = Repo(self.tmp, "liba")
        a.release("1.0.0")
        self.deps(f'liba = {{ git = "{a.url}", version = "^1" }}\n')
        self.ok("fetch")
        shutil.rmtree(a.dir)
        self.ok("fetch", "--offline")

    def test_transitive_and_shared(self):
        a = Repo(self.tmp, "liba")
        a.release("0.1.0")
        a.release("0.1.4")
        a.release("0.2.0")
        b = Repo(self.tmp, "libb")
        b.release("1.0.0", deps=f'liba = {{ git = "{a.url}", version = "^0.1" }}\n')
        self.deps(f'libb = {{ git = "{b.url}", version = "1" }}\n')
        self.ok("fetch")
        lk = self.lock()
        self.assertEqual(str(lk["liba"].version), "0.1.4")
        self.assertEqual(lk["libb"].dependencies, ["liba"])
        self.assertEqual(sorted(lk["app"].dependencies), ["libb"])
        out, _ = self.ok("tree")
        self.assertIn("libb v1.0.0", out)
        self.assertIn("liba v0.1.4", out)

    def test_backtracks_to_satisfy_everyone(self):
        a = Repo(self.tmp, "liba")
        a.release("0.1.0")
        a.release("0.1.3")
        a.release("0.9.0")
        b = Repo(self.tmp, "libb")
        b.release("1.0.0", deps=f'liba = {{ git = "{a.url}", version = "^0.1" }}\n')
        # the root alone would take 0.9.0; libb needs 0.1.x
        self.deps(f'liba = {{ git = "{a.url}", version = ">=0.1" }}\n'
                  f'libb = {{ git = "{b.url}", version = "1" }}\n')
        self.ok("fetch")
        self.assertEqual(str(self.lock()["liba"].version), "0.1.3")

    def test_conflict_is_reported(self):
        a = Repo(self.tmp, "liba")
        a.release("0.1.0")
        a.release("1.0.0")
        b = Repo(self.tmp, "libb")
        b.release("1.0.0", deps=f'liba = {{ git = "{a.url}", version = "^0.1" }}\n')
        self.deps(f'liba = {{ git = "{a.url}", version = "^1" }}\n'
                  f'libb = {{ git = "{b.url}", version = "1" }}\n')
        err = self.fails("fetch")
        self.assertIn("liba", err)
        self.assertIn("^0.1", err)

    def test_tag_rev_branch_pins(self):
        a = Repo(self.tmp, "liba")
        r1 = a.release("0.1.0")
        a.release("0.2.0")
        self.deps(f'liba = {{ git = "{a.url}", tag = "v0.1.0" }}\n')
        self.ok("fetch")
        self.assertEqual(self.lock()["liba"].rev, r1)
        self.deps(f'liba = {{ git = "{a.url}", rev = "{r1[:10]}" }}\n')
        self.ok("fetch")
        self.assertEqual(self.lock()["liba"].rev, r1)
        r3 = a.release("0.3.0", tag=False)
        self.deps(f'liba = {{ git = "{a.url}", branch = "main" }}\n')
        self.ok("fetch")
        self.assertEqual(self.lock()["liba"].rev, r3)

    def test_sha256_repository(self):
        a = Repo(self.tmp, "liba", fmt="sha256")
        rev = a.release("2.0.0")
        self.assertEqual(len(rev), 64)
        self.deps(f'liba = {{ git = "{a.url}", version = "^2" }}\n')
        self.ok("fetch")
        self.assertEqual(self.lock()["liba"].rev, rev)
        self.assertTrue((self.app / ".cobpkg" / "include" / "liba" / "greeting.cpy").exists())

    def test_path_dependency(self):
        lib = self.tmp / "localib"
        code, _, err = run("new", str(lib), "--lib", "--name", "localib", cwd=self.tmp)
        self.assertEqual(code, 0, err)
        (lib / "copy" / "rec.cpy").write_text("       01 REC PIC X.\n")
        self.ok("add", "localib", "--path", "../localib")
        lk = self.lock()["localib"]
        self.assertEqual(lk.source, "path+../localib")
        meta = (self.app / ".cobpkg" / "metadata.json").read_text()
        self.assertIn('"REC"', meta)

    def test_name_mismatch(self):
        a = Repo(self.tmp, "liba")
        a.release("1.0.0")
        self.deps(f'other = {{ git = "{a.url}" }}\n')
        err = self.fails("fetch")
        self.assertIn("named `liba`", err)

    def test_no_matching_tag(self):
        a = Repo(self.tmp, "liba")
        a.release("1.0.0")
        self.deps(f'liba = {{ git = "{a.url}", version = "^3" }}\n')
        err = self.fails("fetch")
        self.assertIn("no tag", err)

    def test_add_picks_caret_of_newest_and_remove(self):
        a = Repo(self.tmp, "liba")
        a.release("0.4.2")
        self.ok("add", "liba", "--git", a.url)
        text = (self.app / "cobpkg.toml").read_text()
        self.assertIn('version = "^0.4"', text)
        self.assertIn("# cobstd", text)  # the template comment survives
        self.ok("remove", "liba")
        self.assertNotIn("liba", (self.app / "cobpkg.toml").read_text())
        self.assertNotIn("liba", self.lock())

    def test_include_tree_case_variants(self):
        a = Repo(self.tmp, "liba")
        a.release("1.0.0")
        self.deps(f'liba = {{ git = "{a.url}", version = "1" }}\n')
        self.ok("fetch")
        inc = self.app / ".cobpkg" / "include"
        for p in ("liba/greeting.cpy", "LIBA/GREETING.cpy", "LIBA/GREETING.CPY", "liba/GREETING.cpy"):
            self.assertTrue((inc / p).exists(), p)

    def test_manifest_errors(self):
        (self.app / "cobpkg.toml").write_text('[package]\nname = "1bad"\nversion = "1.0.0"\n')
        self.assertIn("package name", self.fails("fetch"))
        (self.app / "cobpkg.toml").write_text('[package]\nname = "ok"\nversion = "1"\n')
        self.assertIn("MAJOR.MINOR.PATCH", self.fails("fetch"))
        (self.app / "cobpkg.toml").write_text('[package]\nname = "ok"\nversion = "1.0.0"\n[dependencies]\nx = "1.0"\n')
        self.assertIn("no registry", self.fails("fetch"))


def have(*exes):
    return any(shutil.which(e) for e in exes)


@unittest.skipUnless(have("cobc"), "GnuCOBOL (cobc) not installed")
class BuildTests(Fixture):
    compiler = "gnucobol"

    def test_copy_of_package_and_call(self):
        a = Repo(self.tmp, "liba")
        a.release("1.0.0", greeting="hello from liba")
        self.deps(f'liba = {{ git = "{a.url}", version = "1" }}\n')
        (self.app / "bin" / "app.cbl").write_text(
            "       IDENTIFICATION DIVISION.\n"
            "       PROGRAM-ID. APP.\n"
            "       DATA DIVISION.\n"
            "       WORKING-STORAGE SECTION.\n"
            "       COPY greeting OF liba REPLACING ==GREETING== BY ==G==.\n"
            "       PROCEDURE DIVISION.\n"
            "           DISPLAY \"app sees: \" G\n"
            "           CALL \"LIBA-HELLO\"\n"
            "           STOP RUN.\n")
        self.ok("build", "-c", self.compiler)
        exe = self.app / "target" / self.compiler / "bin" / "app"
        out = subprocess.run([str(exe)], capture_output=True, text=True).stdout
        self.assertIn("app sees: hello from liba", out)
        self.assertIn("\nhello from liba", "\n" + out.splitlines()[1])

    def test_test_command_and_expected_output(self):
        (self.app / "tests" / "t1.cbl").write_text(
            "       IDENTIFICATION DIVISION.\n       PROGRAM-ID. T1.\n"
            "       PROCEDURE DIVISION.\n           DISPLAY \"ok 1\"\n           STOP RUN.\n")
        (self.app / "tests" / "t1.out").write_text("ok 1\n")
        (self.app / "tests" / "t2.cbl").write_text(
            "       IDENTIFICATION DIVISION.\n       PROGRAM-ID. T2.\n"
            "       PROCEDURE DIVISION.\n           DISPLAY \"FAIL thing\"\n           STOP RUN.\n")
        code, out, err = run("test", "-c", self.compiler, "--junit", "j.xml", cwd=self.app)
        self.assertNotEqual(code, 0)
        self.assertIn("PASS  t1", out)
        self.assertIn("FAIL  t2", out)
        self.assertIn('failures="1"', (self.app / "j.xml").read_text())

    def test_two_versions_two_projects(self):
        """Each project's COPY resolves to its own locked version."""
        a = Repo(self.tmp, "liba")
        a.release("1.0.0", greeting="one")
        a.release("2.0.0", greeting="two")
        for req, want in (("1", "one"), ("2", "two")):
            proj = self.tmp / f"p{req}"
            run("new", str(proj), "--name", f"p{req}", cwd=self.tmp)
            p = proj / "cobpkg.toml"
            p.write_text(p.read_text().split("[dependencies]")[0]
                         + f'[dependencies]\nliba = {{ git = "{a.url}", version = "{req}" }}\n')
            (proj / "bin" / f"p{req}.cbl").write_text(
                "       IDENTIFICATION DIVISION.\n       PROGRAM-ID. P.\n"
                "       DATA DIVISION.\n       WORKING-STORAGE SECTION.\n"
                "       COPY GREETING OF LIBA.\n       PROCEDURE DIVISION.\n"
                "           DISPLAY GREETING\n           STOP RUN.\n")
            code, _, err = run("build", "-c", self.compiler, cwd=proj)
            self.assertEqual(code, 0, err)
            out = subprocess.run([str(proj / "target" / self.compiler / "bin" / f"p{req}")],
                                 capture_output=True, text=True).stdout
            self.assertEqual(out.strip(), want)


class CutlassLookupTests(Fixture):
    def test_manifest_git_pin_is_fetched(self):
        tool = Repo(self.tmp, "cutlass")
        (tool.dir / "cutlass.py").write_text("print('fake cutlass')\n")
        sh("git", "add", "-A", cwd=tool.dir)
        sh("git", "commit", "-q", "-m", "tool", cwd=tool.dir)
        rev = sh("git", "rev-parse", "HEAD", cwd=tool.dir).strip()
        p = self.app / "cobpkg.toml"
        p.write_text(p.read_text() + f'\n[test]\ncutlass = {{ git = "{tool.url}", rev = "{rev}" }}\n')
        m = cobpkg.load_manifest(self.app)
        old = os.environ.pop("CUTLASS", None)
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                cmd = cobpkg.find_cutlass(m, type("A", (), {"cutlass": None, "offline": False})())
        finally:
            if old:
                os.environ["CUTLASS"] = old
        self.assertTrue(cmd[-1].endswith("cutlass.py"))
        self.assertIn(rev[:16], cmd[-1])

    def test_suite_program(self):
        t = self.app / "tests"
        (t / "a.cut").write_text('       TESTSUITE "x"\n       PROGRAM "../bin/app.cbl"\n')
        self.assertEqual(cobpkg.suite_program(t / "a.cut"), (self.app / "bin" / "app.cbl").resolve())
        (t / "b.cut").write_text('       TESTSUITE "y"\n')
        (t / "b.cbl").write_text("")
        self.assertEqual(cobpkg.suite_program(t / "b.cut"), (t / "b.cbl").resolve())


@unittest.skipUnless(have("cobc") and os.environ.get("CUTLASS"), "needs cobc and $CUTLASS (cutlass.py)")
class CutlassRunTests(Fixture):
    compiler = "gnucobol"

    def test_suite_links_dependencies_and_reports_failures(self):
        a = Repo(self.tmp, "liba")
        a.release("1.0.0", greeting="hi from liba")
        self.deps(f'liba = {{ git = "{a.url}", version = "1" }}\n')
        (self.app / "bin" / "app.cbl").write_text(
            "       IDENTIFICATION DIVISION.\n       PROGRAM-ID. APP.\n"
            "       DATA DIVISION.\n       WORKING-STORAGE SECTION.\n"
            "       01 TOTAL PIC 9(4) VALUE 0.\n"
            "       PROCEDURE DIVISION.\n"
            "       MAIN-PARA.\n           PERFORM ADD-TEN\n           STOP RUN.\n"
            "       ADD-TEN.\n           CALL \"LIBA-HELLO\"\n           ADD 10 TO TOTAL.\n")
        (self.app / "tests" / "app.cut").write_text(
            '       TESTSUITE "app"\n       PROGRAM "../bin/app.cbl"\n\n'
            '       TESTCASE "add ten calls the library"\n'
            "           MOVE 5 TO TOTAL\n           PERFORM ADD-TEN\n"
            "           EXPECT TOTAL TO BE 15\n\n"
            '       TESTCASE "a wrong expectation fails"\n'
            "           MOVE 0 TO TOTAL\n           PERFORM ADD-TEN\n"
            "           EXPECT TOTAL TO BE 11\n")
        code, out, err = run("test", "-c", self.compiler, "-v", "--junit", "j.xml", cwd=self.app)
        self.assertNotEqual(code, 0, out + err)
        junit = (self.app / "j.xml").read_text()
        self.assertIn('tests="2"', junit)
        self.assertIn('failures="1"', junit)
        self.assertIn("add ten calls the library", junit)


@unittest.skipUnless(have("gcobol", "gcobol-16", "gcobol-15"), "gcobol not installed")
class GcobolBuildTests(BuildTests):
    compiler = "gcobol"


@unittest.skipUnless(have("gcobol", "gcobol-16", "gcobol-15") and os.environ.get("CUTLASS"),
                     "needs gcobol and $CUTLASS")
class GcobolCutlassRunTests(CutlassRunTests):
    compiler = "gcobol"


if __name__ == "__main__":
    unittest.main()
