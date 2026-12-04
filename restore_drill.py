#!/usr/bin/env python3
"""Restore a PostgreSQL custom-format archive and verify it in disposable Docker."""
import argparse
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid


class DrillError(Exception):
    pass


SCALAR_TYPES = (str, int, float, bool, type(None))
IMAGE = re.compile(r"(?:docker\.io/library/)?postgres:[0-9]+(?:\.[0-9]+)?(?:-alpine(?:[0-9.]+)?|-bookworm|-trixie)?\Z")
DEMO_SQL = """
CREATE TABLE public.inventory(sku text PRIMARY KEY, quantity integer NOT NULL CHECK (quantity >= 0));
INSERT INTO public.inventory VALUES ('tea', 4), ('coffee', 8);
"""
DEMO_CHECKS = [
    {"name": "inventory schema", "sql": """SELECT string_agg(column_name || ':' || data_type || ':' || is_nullable, ',' ORDER BY ordinal_position) FROM information_schema.columns WHERE table_schema='public' AND table_name='inventory'""", "expected": "sku:text:NO,quantity:integer:NO"},
    {"name": "inventory count", "sql": "SELECT count(*) FROM public.inventory", "expected": 2},
    {"name": "critical lookup", "sql": "SELECT quantity FROM public.inventory WHERE sku='coffee'", "expected": 8},
]


def reject_constant(value):
    raise ValueError(f"Nonstandard JSON constant: {value}")


def valid_scalar(value):
    return type(value) in SCALAR_TYPES and (type(value) is not float or math.isfinite(value))


def read_checks(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"), parse_constant=reject_constant)
    except (OSError, ValueError) as exc:
        raise DrillError(f"Cannot read check manifest: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("checks"), list) or not data["checks"]:
        raise DrillError("Manifest must have a nonempty checks array.")
    seen = set()
    for item in data["checks"]:
        if not isinstance(item, dict) or set(item) != {"name", "sql", "expected"}:
            raise DrillError("Each check requires exactly name, sql and expected.")
        name, sql = item["name"], item["sql"]
        if not isinstance(name, str) or not name.strip() or name in seen:
            raise DrillError("Check names must be nonempty and unique.")
        if not isinstance(sql, str) or not re.match(r"\s*(select|with)\b", sql, re.I):
            raise DrillError(f"{name}: expected a SELECT or WITH query.")
        if not valid_scalar(item["expected"]):
            raise DrillError(f"{name}: expected must be a JSON scalar.")
        seen.add(name)
    return data["checks"]


class dict_pairs(list):
    """Distinguish decoded JSON objects from arrays without losing duplicate keys."""


class Docker:
    def __init__(self, image, timeout, socket):
        self.image = image
        self.endpoint = "unix://" + str(socket)
        self.env = os.environ.copy()
        for key in ("DOCKER_CONTEXT", "DOCKER_HOST", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "DOCKER_TLS"):
            self.env.pop(key, None)
        self.timeout = timeout
        self.name = "restore-drill-" + uuid.uuid4().hex

    def run(self, *args, data=None, source=None, timeout=None, check=True):
        options = {"input": data} if source is None else {"stdin": source}
        try:
            p = subprocess.run(["docker", "--host", self.endpoint, *args], capture_output=True,
                               env=self.env, timeout=timeout or self.timeout, **options)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DrillError(f"Docker {args[0]} could not complete: {exc}") from exc
        if check and p.returncode != 0:
            detail = p.stderr.decode("utf-8", "replace").strip()
            raise DrillError(f"Docker {args[0]} exited {p.returncode}: {detail[-3000:] or '(no stderr)'}")
        return p

    def execute(self, *args, data=None, source=None, timeout=None, check=True):
        return self.run("exec", "-i", self.name, *args, data=data, source=source, timeout=timeout, check=check)

    def start(self):
        self.run("run", "--detach", "--name", self.name, "--label", "restore-drill.disposable=true",
                 "--pull=never", "--network=none", "--memory=1g", "--pids-limit=256",
                 "--security-opt=no-new-privileges", "--env", "POSTGRES_HOST_AUTH_METHOD=trust", self.image)
        deadline = time.monotonic() + min(self.timeout, 45)
        while time.monotonic() < deadline:
            p = self.execute("pg_isready", "-h", "127.0.0.1", "-U", "postgres",
                             "-d", "postgres", "-t", "2", timeout=5, check=False)
            if p.returncode == 0:
                return
            time.sleep(0.5)
        logs = self.run("logs", "--tail", "15", self.name, check=False)
        raise DrillError("PostgreSQL did not become ready: " + logs.stderr.decode("utf-8", "replace")[-2500:])

    def cleanup(self):
        p = self.run("rm", "--force", "--volumes", self.name, timeout=15, check=False)
        if p.returncode != 0 and b"No such container" not in p.stderr:
            raise DrillError(f"Docker cleanup failed; remove {self.name} manually after checking its label.")

    def psql(self, database, sql):
        return self.execute("psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
                            "-h", "127.0.0.1", "-U", "postgres", "-d", database,
                            data=sql.encode("utf-8")).stdout

    def restore(self, archive):
        self.execute("createdb", "-h", "127.0.0.1", "-U", "postgres", "restored")
        options = ("pg_restore", "--exit-on-error", "--single-transaction", "--no-owner",
                   "--no-privileges", "-h", "127.0.0.1", "-U", "postgres", "-d", "restored")
        if archive is None:
            self.psql("postgres", DEMO_SQL)
            dump = self.execute("pg_dump", "-h", "127.0.0.1", "-U", "postgres", "-Fc", "postgres").stdout
            self.execute(*options, data=dump)
        else:
            with archive.open("rb") as source:
                if source.read(5) != b"PGDMP":
                    raise DrillError("Expected a PostgreSQL custom archive (pg_dump -Fc).")
                source.seek(0)
                self.execute(*options, source=source)

    def check(self, query):
        inner = query.strip().removesuffix(";")
        payload = self.psql("restored", "BEGIN READ ONLY;\n"
                            "SET LOCAL statement_timeout = '" + str(self.timeout * 1000) + "ms';\n"
                            "SELECT coalesce(json_agg(row_to_json(probe)), '[]'::json)::text\n"
                            f"FROM (SELECT * FROM (\n{inner}\n) AS source LIMIT 2) AS probe;\nROLLBACK;\n")
        try:
            # Preserve duplicate column aliases so SELECT 1 AS x, 2 AS x fails shape validation.
            rows = json.loads(payload, object_pairs_hook=lambda pairs: dict_pairs(pairs), parse_constant=reject_constant)
        except ValueError as exc:
            raise DrillError("Check did not return a JSON scalar row.") from exc
        if type(rows) is not list or len(rows) != 1 or not isinstance(rows[0], dict_pairs) or len(rows[0]) != 1:
            raise DrillError("Check must return exactly one row and one column.")
        value = rows[0][0][1]
        if not valid_scalar(value):
            raise DrillError("Check result was not a JSON scalar.")
        return value


def verify(backend, archive, checks):
    results = []
    error = cleanup_error = None
    try:
        backend.start()
        backend.restore(archive)
        for item in checks:
            result = {"name": item["name"]}
            try:
                actual, expected = backend.check(item["sql"]), item["expected"]
                matches = type(actual) is type(expected) and actual == expected
                result.update(passed=matches, actual=actual, expected=expected)
            except DrillError as exc:
                result.update(passed=False, error=str(exc))
            results.append(result)
    except (DrillError, OSError) as exc:
        error = str(exc)
    finally:
        try:
            backend.cleanup()
        except DrillError as exc:
            cleanup_error = str(exc)
    return {"passed": not (error or cleanup_error) and bool(results) and all(r["passed"] for r in results),
            "checks": results, "error": error, "cleanup_error": cleanup_error}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    run = parser.add_mutually_exclusive_group(required=True)
    run.add_argument("--demo", action="store_true", help="exercise pg_dump and pg_restore with invented stock records")
    run.add_argument("--archive", type=Path, help="approved pg_dump -Fc archive")
    parser.add_argument("--checks", type=Path, help="JSON check manifest; required with --archive")
    parser.add_argument("--image", default="postgres:17", help="preloaded official PostgreSQL image tag")
    parser.add_argument("--timeout", type=int, default=120, help="maximum seconds per Docker command")
    parser.add_argument("--socket", type=Path, default=Path("/var/run/docker.sock"),
                        help="local Docker Unix socket (remote contexts are ignored)")
    args = parser.parse_args(argv)
    if not args.socket.is_absolute():
        parser.error("--socket must be an absolute local path")
    if bool(args.archive) != bool(args.checks):
        parser.error("--archive and --checks must be used together")
    if not 1 <= args.timeout <= 3600:
        parser.error("--timeout must be between 1 and 3600 seconds")
    if not IMAGE.fullmatch(args.image):
        parser.error("--image must be a version-tagged official postgres image")
    try:
        checks = read_checks(args.checks) if args.archive else DEMO_CHECKS
        if args.archive:
            with args.archive.open("rb") as archive:
                if archive.read(5) != b"PGDMP":
                    raise DrillError("Expected a PostgreSQL custom archive (pg_dump -Fc).")
        if not shutil.which("docker"):
            raise DrillError("Docker CLI not found; install Docker with a local engine and preload the PostgreSQL image.")
        report = verify(Docker(args.image, args.timeout, args.socket), args.archive, checks)
    except (DrillError, OSError) as exc:
        report = {"passed": False, "checks": [], "error": str(exc), "cleanup_error": None}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if report["error"] or report["cleanup_error"]:
        return 2
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
