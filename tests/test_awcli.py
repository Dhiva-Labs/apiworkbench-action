import hashlib
import http.server
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import awcli  # noqa: E402

REPORT = {
    "version": "1.6.0",
    "collection": {"name": "Shop | API"},
    "environment": "staging",
    "durationMs": 120,
    "passed": False,
    "stoppedEarly": False,
    "summary": {
        "iterations": {"executed": 1, "failed": 0},
        "requests": {"executed": 2, "failed": 1},
        "tests": {"executed": 0, "failed": 0},
        "assertions": {"executed": 2, "failed": 1},
        "responseTimeMs": {"average": 7, "min": 5, "max": 9},
    },
    "executions": [
        {"iteration": 1, "name": "Health", "passed": True, "request": {"method": "GET"},
         "response": {"code": 200, "responseTimeMs": 9}, "assertions": [{"name": "Status equals 200", "passed": True}]},
        {"iteration": 1, "name": "Get `user`", "passed": False, "request": {"method": "GET"},
         "response": {"code": 404, "responseTimeMs": 5},
         "assertions": [{"name": "Status equals 200", "passed": False, "message": "expected 200, got 404 | oops"}]},
    ],
}


class Platform(unittest.TestCase):
    def test_supported(self):
        self.assertEqual(awcli.detect_platform("Linux", "X64"), ("linux", "x64"))
        self.assertEqual(awcli.detect_platform("Linux", "ARM64"), ("linux", "arm64"))
        self.assertEqual(awcli.detect_platform("Windows", "X64"), ("windows", "x64"))
        self.assertEqual(awcli.detect_platform("Windows", "ARM64"), ("windows", "arm64"))

    def test_macos_has_a_clear_error(self):
        with self.assertRaises(awcli.ActionError) as c:
            awcli.detect_platform("macOS", "ARM64")
        self.assertIn("no macOS build", str(c.exception))
        self.assertIn("ghcr.io/dhiva-labs/apiworkbench-cli", str(c.exception))

    def test_unknown_arch(self):
        with self.assertRaises(awcli.ActionError):
            awcli.detect_platform("Linux", "X86")

    def test_archive_names(self):
        self.assertEqual(awcli.archive_name("1.6.0", "linux", "x64"), "apiworkbench-cli-1.6.0-linux-x64.tar.gz")
        self.assertEqual(awcli.archive_name("1.6.0", "windows", "arm64"), "apiworkbench-cli-1.6.0-windows-arm64.zip")

    def test_version_input(self):
        self.assertEqual(awcli.resolve_version("v1.6.0", None), "1.6.0")
        self.assertEqual(awcli.resolve_version("1.6.1-rc1", None), "1.6.1-rc1")
        for bad in ("1.6", "1.6.0; rm -rf /", "../x", "1.6.0/../../x"):
            with self.assertRaises(awcli.ActionError, msg=bad):
                awcli.resolve_version(bad, None)


class Command(unittest.TestCase):
    def build(self, **inputs):
        env = {f"INPUT_{k.upper()}": v for k, v in inputs.items()}
        return awcli.build_command("aw", env, Path("/r"))

    def test_defaults(self):
        cmd, reports = self.build(collection="c.json")
        self.assertEqual(cmd[:3], ["aw", "run", "c.json"])
        self.assertEqual(cmd[cmd.index("-r") + 1], "cli,junit,json")
        self.assertEqual(set(reports), {"junit", "json"})
        self.assertIn("/r/report.xml", cmd[cmd.index("--reporter-junit-export") + 1].replace("\\", "/"))
        self.assertIn("--no-color", cmd)

    def test_options(self):
        cmd, _ = self.build(collection="c.json", environment="e.json", globals="g.json", data="d.csv", iterations="3",
                            reporters="cli,html,json", args='--bail --env-var "token=a b"')
        for flag, value in (("-e", "e.json"), ("-g", "g.json"), ("-d", "d.csv"), ("-n", "3")):
            self.assertEqual(cmd[cmd.index(flag) + 1], value)
        self.assertIn("--bail", cmd)
        self.assertEqual(cmd[cmd.index("--env-var") + 1], "token=a b")
        self.assertEqual(cmd[cmd.index("-r") + 1], "cli,html,json")

    def test_injection_stays_one_argument(self):
        cmd, _ = self.build(collection="c.json; echo pwned", environment="$(id)")
        self.assertEqual(cmd[2], "c.json; echo pwned")
        self.assertEqual(cmd[cmd.index("-e") + 1], "$(id)")

    def test_user_export_wins(self):
        cmd, reports = self.build(collection="c.json", args="--reporter-junit-export out/mine.xml")
        self.assertEqual(cmd.count("--reporter-junit-export"), 1)
        self.assertEqual(reports["junit"], Path("out/mine.xml"))

    def test_collection_is_required(self):
        with self.assertRaises(awcli.ActionError):
            self.build(collection=" ")


class Summary(unittest.TestCase):
    def test_failed_run(self):
        md = awcli.render_summary(REPORT, 1, "1.6.0")
        self.assertIn(":x: Failed with environment `staging`", md)
        self.assertIn("| requests | 2 | 1 |", md)
        self.assertIn("### Failures (1)", md)
        self.assertIn("Shop \\| API", md)
        self.assertIn("expected 200, got 404 \\| oops", md)
        self.assertNotIn("`user`", md)

    def test_passed_run(self):
        ok = dict(REPORT, passed=True)
        self.assertIn(":white_check_mark: Passed", awcli.render_summary(ok, 0))

    def test_no_report(self):
        md = awcli.render_summary(None, 2)
        self.assertIn("exited with code 2", md)

    def test_row_limit(self):
        many = dict(REPORT, executions=REPORT["executions"][:1] * 250)
        md = awcli.render_summary(many, 0)
        self.assertIn("150 more requests", md)


class Install(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        name = "apiworkbench-cli-9.9.9-linux-x64"
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            data = b"#!/bin/sh\necho 9.9.9\n"
            info = tarfile.TarInfo(f"{name}/bin/apiworkbench-cli")
            info.size, info.mode = len(data), 0o755
            t.addfile(info, io.BytesIO(data))
        self.archive = buf.getvalue()
        self.name = f"{name}.tar.gz"
        site = self.tmp / "site" / "v9.9.9"
        site.mkdir(parents=True)
        (site / self.name).write_bytes(self.archive)
        self.sha = hashlib.sha256(self.archive).hexdigest()
        (site / f"{self.name}.sha256").write_text(f"{self.sha}  {self.name}\n")
        handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=str(self.tmp / "site"), **k)  # noqa: E731
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.old = awcli.DOWNLOAD
        awcli.DOWNLOAD = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.env = {
            "AW_VERSION": "9.9.9", "AW_ARCHIVE": self.name, "AW_OS": "linux",
            "AW_CACHE_DIR": str(self.tmp / "cache"), "AW_INSTALL_DIR": str(self.tmp / "install"),
            "GITHUB_PATH": str(self.tmp / "path"), "GITHUB_OUTPUT": str(self.tmp / "out"),
        }
        self.saved = {k: os.environ.get(k) for k in ("GITHUB_PATH", "GITHUB_OUTPUT")}
        os.environ.update({k: self.env[k] for k in self.saved})

    def tearDown(self):
        self.server.shutdown()
        awcli.DOWNLOAD = self.old
        for k, v in self.saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    @unittest.skipIf(sys.platform == "win32", "the fake binary is a shell script")
    def test_download_verify_and_cache(self):
        awcli.cmd_install(self.env)
        self.assertTrue((self.tmp / "cache" / self.name).is_file())
        self.assertIn("bin", (self.tmp / "path").read_text())
        # The second run reuses the cached archive: take the server's copy away.
        (self.tmp / "site" / "v9.9.9" / self.name).unlink()
        awcli.cmd_install(self.env)

    def test_bad_checksum_is_refused(self):
        (self.tmp / "site" / "v9.9.9" / f"{self.name}.sha256").write_text(f"{'0' * 64}  {self.name}\n")
        with self.assertRaises(awcli.ActionError) as c:
            awcli.cmd_install(self.env)
        self.assertIn("refusing", str(c.exception))
        self.assertFalse((self.tmp / "cache" / self.name).exists())

    def test_tampered_cache_is_replaced(self):
        (self.tmp / "cache").mkdir()
        (self.tmp / "cache" / self.name).write_bytes(b"not the archive")
        if sys.platform != "win32":
            awcli.cmd_install(self.env)
            self.assertEqual(hashlib.sha256((self.tmp / "cache" / self.name).read_bytes()).hexdigest(), self.sha)

    def test_old_release_without_archives(self):
        self.env["AW_VERSION"] = "1.0.0"
        with self.assertRaises(awcli.ActionError) as c:
            awcli.cmd_install(self.env)
        self.assertIn("release v1.0.0", str(c.exception))
        self.assertIn("1.6.0", str(c.exception))

    def test_traversal_member_is_refused(self):
        evil = self.tmp / "evil.tar.gz"
        with tarfile.open(evil, "w:gz") as t:
            info = tarfile.TarInfo("../escape")
            info.size = 1
            t.addfile(info, io.BytesIO(b"x"))
        with self.assertRaises(awcli.ActionError):
            awcli.safe_extract(evil, self.tmp / "dest")

    def test_sha_file_formats(self):
        self.assertEqual(awcli.parse_sha256_file("ABC  a.zip\n", "a.zip"), "abc")
        self.assertEqual(awcli.parse_sha256_file("abc *a.zip\n", "a.zip"), "abc")
        self.assertEqual(awcli.parse_sha256_file("abc\n", "a.zip"), "abc")
        with self.assertRaises(awcli.ActionError):
            awcli.parse_sha256_file("abc  other.zip\nabd  more.zip\n", "a.zip")


@unittest.skipIf(sys.platform == "win32", "the fake CLI is a script with a shebang")
class Run(unittest.TestCase):
    def test_outputs_and_summary(self):
        tmp = Path(tempfile.mkdtemp())
        script = tmp / "fake-cli"
        report_json = json.dumps(REPORT)
        script.write_text(
            "#!/usr/bin/env python3\nimport sys\n"
            "a = sys.argv\n"
            f"open(a[a.index('--reporter-json-export') + 1], 'w').write({report_json!r})\n"
            "open(a[a.index('--reporter-junit-export') + 1], 'w').write('<testsuites/>')\n"
            "sys.exit(1)\n"
        )
        script.chmod(0o755)
        env = {
            "AW_EXE": str(script), "INPUT_COLLECTION": "c.json", "GITHUB_WORKSPACE": str(tmp),
            "GITHUB_OUTPUT": str(tmp / "out"), "GITHUB_STEP_SUMMARY": str(tmp / "sum"),
        }
        saved = {k: os.environ.get(k) for k in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY")}
        os.environ.update({k: env[k] for k in saved})
        try:
            code = awcli.cmd_run(env)
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.assertEqual(code, 1)
        out = (tmp / "out").read_text()
        self.assertIn("exit-code=1", out)
        self.assertIn("junit-report=", out)
        self.assertIn("json-report=", out)
        self.assertIn("### Failures (1)", (tmp / "sum").read_text())


if __name__ == "__main__":
    unittest.main()
