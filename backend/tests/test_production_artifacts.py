import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.verify_restore import _run_with_cleanup


ROOT = Path(__file__).parents[2]
SCRIPTS = ROOT / "infra" / "scripts"
BACKEND_DIGEST = "a" * 64
FRONTEND_DIGEST = "b" * 64
PREVIOUS_BACKEND_DIGEST = "c" * 64
PREVIOUS_FRONTEND_DIGEST = "d" * 64


def _image(name: str, digest: str) -> str:
    return f"ghcr.io/example/{name}@sha256:{digest}"


def _write_manifest(path: Path, *, rollback: Path | None = None, caddy_image: str | None = _image("caddy", "e" * 64)) -> None:
    command = [
        "bash",
        str(SCRIPTS / "write-release-manifest.sh"),
        "--backend-image",
        _image("backend", BACKEND_DIGEST),
        "--worker-image",
        _image("backend", BACKEND_DIGEST),
        "--frontend-image",
        _image("frontend", FRONTEND_DIGEST),
        "--source-tree-sha256",
        "f" * 64,
        "--git-sha",
        "deadbeef",
        "--alembic-revision",
        "20260719_0018",
        "--config-version",
        "deadbeef",
        "--output",
        str(path),
    ]
    if caddy_image is not None:
        command.extend(("--caddy-image", caddy_image))
    if rollback is not None:
        command.extend(("--rollback-manifest", str(rollback)))
    subprocess.run(command, cwd=ROOT, check=True, capture_output=True, text=True)


class ProductionArtifactsTest(unittest.TestCase):
    def test_application_rollback_retains_current_infrastructure_and_old_application_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            active, prior, output = (root / name for name in ("active.json", "prior.json", "rollback.json"))
            _write_manifest(active)
            historical = json.loads(active.read_text())
            historical["images"]["backend"] = _image("backend", PREVIOUS_BACKEND_DIGEST)
            historical["images"]["worker"] = historical["images"]["backend"]
            historical["images"]["evaluation_worker"] = historical["images"]["backend"]
            historical["release"]["git_sha"] = "previous-release"
            historical["release"]["source_tree_sha256"] = "1" * 64
            historical["runtime_contract"].pop("caddy_version")
            historical["infrastructure_images"]["clamav"] = _image("clamav-old", "e" * 64)
            historical["infrastructure_images"]["caddy"] = _image("caddy-old", "e" * 64)
            prior.write_text(json.dumps(historical))
            subprocess.run([
                "bash", "-c", 'source "$1"; write_application_rollback_manifest "$2" "$3" "$4"; load_release_manifest "$4"',
                "test", str(SCRIPTS / "lib.sh"), str(prior), str(active), str(output),
            ], check=True, capture_output=True)
            composed = json.loads(output.read_text())
            self.assertEqual(historical["images"], composed["images"])
            self.assertEqual(historical["release"], composed["release"])
            self.assertEqual(historical["alembic_revision"], composed["alembic_revision"])
            self.assertEqual(json.loads(active.read_text())["infrastructure_images"], composed["infrastructure_images"])
            self.assertEqual("v2.11.7-security.2", composed["runtime_contract"]["caddy_version"])
            self.assertEqual(historical, json.loads(prior.read_text()))
            rollback = (SCRIPTS / "rollback.sh").read_text()
            self.assertIn('cp "$rollback_runtime" "$state_dir/current-release.json"', rollback)

    def test_release_requires_explicit_pinned_caddy_and_rejects_old_security_contract(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "release.json"
            for image in (None, "caddy:2.11.7-alpine"):
                with self.subTest(image=image), self.assertRaises(subprocess.CalledProcessError):
                    _write_manifest(output, caddy_image=image)
            _write_manifest(output)
            manifest = json.loads(output.read_text())
            command = ["bash", "-c", 'source "$1"; load_release_manifest "$2"', "test", str(SCRIPTS / "lib.sh"), str(output)]
            self.assertEqual(0, subprocess.run(command, capture_output=True).returncode)
            for field in ("caddy_version", "clamav"):
                with self.subTest(field=field):
                    modified = json.loads(json.dumps(manifest))
                    if field == "caddy_version":
                        modified["runtime_contract"].pop(field)
                    else:
                        modified["infrastructure_images"][field] = _image("clamav-old", "e" * 64)
                    output.write_text(json.dumps(modified))
                    self.assertNotEqual(0, subprocess.run(command, capture_output=True).returncode)

    def test_restore_verification_disposes_engine_on_the_same_event_loop(self) -> None:
        loops = []

        async def verify(_manifest: Path, _uploads: Path) -> dict[str, object]:
            loops.append(asyncio.get_running_loop())
            return {"status": "verified"}

        async def dispose() -> None:
            loops.append(asyncio.get_running_loop())

        with (
            patch("scripts.verify_restore._run", new=verify),
            patch(
                "scripts.verify_restore.engine",
                new=SimpleNamespace(dispose=dispose),
            ),
        ):
            report = asyncio.run(
                _run_with_cleanup(Path("manifest.json"), Path("uploads"))
            )

        self.assertEqual({"status": "verified"}, report)
        self.assertIs(loops[0], loops[1])

    def test_caddy_requires_automatic_https_site_and_persistent_config(self) -> None:
        template = (ROOT / "infra" / "caddy" / "Caddyfile.template").read_text(encoding="utf-8")
        compose = (ROOT / "infra" / "compose" / "production.yml").read_text(encoding="utf-8")
        deploy = (SCRIPTS / "deploy-blue-green.sh").read_text(encoding="utf-8")
        rollback = (SCRIPTS / "rollback.sh").read_text(encoding="utf-8")

        self.assertNotIn("auto_https off", template)
        self.assertIn("{$CADDY_SITE_ADDRESS}", template)
        self.assertIn("{$ACME_EMAIL}", template)
        self.assertIn('"80:80"', compose)
        self.assertIn('"443:443"', compose)
        self.assertIn("caddy-data:/data", compose)
        self.assertIn("smoke_public_https", deploy)
        self.assertIn("smoke_public_https", rollback)
        self.assertIn('"http://$site_address/ready"', (SCRIPTS / "lib.sh").read_text(encoding="utf-8"))
        self.assertIn("location:", (SCRIPTS / "lib.sh").read_text(encoding="utf-8").lower())

    def test_indeterminate_external_writes_have_a_page_alert_and_dashboard_series(self) -> None:
        rules = (ROOT / "infra" / "observability" / "rules" / "slo.yml").read_text(
            encoding="utf-8"
        )
        dashboard = json.loads(
            (ROOT / "infra" / "observability" / "grafana" / "dashboards" / "ekc-overview.json").read_text(
                encoding="utf-8"
            )
        )

        self.assertIn("alert: ExternalWriteIndeterminate", rules)
        self.assertIn("severity: page", rules)
        self.assertIn("ekc_external_write_indeterminate_total", json.dumps(dashboard))

    def test_ingestion_verification_is_destructive_only_for_test_resources(self) -> None:
        verifier = (
            ROOT / "backend" / "scripts" / "verify_ingestion_governance.py"
        ).read_text(encoding="utf-8")
        runner = (SCRIPTS / "verify-ingestion-governance.sh").read_text(
            encoding="utf-8"
        )
        workflow = (ROOT / ".github" / "workflows" / "quality.yml").read_text(
            encoding="utf-8"
        )

        self.assertIn("TEST_POSTGRES_DATABASE_URL", verifier)
        self.assertNotIn('os.getenv("DATABASE_URL"', verifier)
        self.assertIn("refusing to recreate a non-verification database", verifier)
        self.assertIn("@sha256:", runner)
        self.assertIn('project_name="rag-ingestion-verify-', runner)
        self.assertIn("ingestion-governance:", workflow)
        self.assertIn("vars.CLAMAV_IMAGE", workflow)
        self.assertIn(
            "needs: [postgres-contracts, ingestion-governance, fault-contracts]",
            workflow,
        )

    def test_rollback_starts_and_smokes_the_pinned_prior_color_before_proxy_switch(self) -> None:
        rollback = (SCRIPTS / "rollback.sh").read_text(encoding="utf-8")
        start = rollback.index('production_compose --profile "$rollback_color" up -d')
        smoke = rollback.index('smoke_frontend_backend "frontend-$rollback_color"')
        proxy = rollback.index("caddy reload")

        self.assertLess(start, smoke)
        self.assertLess(smoke, proxy)

    def test_release_manifest_records_pinned_images_and_prior_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            prior = root / "prior.json"
            prior.write_text(
                json.dumps(
                    {
                        "release": {"git_sha": "previous-release"},
                        "images": {
                            "backend": _image("backend", PREVIOUS_BACKEND_DIGEST),
                            "worker": _image("backend", PREVIOUS_BACKEND_DIGEST),
                            "frontend": _image("frontend", PREVIOUS_FRONTEND_DIGEST),
                        },
                    }
                ),
                encoding="utf-8",
            )
            output = root / "release-manifest.json"
            _write_manifest(output, rollback=prior)

            manifest = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(2, manifest["schema_version"])
        self.assertEqual(_image("caddy", "e" * 64), manifest["infrastructure_images"]["caddy"])
        self.assertEqual("v2.11.7-security.2", manifest["runtime_contract"]["caddy_version"])
        self.assertEqual("f" * 64, manifest["release"]["source_tree_sha256"])
        self.assertEqual(_image("backend", BACKEND_DIGEST), manifest["images"]["worker"])
        self.assertEqual(
            _image("backend", PREVIOUS_BACKEND_DIGEST), manifest["rollback"]["backend"]
        )
        self.assertEqual("20260719_0018", manifest["alembic_revision"])

    def test_upload_archive_checksum_manifest_round_trips(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "uploads"
            nested = source / "kb" / "document.md"
            nested.parent.mkdir(parents=True)
            nested.write_text("policy content", encoding="utf-8")
            (source / "root.txt").write_text("root", encoding="utf-8")
            archive = root / "uploads.tar"
            files = root / "uploads-files.json"
            dump = root / "ekc.dump"
            dump.write_bytes(b"postgres-custom-format-fixture")
            release = root / "release-manifest.json"
            _write_manifest(release)

            subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS / "archive_uploads.py"),
                    "--source",
                    str(source),
                    "--archive",
                    str(archive),
                    "--manifest",
                    str(files),
                ],
                cwd=ROOT,
                check=True,
            )
            backup_manifest = root / "backup-manifest.json"
            subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS / "backup_manifest.py"),
                    "--output",
                    str(backup_manifest),
                    "--dump",
                    str(dump),
                    "--uploads-archive",
                    str(archive),
                    "--uploads-files",
                    str(files),
                    "--release-manifest",
                    str(release),
                    "--documents",
                    "1",
                    "--users",
                    "1",
                    "--workspaces",
                    "1",
                    "--workspace-members",
                    "1",
                    "--knowledge-bases",
                    "1",
                    "--permissions",
                    "1",
                    "--chunks",
                    "2",
                    "--messages",
                    "2",
                    "--citations",
                    "1",
                    "--audit-logs",
                    "3",
                    "--model-cost-entries",
                    "1",
                ],
                cwd=ROOT,
                check=True,
            )
            restored = root / "restored-uploads"
            result = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS / "verify_backup_artifacts.py"),
                    "--manifest",
                    str(backup_manifest),
                    "--dump",
                    str(dump),
                    "--uploads-archive",
                    str(archive),
                    "--uploads-files",
                    str(files),
                    "--release-manifest",
                    str(release),
                    "--extract-to",
                    str(restored),
                ],
                cwd=ROOT,
                check=True,
                capture_output=True,
                text=True,
            )
            restored_content = (restored / "kb" / "document.md").read_text(encoding="utf-8")

        self.assertEqual("verified", json.loads(result.stdout)["status"])
        self.assertEqual("policy content", restored_content)


if __name__ == "__main__":
    unittest.main()
