"""tests/ops/test_backup_scripts.py: backup script guards, run against fake pg_dump / pg_restore / aws."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None or shutil.which("sha256sum") is None,
                                reason="needs bash and sha256sum")

PASSWORD = "Sup3rS3cretDbPassw0rd"
URL = f"postgresql://forge:{PASSWORD}@postgres.railway.internal:5432/forge_obs"


def make_shims(tmp: Path) -> Path:
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    shims = {
        "pg_dump": '#!/usr/bin/env bash\nfor a in "$@"; do case "$a" in --file=*) f="${a#--file=}";; esac; done\n'
                   'head -c "${FAKE_DUMP_BYTES:-5000}" /dev/zero > "$f"\n',
        "pg_restore": '#!/usr/bin/env bash\n[[ "${FAKE_RESTORE_FAIL:-0}" == "1" ]] && exit 1\nexit 0\n',
        "aws": '#!/usr/bin/env bash\necho "$@" >> "$FAKE_LOG"\n',
        "psql": '#!/usr/bin/env bash\necho "psql $*" >> "$FAKE_LOG"\nexit 0\n',
    }
    for name, body in shims.items():
        p = bin_dir / name
        p.write_text(body)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return bin_dir


@pytest.fixture
def sandbox():
    tmp = Path(tempfile.mkdtemp())
    (tmp / "backups").mkdir()
    yield tmp
    shutil.rmtree(tmp, ignore_errors=True)


def run_script(name, sandbox, extra_env=None, args=()):
    env = {"PATH": f"{make_shims(sandbox)}:{os.environ['PATH']}", "HOME": str(sandbox),
           "BACKUP_DIR": str(sandbox / "backups"), "FAKE_LOG": str(sandbox / "calls.log")}
    env.update(extra_env or {})
    p = subprocess.run(["bash", str(SCRIPTS / name), *args], env=env, capture_output=True, text=True, timeout=30)
    log = (sandbox / "calls.log").read_text() if (sandbox / "calls.log").exists() else ""
    return p, log


def dumps(sandbox):
    return sorted((sandbox / "backups").glob("forge_obs_*.dump"))


def test_refuses_to_run_without_an_upload_target_and_creates_nothing(sandbox):
    p, _ = run_script("backup_postgres.sh", sandbox, {"DATABASE_ADMIN_URL": URL})
    assert p.returncode == 1 and "BACKUP_S3_URI" in p.stderr and dumps(sandbox) == []


def test_requires_the_database_url(sandbox):
    p, _ = run_script("backup_postgres.sh", sandbox, {"BACKUP_ALLOW_LOCAL": "true"})
    assert p.returncode != 0 and "DATABASE_ADMIN_URL" in p.stderr


def test_local_only_mode_writes_a_dump_and_a_checksum_and_calls_no_upload(sandbox):
    p, log = run_script("backup_postgres.sh", sandbox, {"DATABASE_ADMIN_URL": URL, "BACKUP_ALLOW_LOCAL": "true"})
    assert p.returncode == 0, p.stderr
    d = dumps(sandbox)
    assert len(d) == 1 and Path(str(d[0]) + ".sha256").exists() and log == ""


def test_upload_uses_the_endpoint_and_bucket_path_for_both_files(sandbox):
    p, log = run_script("backup_postgres.sh", sandbox, {
        "DATABASE_ADMIN_URL": URL, "BACKUP_S3_URI": "s3://bucket/forgeobserver/",
        "BACKUP_S3_ENDPOINT": "https://acct.r2.cloudflarestorage.com"})
    assert p.returncode == 0, p.stderr
    calls = [c for c in log.splitlines() if c.startswith("--endpoint-url")]
    assert len(calls) == 2 and all("https://acct.r2.cloudflarestorage.com s3 cp" in c for c in calls)
    assert "s3://bucket/forgeobserver/forge_obs_" in calls[0] and calls[0].count(".sha256") == 0   # the dump itself
    assert calls[1].count(".sha256") == 2                                                          # its checksum, source and target
    assert "forgeobserver//" not in log                                                            # trailing slash handled
    assert any(c.rstrip().endswith("--only-show-errors") for c in calls)


def test_credentials_never_appear_in_output(sandbox):
    p, log = run_script("backup_postgres.sh", sandbox, {"DATABASE_ADMIN_URL": URL, "BACKUP_ALLOW_LOCAL": "true"})
    assert PASSWORD not in p.stdout + p.stderr + log


def test_a_suspiciously_small_dump_fails_and_is_removed(sandbox):
    p, _ = run_script("backup_postgres.sh", sandbox, {"DATABASE_ADMIN_URL": URL, "BACKUP_ALLOW_LOCAL": "true",
                                                      "FAKE_DUMP_BYTES": "100"})
    assert p.returncode == 1 and "treating as failed" in p.stderr and dumps(sandbox) == []


def test_an_unreadable_archive_fails_the_backup_instead_of_uploading_it(sandbox):
    p, log = run_script("backup_postgres.sh", sandbox, {
        "DATABASE_ADMIN_URL": URL, "BACKUP_S3_URI": "s3://b/x", "FAKE_RESTORE_FAIL": "1"})
    assert p.returncode != 0 and log == ""                      # nothing was uploaded


def test_only_the_newest_local_copies_are_kept(sandbox):
    base = time.time() - 1000
    for i in range(5):
        f = sandbox / "backups" / f"forge_obs_2026010{i}T000000Z.dump"
        f.write_bytes(b"x" * 2000)
        Path(str(f) + ".sha256").write_text("x")
        os.utime(f, (base + i, base + i))
    p, _ = run_script("backup_postgres.sh", sandbox, {"DATABASE_ADMIN_URL": URL, "BACKUP_ALLOW_LOCAL": "true",
                                                      "BACKUP_KEEP_LOCAL": "2"})
    assert p.returncode == 0, p.stderr
    kept = dumps(sandbox)
    assert len(kept) == 2 and kept[-1].name > "forge_obs_20260104T000000Z.dump"
    assert not (sandbox / "backups" / "forge_obs_20260100T000000Z.dump.sha256").exists()


# ── verify_backup.sh ──────────────────────────────────────────────────────────

def test_verify_fails_clearly_when_there_is_no_dump(sandbox):
    p, _ = run_script("verify_backup.sh", sandbox, {"DATABASE_ADMIN_URL": URL})
    assert p.returncode == 1 and "no dump found" in p.stderr


def test_verify_detects_a_corrupted_dump_before_touching_the_database(sandbox):
    f = sandbox / "backups" / "forge_obs_20260101T000000Z.dump"
    f.write_bytes(b"x" * 2000)
    Path(str(f) + ".sha256").write_text(f"{'0' * 64}  {f.name}\n")
    p, log = run_script("verify_backup.sh", sandbox, {"DATABASE_ADMIN_URL": URL})
    assert p.returncode != 0 and "psql" not in log                # stopped at the checksum


def test_verify_creates_and_drops_a_scratch_database_and_never_touches_the_live_one(sandbox):
    f = sandbox / "backups" / "forge_obs_20260101T000000Z.dump"
    f.write_bytes(b"x" * 2000)
    subprocess.run(["sha256sum", f.name], cwd=f.parent, stdout=open(str(f) + ".sha256", "w"), check=True)
    # psql shim returns nothing, so the row-count guard must reject the "restore": proves it checks content
    p, log = run_script("verify_backup.sh", sandbox, {"DATABASE_ADMIN_URL": URL})
    assert "CREATE DATABASE" in log and "DROP DATABASE" in log
    assert "forge_verify_" in log
    # Connecting to the live database is only for CREATE/DROP DATABASE; every other statement (extension,
    # row counts) must run against the scratch database.
    others = [l for l in log.splitlines() if l.startswith("psql") and "DATABASE" not in l]
    assert others and all("forge_verify_" in l for l in others)
    assert p.returncode != 0
