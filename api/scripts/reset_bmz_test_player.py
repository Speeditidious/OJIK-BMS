"""Reset the designated Redball BMZ data in the isolated Phase 2 Compose clone."""

import argparse
import hashlib
import json
import sqlite3
import subprocess
from pathlib import Path
from uuid import UUID

PLAYER = "0a5cc981-0cba-4fb4-8990-8f7f6ab36296"
ALLOWLIST = {
    "player": PLAYER, "project": "bmzsnap-test", "database": "bmzsnap_test",
    "database_host": "127.0.0.1", "database_port": 4177, "redis_port": 4178,
    "api_port": 4180, "queue": "celery",
}
PROJECT = ALLOWLIST["project"]
POSTGRES = f"{PROJECT}-postgres-1"
WORKTREE = Path(__file__).resolve().parents[2]
STACK = WORKTREE / ".superpowers" / PROJECT
IDENTITY = f"user_id = '{PLAYER}'"
RULES = "('bmz_beatoraja','bmz_lr2oraja','bmz_lr2oraja_dx')"
SCORES = f"{IDENTITY} AND client_type IN {RULES}"
STATS = f"{IDENTITY} AND client_type = 'bmz'"
LOCK = int.from_bytes(hashlib.sha256(b"ojik-ranking:" + UUID(PLAYER).bytes).digest()[:8], "big", signed=True)

SNAPSHOT = f"""
SELECT json_build_object(
    'username', (SELECT username FROM users WHERE id = '{PLAYER}'),
    'scores', (SELECT coalesce(jsonb_agg(to_jsonb(s) ORDER BY id), '[]') FROM user_scores s WHERE {SCORES}),
    'stats', (SELECT coalesce(jsonb_agg(to_jsonb(s) ORDER BY id), '[]') FROM user_player_stats s WHERE {STATS}),
    'protected_scores', (SELECT encode(sha256(convert_to(
        coalesce(jsonb_agg(to_jsonb(s) ORDER BY id)::text, ''), 'UTF8')), 'hex')
        FROM user_scores s WHERE {IDENTITY} AND client_type IN ('lr2','beatoraja')),
    'protected_stats', (SELECT encode(sha256(convert_to(
        coalesce(jsonb_agg(to_jsonb(s) ORDER BY id)::text, ''), 'UTF8')), 'hex')
        FROM user_player_stats s WHERE {IDENTITY} AND client_type IN ('lr2','beatoraja')),
    'first_sync', (SELECT first_synced_at FROM users WHERE id = '{PLAYER}'),
    'pending_goals', (SELECT count(*) FROM user_goals WHERE {SCORES} AND status = 'achieved' AND deleted_at IS NULL)
);
"""

RESET = f"""
BEGIN ISOLATION LEVEL SERIALIZABLE;
DO $guard$ BEGIN
    IF current_database() <> '{ALLOWLIST["database"]}' OR current_user <> 'bmzsnap'
        OR NOT EXISTS (SELECT 1 FROM users WHERE id = '{PLAYER}' AND username = '레드볼')
        OR NOT pg_try_advisory_xact_lock({LOCK}) THEN
        RAISE EXCEPTION 'Redball reset identity or publication lock verification failed';
    END IF;
END $guard$;

INSERT INTO fumen_popularity_dirty (fumen_id)
SELECT DISTINCT f.fumen_id FROM user_scores s
JOIN fumens f ON f.fumen_id = s.fumen_id OR f.sha256 = s.fumen_sha256 OR f.md5 = s.fumen_md5
WHERE s.{SCORES} ON CONFLICT DO NOTHING;

DELETE FROM user_scores WHERE {SCORES};
DELETE FROM user_player_stats WHERE {STATS};
UPDATE users SET first_synced_at = first_synced_at - ARRAY['bmz','bmz_beatoraja','bmz_lr2oraja','bmz_lr2oraja_dx']
WHERE id = '{PLAYER}';

UPDATE user_goals SET status = 'active', achieved_at = NULL, achieved_recorded_at = NULL
WHERE {SCORES} AND status = 'achieved' AND deleted_at IS NULL;

DELETE FROM user_activity_ranking WHERE {IDENTITY};
INSERT INTO user_ranking_recalc_state
    (user_id, requested_version, completed_version, applied_version, force_full, legacy, next_retry_at)
VALUES ('{PLAYER}', 1, 1, 0, true, false, now())
ON CONFLICT (user_id) DO UPDATE SET
    requested_version = user_ranking_recalc_state.requested_version + 1,
    completed_version = user_ranking_recalc_state.requested_version + 1,
    force_full = true, legacy = false, dirty_from = NULL,
    affected_table_ids = '[]', last_change_at = now(), next_retry_at = now();

COMMIT;
"""


def arguments(argv=None):
    """Parse identity checks and default to dry-run."""
    parser = argparse.ArgumentParser(description=__doc__)
    for key, expected in ALLOWLIST.items():
        parser.add_argument("--" + key.replace("_", "-"), default=expected, type=type(expected))
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    for key, expected in ALLOWLIST.items():
        if getattr(args, key) != expected:
            parser.error(f"{key} is outside the isolated test allowlist")
    return args


def docker(*args, input=None):
    """Run a Docker operation without printing its environment or credentials."""
    return subprocess.run(["docker", *args], input=input, text=True,
                          capture_output=True, check=True).stdout


def verify_stack():
    """Verify container ownership, addresses, mounts and drained writers."""
    config = json.loads(docker(
        "compose", "--env-file", "/dev/null", "-f", str(STACK / "compose.yaml"),
        "config", "--no-env-resolution", "--format", "json",
    ))
    if config.get("name") != PROJECT or set(config["services"]) != {
        "postgres", "redis", "api", "celery", "celery-beat",
    }:
        raise SystemExit("Unexpected Compose project or services")
    api_ports = config["services"]["api"].get("ports", [])
    if len(api_ports) != 1 or any(
        str(api_ports[0].get(key)) != value
        for key, value in {"host_ip": "127.0.0.1", "published": "4180", "target": "8000"}.items()
    ):
        raise SystemExit("The configured test API is outside the allowlist")
    for service, port, internal_port, volume in (
        ("postgres", 4177, 5432, "pg"), ("redis", 4178, 6379, "redis"),
    ):
        name = f"{PROJECT}-{service}-1"
        template = '{{json .Config.Labels}}\n{{json .NetworkSettings.Ports}}\n{{json .Mounts}}\n{{json .NetworkSettings.Networks}}'
        labels, ports, mounts, networks = map(json.loads, docker("inspect", "--format", template, name).splitlines())
        if (labels.get("com.docker.compose.project") != PROJECT
                or labels.get("com.docker.compose.service") != service
                or ports.get(f"{internal_port}/tcp") != [{"HostIp": "127.0.0.1", "HostPort": str(port)}]
                or set(networks) != {f"{PROJECT}_default"}
                or [mount.get("Name") for mount in mounts] != [f"{PROJECT}_{volume}"]):
            raise SystemExit(f"Unexpected {service} identity, network, port or volume")
    running = set(docker("ps", "--filter", f"label=com.docker.compose.project={PROJECT}",
                         "--format", "{{.Names}}").splitlines())
    if running != {POSTGRES, f"{PROJECT}-redis-1"}:
        raise SystemExit("Drain and stop API, Celery worker, and beat before resetting")
    if docker("exec", f"{PROJECT}-redis-1", "redis-cli", "LLEN", ALLOWLIST["queue"]).strip() != "0":
        raise SystemExit("Drain the isolated Celery queue before resetting")


def psql(sql):
    """Send fixed SQL to the verified test container over its Unix socket."""
    return docker("exec", "-i", POSTGRES, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
                  "-U", "bmzsnap", "-d", ALLOWLIST["database"], input=sql)


def evidence_file(path, value):
    """Write private JSON evidence without replacing an existing record."""
    import os

    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())


def public_snapshot(snapshot):
    """Report counts and digests while keeping personal score rows in the backup."""
    return {**{key: value for key, value in snapshot.items() if key not in ("scores", "stats")},
            "scores": len(snapshot["scores"]), "stats": len(snapshot["stats"])}


def clear_test_approvals():
    """Clear only the verified test fixture scope in the dedicated cache."""
    cache = STACK / "redball-config" / "sync_fingerprints.sqlite"
    if not cache.exists():
        return 0
    fixture = STACK / "fixture" / "score.db"
    with sqlite3.connect(f"{fixture.as_uri()}?mode=ro", uri=True) as db:
        profile = db.execute("SELECT player_uuid FROM player_info WHERE id = 1").fetchone()[0]
    source_path = str(WORKTREE / "client/src-tauri/../../.superpowers/bmzsnap-test/fixture/score.db")
    identity = hashlib.sha256()
    for part in (f'http://127.0.0.1:{ALLOWLIST["api_port"]}', PLAYER, "bmz", source_path, profile):
        value = part.encode()
        identity.update(len(value).to_bytes(8, "big"))
        identity.update(value)
    with sqlite3.connect(f"{cache.as_uri()}?mode=rw", uri=True) as db:
        return db.execute(
            "DELETE FROM sent_items WHERE scope_id IN (SELECT scope_id FROM scopes "
            "WHERE scope_key = ? AND kind = 'bmz' AND account_key = ?)",
            (identity.hexdigest(), PLAYER),
        ).rowcount


def main(argv=None):
    """Run the allowlisted dry-run or reset and record its recovery evidence."""
    args = arguments(argv)
    verify_stack()
    before = json.loads(psql("BEGIN READ ONLY;" + SNAPSHOT + "COMMIT;"))
    if before["username"] != "레드볼":
        raise SystemExit("The approved UUID does not resolve to Redball")
    args.evidence.mkdir(parents=True, exist_ok=True)
    result = {"allowlist": ALLOWLIST, "before": public_snapshot(before), "applied": args.apply}
    if args.apply:
        evidence_file(args.evidence / "redball-bmz-private-backup.json", before)
        verify_stack()
        psql(RESET)
        result["local_approvals_removed"] = clear_test_approvals()
        after = json.loads(psql("BEGIN READ ONLY;" + SNAPSHOT + "COMMIT;"))
        result["after"] = public_snapshot(after)
        for key in ("protected_scores", "protected_stats"):
            if before[key] != after[key]:
                raise SystemExit(f"Protected digest changed: {key}")
        if after["scores"] or after["stats"] or any(
            key.startswith("bmz") for key in (after["first_sync"] or {})
        ):
            raise SystemExit("BMZ source rows or first-sync keys remain")
    evidence_file(args.evidence / ("reset-applied.json" if args.apply else "reset-dry-run.json"), result)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
