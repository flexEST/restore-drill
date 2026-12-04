# Restore Drill

**Prove that your PostgreSQL backup restores before you need it.** Restore Drill starts a disposable PostgreSQL container, loads a custom-format backup, and runs your read-only checks for schema, row counts, and business-critical lookups. It writes a JSON report, returns a useful exit code for CI, and removes the container and its anonymous volumes.

## Try it

Requires Python 3.10+ and a local Linux/Docker Desktop engine reachable through a Unix socket. No Python packages required. Preload the official image, then use synthetic stock records to exercise dump, restore, and validation:

```sh
docker pull postgres:17
python3 restore_drill.py --demo
```

The demo expects three successful checks: the shape of the inventory table, two rows, and eight units of coffee. Each entry contains the check name, expected value, actual value, and pass/fail result.

## Verify your own backup

1. Get a trusted custom-format dump from your normal backup process (`pg_dump -Fc`). Keep it out of source control.
2. Adapt [the example check manifest](examples/inventory-checks.json). Each `sql` must be a SELECT or WITH query returning exactly one row with one scalar column. Expected values are typed JSON scalars. For schema checks, query `information_schema`; for row counts and critical business checks, write an explicit expectation from a known-good source.
3. Run the drill against a preloaded PostgreSQL image compatible with the archive and source schema:

```sh
python3 restore_drill.py --archive ./backup.dump --checks ./my-checks.json --image postgres:17
```

The default socket is `/var/run/docker.sock`; pass `--socket /absolute/local/path.sock` for a rootless engine or a Docker Desktop socket in a different location. The tool ignores remote Docker context configuration. Use a real local socket, not one forwarding to another host.

Exit codes: **0** all checks passed, **1** at least one verification check failed, **2** invalid input or infrastructure, restore, or cleanup error. Report fields `error` and `cleanup_error` distinguish operational failures from check results.

## Isolation and limits

- Uses a separate, randomly named PostgreSQL container and database; no host bind mounts, network, mapped ports, or live database connection. The image is never pulled by the tool. The throwaway container uses trust authentication over its own internal loopback only.
- **Use trusted dumps and check manifests only.** PostgreSQL restores execute SQL, and the manifest is developer-supplied SQL. Container containment is not a defense against malicious inputs. Reports include query results and database error messages; keep them private if they contain sensitive data.
- This is a drill, not a backup tool. It checks that the archive loads and that your assertions hold. It skips source ownership and grants, and does not verify cluster globals, PITR, deployment topology, or application connectivity. Extension-dependent archives need those extensions in the target image; this v1 accepts official PostgreSQL image tags only.
- Each container is limited to 1 GiB memory and 256 processes. Default per-command timeout is 120 seconds; adjust `--timeout` for larger archives. A hard kill of the tool can prevent cleanup; inspect containers with `docker ps -a --filter label=restore-drill.disposable=true` and remove only the abandoned container with `docker rm -fv <container-name>`.

## Test

```sh
python3 -m unittest discover -s tests -v
RESTORE_DRILL_INTEGRATION=1 python3 -m unittest discover -s tests -v
```

The first command checks manifest validation, Docker argument construction, restore streaming, cleanup, and report behavior without Docker. The second also runs an actual `pg_dump`/ `pg_restore` through the CLI and needs the preloaded image.
