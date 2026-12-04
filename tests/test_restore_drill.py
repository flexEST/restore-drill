import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import restore_drill as rd


class ManifestTests(unittest.TestCase):
    def test_documented_manifest_matches_demo(self):
        path = Path(__file__).resolve().parents[1] / "examples/inventory-checks.json"
        self.assertEqual(rd.read_checks(path), rd.DEMO_CHECKS)

    def test_bad_manifests_fail(self):
        first = {"name": "rows", "sql": "SELECT 1", "expected": 1}
        invalid = [{}, {"checks": []}, {"checks": [first, first]},
                   {"checks": [dict(first, sql="DROP TABLE x")]},
                   {"checks": [dict(first, expected={"nested": True})]},
                   {"checks": [dict(first, expected=float("inf"))]}]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "checks.json"
            for obj in invalid:
                with self.subTest(obj=obj):
                    path.write_text(json.dumps(obj))
                    with self.assertRaises(rd.DrillError):
                        rd.read_checks(path)


class DockerTests(unittest.TestCase):
    def setUp(self):
        self.d = rd.Docker("postgres:17", 30, Path("/var/run/docker.sock"))

    def test_container_has_no_network_mounts_or_ports(self):
        with patch.object(self.d, "run"), patch.object(self.d, "execute") as execute:
            execute.return_value.returncode = 0
            self.d.start()
            args = self.d.run.call_args.args
            self.assertIn("--network=none", args)
            self.assertIn("--pull=never", args)
            self.assertTrue(set(args).isdisjoint({"-p", "-v", "--publish", "--mount", "--privileged"}))

    def test_docker_ignores_remote_context(self):
        with patch.dict(rd.os.environ, {"DOCKER_HOST": "tcp://ex.invalid:123", "DOCKER_CONTEXT": "remote"}):
            d = rd.Docker("postgres:17", 5, Path("/tmp/local.sock"))
        with patch.object(rd.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            d.run("ps")
        self.assertEqual(run.call_args.args[0], ["docker", "--host", "unix:///tmp/local.sock", "ps"])
        self.assertNotIn("DOCKER_CONTEXT", run.call_args.kwargs["env"])
        self.assertNotIn("DOCKER_HOST", run.call_args.kwargs["env"])

    def test_archive_streams_and_restore_is_atomic(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db.dump"
            path.write_bytes(b"PGDMP123456")
            calls = []
            def execute(*args, source=None):
                calls.append((args, source.read() if source else None))
            with patch.object(self.d, "execute", side_effect=execute):
                self.d.restore(path)
            self.assertEqual(calls[0][0][0], "createdb")
            self.assertEqual(calls[1][0][0], "pg_restore")
            self.assertIn("--single-transaction", calls[1][0])
            self.assertEqual(calls[1][1], b"PGDMP123456")

    def test_check_accepts_single_scalar_and_explicit_limit(self):
        with patch.object(self.d, "psql", return_value=b'[{"x": 2}]\n') as psql:
            self.assertEqual(self.d.check("SELECT 2 AS x LIMIT 1;"), 2)
            self.assertIn("BEGIN READ ONLY", psql.call_args.args[1])
            self.assertIn("LIMIT 1\n) AS source LIMIT 2", psql.call_args.args[1])

    def test_check_rejects_invalid_shape_and_values(self):
        for result in (b"[]", b'[{"v": 1},{"v": 2}]', b'[{"x": 1,"x": 2}]',
                       b'[{"v": []}]', b'[{"v": {}}]', b'[[["v", 0]]]', b'[{"v":1e999}]', b'bad'):
            with self.subTest(result=result), patch.object(self.d, "psql", return_value=result):
                with self.assertRaises(rd.DrillError):
                    self.d.check("SELECT 1")

    def test_cleanup_runs_even_on_start_failure(self):
        with patch.object(self.d, "start", side_effect=rd.DrillError("startup")), \
             patch.object(self.d, "cleanup") as cleanup:
            report = rd.verify(self.d, None, rd.DEMO_CHECKS)
        self.assertEqual(report["error"], "startup")
        self.assertFalse(report["passed"])
        cleanup.assert_called_once()

    def test_cleanup_failure_marks_report_failed(self):
        with patch.object(self.d, "start"), patch.object(self.d, "restore"), \
             patch.object(self.d, "check", side_effect=["sku:text:NO,quantity:integer:NO", 2, 8]), \
             patch.object(self.d, "cleanup", side_effect=rd.DrillError("cleanup")):
            report = rd.verify(self.d, None, rd.DEMO_CHECKS)
        self.assertFalse(report["passed"])
        self.assertEqual(report["cleanup_error"], "cleanup")


class CliTests(unittest.TestCase):
    def test_cli_demo_exit_matches_verification(self):
        for values, expected_return in [
            (["sku:text:NO,quantity:integer:NO", 2, 8], 0),
            (["sku:text:NO,quantity:integer:NO", True, 8], 1),
        ]:
            with self.subTest(values=values), patch.object(rd.shutil, "which", return_value="/bin/docker"), \
                 patch.object(rd.Docker, "start"), patch.object(rd.Docker, "restore"), \
                 patch.object(rd.Docker, "cleanup"), patch.object(rd.Docker, "check", side_effect=values), \
                 patch("sys.stdout", new_callable=io.StringIO) as stdout:
                self.assertEqual(rd.main(["--demo"]), expected_return)
                self.assertEqual(json.loads(stdout.getvalue())["passed"], expected_return == 0)

    def test_cli_bad_archive_fails_before_docker(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "invalid.dump"
            path.write_bytes(b"not a backup")
            checks = Path(__file__).resolve().parents[1] / "examples/inventory-checks.json"
            with patch.object(rd.shutil, "which") as which, patch("sys.stdout", new_callable=io.StringIO) as stdout:
                self.assertEqual(rd.main(["--archive", str(path), "--checks", str(checks)]), 2)
                self.assertIn("pg_dump -Fc", json.loads(stdout.getvalue())["error"])
            which.assert_not_called()

    def test_cli_real_demo_when_requested(self):
        if rd.os.environ.get("RESTORE_DRILL_INTEGRATION") != "1":
            self.skipTest("set RESTORE_DRILL_INTEGRATION=1 after docker pull postgres:17")
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run([rd.sys.executable, root / "restore_drill.py", "--demo"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual([x["actual"] for x in report["checks"]], ["sku:text:NO,quantity:integer:NO", 2, 8])


if __name__ == "__main__":
    unittest.main()
