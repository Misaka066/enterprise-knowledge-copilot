import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

spec = importlib.util.spec_from_file_location("image_security_gate", Path(__file__).parents[1] / "scripts/image_security_gate.py")
gate_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate_module)


class SecurityGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "evidence.md").write_text("实际检查证据")
        self.now = datetime(2026, 11, 5, tzinfo=timezone.utc)
        self.digest = "sha256:" + "a" * 64
        self.purl = "pkg:deb/debian/example@1.2?arch=amd64&distro=debian-13"
        self.raw = {"Metadata": {"ImageID": self.digest, "ImageConfig": {"architecture": "amd64"}}, "SchemaVersion": 2, "Results": [{"Vulnerabilities": [{"VulnerabilityID": "CVE-2026-123", "PkgName": "example", "InstalledVersion": "1.2", "PkgIdentifier": {"PURL": self.purl}, "Severity": "HIGH"}]}]}
        self.sbom = {"bomFormat": "CycloneDX", "metadata": {"component": {"purl": "pkg:oci/example@" + self.digest + "?arch=amd64"}}, "components": [{"purl": self.purl}]}
        self.conditions = {"image_digest": self.digest, "architecture": "amd64", "uid": 10001, "gid": 10001, "no_new_privileges": True, "effective_capabilities": "0000000000000000", "inspected_files": {"/bin/example": False}}
        ref = {"path": "evidence.md", "sha256": gate_module.file_hash(self.root / "evidence.md")}
        self.statement = {"vulnerability": {"name": "CVE-2026-123"}, "products": [{"@id": "pkg:oci/example@" + self.digest, "subcomponents": [{"@id": self.purl}]}], "status": "not_affected", "justification": "component_not_present", "impact_statement": "漏洞所在组件已删除。", "x-release": {"image_digest": self.digest, "architecture": "amd64", "purl": self.purl, "package_version": "1.2", "issued_at": self.now.isoformat(), "expires_at": (self.now + timedelta(days=30)).isoformat(), "owner": "implementation", "reviewer": "independent-review", "evidence": [ref], "review_evidence": [ref], "runtime_conditions": self.conditions.copy()}}

    def tearDown(self):
        self.tmp.cleanup()

    def run_gate(self, statements=None):
        vex = {"@context": "https://openvex.dev/ns/v0.2.0", "statements": [self.statement] if statements is None else statements}
        return gate_module.gate(self.raw, self.sbom, vex, self.conditions, self.digest, "amd64", self.root, self.now)

    def test_precise_reviewed_exception_closes_one_finding(self):
        self.assertEqual(self.run_gate()["status"], "passed")

    def test_no_exception_and_new_cve_are_blocked(self):
        self.assertEqual(self.run_gate([])["raw_high_critical_unknown"], 1)
        self.raw["Results"][0]["Vulnerabilities"][0]["VulnerabilityID"] = "CVE-2026-999"
        self.assertEqual(self.run_gate()["status"], "blocked")

    def test_identity_version_conditions_expiry_and_missing_evidence_block(self):
        binding = self.statement["x-release"]
        for key, value in [("image_digest", "sha256:" + "b" * 64), ("architecture", "arm64"), ("package_version", "1.3"), ("expires_at", self.now.isoformat()), ("expires_at", (self.now + timedelta(days=31)).isoformat()), ("evidence", []), ("owner", "independent-review"), ("runtime_conditions", {})]:
            with self.subTest(key=key, value=value):
                original = binding[key]
                binding[key] = value
                self.assertEqual(self.run_gate()["status"], "blocked")
                binding[key] = original

    def test_evidence_hash_path_and_unknown_status_block(self):
        self.statement["status"] = "under_investigation"
        self.assertEqual(self.run_gate()["status"], "blocked")
        self.statement["status"] = "not_affected"
        (self.root / "evidence.md").write_text("已变化")
        self.assertEqual(self.run_gate()["status"], "blocked")

    def test_missing_sbom_and_root_permissions_fail_closed(self):
        self.sbom["components"] = []
        with self.assertRaises(ValueError):
            self.run_gate()

    def test_sbom_digest_and_scan_architecture_must_match(self):
        self.sbom["metadata"]["component"]["purl"] = "pkg:oci/other@sha256:" + "b" * 64 + "?arch=amd64"
        with self.assertRaises(ValueError):
            self.run_gate()
        self.sbom["metadata"]["component"]["purl"] = "pkg:oci/example@" + self.digest + "?arch=amd64"
        self.raw["Metadata"]["ImageConfig"]["architecture"] = "arm64"
        with self.assertRaises(ValueError):
            self.run_gate()

    def test_missing_or_unknown_severity_cannot_be_excepted(self):
        item = self.raw["Results"][0]["Vulnerabilities"][0]
        for severity in (None, "UNKNOWN", "unexpected"):
            with self.subTest(severity=severity):
                item["Severity"] = severity
                report = self.run_gate()
                self.assertEqual(report["status"], "blocked")
                self.assertEqual(report["closed_findings"], 0)

    def test_digest_substring_and_malformed_statement_are_blocked(self):
        self.statement["products"][0]["@id"] += "-wrong"
        self.assertEqual(self.run_gate()["status"], "blocked")
        self.assertEqual(self.run_gate(["bad statement"])["status"], "blocked")

    def test_caddy_profile_cannot_relax_application_permissions(self):
        vex = {"@context": "https://openvex.dev/ns/v0.2.0", "statements": []}
        self.conditions.update(uid=0, gid=0, runtime_role="caddy", no_new_privileges=False)
        with self.assertRaises(ValueError):
            self.run_gate([])
        with self.assertRaises(ValueError):
            gate_module.gate(self.raw, self.sbom, vex, self.conditions, self.digest, "amd64", self.root, self.now, runtime_profile="caddy")
        self.raw["Metadata"]["ImageConfig"]["config"] = {"Cmd": ["caddy", "run", "--config", "/etc/caddy/Caddyfile"]}
        report = gate_module.gate(self.raw, self.sbom, vex, self.conditions, self.digest, "amd64", self.root, self.now, runtime_profile="caddy")
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["raw_high_critical_unknown"], 1)
        self.conditions["runtime_role"] = "application"
        with self.assertRaises(ValueError):
            gate_module.gate(self.raw, self.sbom, vex, self.conditions, self.digest, "amd64", self.root, self.now, runtime_profile="caddy")
        self.sbom["components"] = [{"purl": self.purl}]
        self.conditions["uid"] = 0
        with self.assertRaises(ValueError):
            self.run_gate()

    def test_infrastructure_scans_validate_complete_identity_and_unknown_severity(self):
        vex = {"@context": "https://openvex.dev/ns/v0.2.0", "statements": []}
        binding = {"image_digest": self.digest, "architecture": "amd64", "inspected_files": {}}
        for severity in (None, "unrecognized", "UNKNOWN", "HIGH", "CRITICAL"):
            with self.subTest(severity=severity):
                self.raw["Results"][0]["Vulnerabilities"][0]["Severity"] = severity
                report = gate_module.gate(self.raw, self.sbom, vex, binding, self.digest, "amd64", self.root, self.now, runtime_profile="infrastructure")
                self.assertEqual(report["status"], "blocked")
                self.assertEqual(report["raw_high_critical_unknown"], 1)
                self.assertEqual(report["runtime_acceptance"], "not_executed")
        self.raw["Results"] = []
        report = gate_module.gate(self.raw, self.sbom, vex, binding, self.digest, "amd64", self.root, self.now, runtime_profile="infrastructure")
        self.assertEqual(report["status"], "passed")
        for invalid_raw in ({}, {**self.raw, "SchemaVersion": 1}):
            with self.assertRaises(ValueError):
                gate_module.gate(invalid_raw, self.sbom, vex, binding, self.digest, "amd64", self.root, self.now, runtime_profile="infrastructure")
        self.sbom["metadata"]["component"]["purl"] += "-invalid"
        with self.assertRaises(ValueError):
            gate_module.gate(self.raw, self.sbom, vex, binding, self.digest, "amd64", self.root, self.now, runtime_profile="infrastructure")

    def test_infrastructure_scan_cannot_authorize_runtime_exception(self):
        vex = {"@context": "https://openvex.dev/ns/v0.2.0", "statements": [self.statement]}
        with self.assertRaises(ValueError):
            gate_module.gate(self.raw, self.sbom, vex, self.conditions, self.digest, "amd64", self.root, self.now, runtime_profile="infrastructure")

    def test_scan_entrypoint_default_platform_writes_reports_and_propagates_gate(self):
        # The host's Bash 3.2 treats empty arrays as unbound under set -u.
        # Both default CI scans and explicitly selected architectures must run.
        mock_bin = self.root / "bin"
        mock_bin.mkdir()
        fixture = self.root / "fixtures.json"
        fixture.write_text(json.dumps({"raw": self.raw, "sbom": self.sbom}))
        trace = self.root / "docker-calls.jsonl"
        mock_docker = mock_bin / "docker"
        mock_docker.write_text('''#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
args=sys.argv[1:]
with Path(os.environ['MOCK_DOCKER_TRACE']).open('a') as stream:
    stream.write(json.dumps(args)+'\\n')
mount=next(arg for arg in args if arg.endswith(':/reports'))
root=Path(mount[:-len(':/reports')])
output=args[args.index('--output')+1]
key='raw' if output.endswith('/raw.json') else 'sbom'
value=json.loads(Path(os.environ['MOCK_DOCKER_FIXTURE']).read_text())[key]
(root/Path(output).name).write_text(json.dumps(value))
''')
        mock_docker.chmod(0o755)
        script = Path(__file__).parents[1] / "scripts/scan-image.sh"
        vex = self.root / "no-exceptions.json"
        vex.write_text(json.dumps({"@context": "https://openvex.dev/ns/v0.2.0", "statements": []}))
        env = {**os.environ, "PATH": str(mock_bin) + os.pathsep + os.environ["PATH"], "DOCKER_CONFIG": str(self.root / "docker-config"), "MOCK_DOCKER_FIXTURE": str(fixture), "MOCK_DOCKER_TRACE": str(trace)}
        env.pop("IMAGE_SCAN_PLATFORM", None)
        for platform in (None, "linux/amd64"):
            with self.subTest(platform=platform):
                selected = env if platform is None else {**env, "IMAGE_SCAN_PLATFORM": platform}
                output = self.root / ("default" if platform is None else "explicit")
                process = subprocess.run(["/bin/bash", str(script), self.digest, str(output), str(vex), "infrastructure"], env=selected, capture_output=True, text=True)
                self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
                self.assertTrue((output / "raw.json").exists())
                self.assertTrue((output / "sbom.json").exists())
                report = json.loads((output / "gate.json").read_text())
                self.assertEqual(report["status"], "blocked")
                self.assertEqual(report["raw_high_critical_unknown"], 1)
        calls = [json.loads(line) for line in trace.read_text().splitlines()]
        self.assertEqual(len(calls), 4)
        self.assertTrue(all("--platform" not in call for call in calls[:2]))
        self.assertTrue(all(call[call.index("--platform") + 1] == "linux/amd64" for call in calls[2:]))


if __name__ == "__main__":
    unittest.main()
