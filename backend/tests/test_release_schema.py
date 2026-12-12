"""Exercise the release revision and pre-upgrade backup boundaries without real services."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "infra/scripts"
OLD, NEW = "20261120_0053", "20261212_0054"


def _head(directory):
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "release_revision.py")],
        cwd=directory,
        text=True,
        capture_output=True,
    )


def test_head_follows_revision_graph_not_filename_or_annotation(tmp_path):
    (tmp_path / "alembic.ini").write_text("[alembic]\nscript_location = alembic\n")
    versions = tmp_path / "alembic/versions"
    versions.mkdir(parents=True)
    (versions / "z.py").write_text(f"revision: str = '{OLD}'\ndown_revision = None\n")
    (versions / "a.py").write_text(f"revision = '{NEW}'\ndown_revision = '{OLD}'\n")
    assert _head(tmp_path).stdout.strip() == NEW
    (versions / "branch.py").write_text(f"revision = 'another'\ndown_revision = '{OLD}'\n")
    ambiguous = _head(tmp_path)
    assert ambiguous.returncode != 0 and "exactly one" in ambiguous.stderr


def test_quality_head_is_required_before_push_and_passed_to_manifest():
    workflows = ROOT / ".github/workflows"
    quality = yaml.load((workflows / "quality.yml").read_text(), Loader=yaml.BaseLoader)
    release = yaml.load((workflows / "release-ghcr.yml").read_text(), Loader=yaml.BaseLoader)
    job = quality["jobs"]["postgres-contracts"]
    schema = next(step for step in job["steps"] if step.get("id") == "schema")
    assert "../infra/scripts/release_revision.py" in schema["run"]
    database_check = next(
        step for step in job["steps"] if "EXPECTED_ALEMBIC_REVISION" in step.get("env", {})
    )
    assert database_check["env"]["EXPECTED_ALEMBIC_REVISION"] == job["outputs"]["alembic_revision"]
    assert job["outputs"]["alembic_revision"] == "${{ steps.schema.outputs.revision }}"
    output = quality["on"]["workflow_call"]["outputs"]["alembic_revision"]["value"]
    assert output == "${{ jobs.postgres-contracts.outputs.alembic_revision }}"
    build = release["jobs"]["build"]
    assert (
        build["env"]["RELEASE_ALEMBIC_REVISION"]
        == "${{ needs.release-gate.outputs.alembic_revision }}"
    )
    steps = build["steps"]
    push = next(i for i, step in enumerate(steps) if step.get("with", {}).get("push") == "true")
    guard = next(s["run"] for s in steps[:push] if "RELEASE_ALEMBIC_REVISION" in s.get("run", ""))
    manifest = next(s["run"] for s in steps if s.get("id") == "manifest")
    assert '--alembic-revision "$RELEASE_ALEMBIC_REVISION"' in manifest
    head = _head(ROOT / "backend")
    assert head.returncode == 0, head.stderr
    for revision, valid in (("", False), ("two\nheads", False), (head.stdout.strip(), True)):
        result = subprocess.run(
            ["bash", "-c", guard],
            env={"RELEASE_ALEMBIC_REVISION": revision},
            capture_output=True,
        )
        assert (result.returncode == 0) == valid


def _executable(path, body):
    path.write_text("#!/usr/bin/env bash\nset -eu\n" + body)
    path.chmod(0o755)


@pytest.fixture
def deploy(tmp_path):
    # Run the actual scripts up to (but not including) application startup. Only
    # Docker, restic and unrelated runtime checks are replaced in this temp copy.
    scripts = tmp_path / "infra/scripts"
    scripts.mkdir(parents=True)
    for name in (
        "lib.sh",
        "deploy-blue-green.sh",
        "backup.sh",
        "backup_manifest.py",
        "release_revision.py",
    ):
        shutil.copy2(SCRIPTS / name, scripts)
    security = tmp_path / "infra/security"
    security.mkdir()
    lock = security / "infrastructure-images.json"
    shutil.copy2(ROOT / "infra/security" / lock.name, lock)
    with (scripts / "lib.sh").open("a") as lib:
        lib.write("""
initialize_uploads_permissions() { :; }
activate_caddy_release() { :; }
stop_evaluation_worker() { :; }
restore_active_color() { :; }
""")
    _executable(scripts / "preflight.sh", ":")
    _executable(
        scripts / "docker",
        r"""
case "$*" in
  *"SELECT version_num"*) cat "$STATE/db" ;;
  *"pg_catalog.pg_tables"*) echo "$TABLES" ;;
  *"pg_dump -U"*)
    cat "$STATE/db"
    if [[ -n "$DRIFT" ]]; then echo "$DRIFT" > "$STATE/db"; fi ;;
  *"SELECT count("* ) echo 0 ;;
  *" /archive_uploads.py "*) echo '{"files":[]}' >&2 ;;
  *" --entrypoint python "*" -")
    if [[ "$*" == *"backend-old@"* ]]; then echo "$OLD_IMAGE_HEAD"; else echo "$NEW"; fi ;;
  "volume ls"*) echo synthetic-volume ;;
  *"--profile migration run --rm migrate"*)
    echo migrate >> "$STATE/events"; echo "$NEW" > "$STATE/db" ;;
  *" up -d backend-"*) echo startup >> "$STATE/events"; exit 73 ;;
  *"backup-success.json"*) cat >/dev/null ;;
  *"rglob("* ) [[ "$UPLOADS" == empty ]] ;;
  *" up -d "*|*" ps -q "*) : ;;
  *) echo "unexpected docker command: $*" >&2; exit 90 ;;
esac
""",
    )
    _executable(
        scripts / "restic",
        r"""
if [[ "$1" == backup ]]; then
  echo backup >> "$STATE/events"
  cp release-manifest.json ekc.dump "$STATE"
fi
""",
    )
    env_file = tmp_path / "env"
    env_file.write_text(
        f"RESTIC_REPOSITORY={tmp_path}/fake\nRESTIC_PASSWORD_FILE={env_file}\n"
        "CADDY_SITE_ADDRESS=test.invalid\nACME_EMAIL=ops@test.invalid\n"
    )
    (tmp_path / "db").write_text(OLD)
    (tmp_path / "events").touch()
    for name, revision, digit in (("old", OLD, "a"), ("new", NEW, "b")):
        backend = f"backend-{name}@sha256:" + digit * 64
        manifest = {
            "release": {"git_sha": "release-" + name, "source_tree_sha256": digit * 64},
            "images": {
                "backend": backend,
                "worker": backend,
                "frontend": "web@sha256:" + digit * 64,
            },
            "config_version": name,
            "alembic_revision": revision,
            "infrastructure_images": {
                **json.loads(lock.read_text()),
                "caddy": "caddy@sha256:" + digit * 64,
            },
            "runtime_contract": {
                "uid": 10001,
                "gid": 10001,
                "acceptance_purpose_revision": "20261105_0051",
                "caddy_version": "v2.11.7-security.2",
            },
        }
        (tmp_path / (name + ".json")).write_text(json.dumps(manifest))

    def run(active=True, backup=False, **overrides):
        if active:
            (tmp_path / "active-color").write_text("blue")
            shutil.copy2(tmp_path / "old.json", tmp_path / "current-release.json")
        if backup:
            cmd = [scripts / "backup.sh", "--manifest", tmp_path / "current-release.json"]
        else:
            cmd = [
                scripts / "deploy-blue-green.sh",
                "--manifest",
                tmp_path / "new.json",
                "--state-dir",
                tmp_path,
            ]
        env = {
            "STATE": str(tmp_path),
            "PATH": str(scripts) + os.pathsep + os.environ["PATH"],
            "NEW": NEW,
            "DRIFT": "",
            "TABLES": "0",
            "UPLOADS": "empty",
            "OLD_IMAGE_HEAD": OLD,
            **overrides,
        }
        return subprocess.run(
            ["bash", *cmd, "--env-file", env_file],
            env=env,
            text=True,
            capture_output=True,
        )

    return run


def test_deploy_backs_up_old_application_then_records_migrated_recovery_image(tmp_path, deploy):
    result = deploy()
    assert result.returncode == 73, result.stderr
    assert (tmp_path / "events").read_text().splitlines() == ["backup", "migrate", "startup"]
    saved = json.loads((tmp_path / "release-manifest.json").read_text())
    assert saved["alembic_revision"] == (tmp_path / "ekc.dump").read_text().strip() == OLD
    assert saved["images"] == json.loads((tmp_path / "old.json").read_text())["images"]
    target = json.loads((tmp_path / "new.json").read_text())
    assert saved["infrastructure_images"] == target["infrastructure_images"]
    assert saved["release"]["git_sha"] == "release-old"
    assert (tmp_path / "database-release.json").read_bytes() == (tmp_path / "new.json").read_bytes()
    # A failed application switch leaves old traffic on the upgraded database.
    result = deploy(backup=True)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "ekc.dump").read_text().strip() == NEW
    assert (
        json.loads((tmp_path / "release-manifest.json").read_text())["release"]["git_sha"]
        == "release-new"
    )


def test_first_install_backs_up_before_traffic_only_after_migration(tmp_path, deploy):
    result = deploy(active=False)
    assert result.returncode == 73, result.stderr
    assert (tmp_path / "events").read_text().splitlines() == ["migrate", "backup", "startup"]
    assert (tmp_path / "ekc.dump").read_text().strip() == NEW


@pytest.mark.parametrize(
    ("revision", "options", "reason"),
    [
        (NEW, {}, "does not match backup release"),
        (OLD + "\n" + NEW, {}, "expected one database"),
        (OLD, {"OLD_IMAGE_HEAD": NEW}, "backend Alembic head differs"),
        (OLD, {"DRIFT": NEW}, "revision changed during backup"),
        (OLD, {"active": False, "TABLES": "1"}, "no recorded release"),
        (OLD, {"active": False, "UPLOADS": "present"}, "cannot prove uploads are empty"),
    ],
)
def test_deploy_refuses_unverifiable_backup(tmp_path, deploy, revision, options, reason):
    (tmp_path / "db").write_text(revision)
    result = deploy(**options)
    assert result.returncode != 0 and reason in result.stderr, result.stderr
    assert not (tmp_path / "events").read_text()
    assert not (tmp_path / "database-release.json").exists()


def test_active_deployment_never_silently_bootstraps_on_missing_manifest(tmp_path, deploy):
    (tmp_path / "active-color").write_text("green")
    result = deploy(active=False)
    assert result.returncode != 0 and "lacks current-release.json" in result.stderr
    assert not (tmp_path / "events").read_text()
