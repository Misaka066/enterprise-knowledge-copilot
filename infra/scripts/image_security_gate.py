"""检查完整 Trivy 扫描与有期限的 OpenVEX，输出原始和未关闭风险。"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs

DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
ALLOWED_JUSTIFICATIONS = {"component_not_present", "vulnerable_code_not_present", "vulnerable_code_not_in_execute_path", "vulnerable_code_cannot_be_controlled_by_adversary", "inline_mitigations_already_exist"}


def instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamps must have a timezone")
    return parsed.astimezone(timezone.utc)


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def gate(raw: dict, sbom: dict, vex: dict, conditions: dict, image_digest: str,
         architecture: str, evidence_root: Path, now: datetime | None = None,
         runtime_profile: str = "application") -> dict:
    now = now or datetime.now(timezone.utc)
    if not DIGEST.fullmatch(image_digest) or architecture not in {"amd64", "arm64"}:
        raise ValueError("valid image digest and architecture are required")
    if raw.get("SchemaVersion") != 2 or not isinstance(raw.get("Results"), list):
        raise ValueError("complete Trivy JSON is required")
    metadata = raw.get("Metadata", {})
    if metadata.get("ImageID") != image_digest and not any(ref.endswith("@" + image_digest) for ref in metadata.get("RepoDigests", [])):
        raise ValueError("scan image identity differs from the requested image")
    if metadata.get("ImageConfig", {}).get("architecture") != architecture:
        raise ValueError("scan architecture differs from the requested architecture")
    if not isinstance(sbom.get("components"), list) or sbom.get("bomFormat") != "CycloneDX":
        raise ValueError("complete CycloneDX SBOM is required")
    sbom_purl = sbom.get("metadata", {}).get("component", {}).get("purl", "")
    sbom_identity, _, qualifiers = sbom_purl.partition("?")
    if not sbom_identity.startswith("pkg:oci/") or not sbom_identity.endswith("@" + image_digest) or parse_qs(qualifiers).get("arch") != [architecture]:
        raise ValueError("SBOM image identity or architecture differs from the scan")
    if conditions.get("image_digest") != image_digest or conditions.get("architecture") != architecture:
        raise ValueError("runtime evidence identity differs from the scanned image")
    if runtime_profile == "application":
        if conditions.get("uid") != 10001 or conditions.get("gid") != 10001 or conditions.get("no_new_privileges") is not True or conditions.get("effective_capabilities") != "0000000000000000":
            raise ValueError("runtime permission contract failed")
    elif runtime_profile == "caddy":
        config = metadata.get("ImageConfig", {}).get("config", {})
        if config.get("Cmd", [])[:2] != ["caddy", "run"] or conditions.get("runtime_role") != "caddy":
            raise ValueError("Caddy profile requires a Caddy runtime image")
        if conditions.get("uid") != 0 or conditions.get("gid") != 0 or not isinstance(conditions.get("no_new_privileges"), bool) or not re.fullmatch(r"[0-9a-f]{16}", conditions.get("effective_capabilities", "")):
            raise ValueError("Caddy runtime evidence is incomplete")
    elif runtime_profile == "infrastructure":
        if vex.get("statements"):
            raise ValueError("infrastructure scan does not authorize runtime exceptions")
    else:
        raise ValueError("unsupported runtime profile")
    if not isinstance(conditions.get("inspected_files"), dict):
        raise ValueError("runtime inspection evidence is missing")
    purls = {c.get("purl") for c in sbom["components"]}
    risks = []
    for result in raw["Results"]:
        for item in result.get("Vulnerabilities", []):
            severity = item.get("Severity")
            if severity not in {"LOW", "MEDIUM", "HIGH", "CRITICAL"}:
                severity = "UNKNOWN"
            if severity in {"HIGH", "CRITICAL", "UNKNOWN"}:
                purl = item.get("PkgIdentifier", {}).get("PURL")
                if not purl or purl not in purls:
                    raise ValueError("scan component is absent from SBOM: " + str(item.get("PkgName")))
                risks.append({"cve": item["VulnerabilityID"], "package": item["PkgName"], "version": item["InstalledVersion"], "purl": purl, "severity": severity})
    if vex.get("@context") != "https://openvex.dev/ns/v0.2.0" or not isinstance(vex.get("statements"), list):
        raise ValueError("OpenVEX v0.2.0 document is required")
    closed = set()
    invalid = []
    for statement in vex["statements"]:
        if not isinstance(statement, dict):
            invalid.append({"cve": None, "reason": "statement must be an object"})
            continue
        try:
            binding = statement["x-release"]
            issued, expires = instant(binding["issued_at"]), instant(binding["expires_at"])
            if not issued <= now < expires or expires - issued > timedelta(days=30):
                raise ValueError("expired, future, or longer than 30 days")
            if binding["image_digest"] != image_digest or binding["architecture"] != architecture:
                raise ValueError("image or architecture mismatch")
            if binding["runtime_conditions"] != conditions:
                raise ValueError("runtime conditions changed")
            if not binding["owner"].strip() or not binding["reviewer"].strip() or binding["owner"] == binding["reviewer"]:
                raise ValueError("independent reviewer is required")
            if not statement.get("impact_statement", "").strip() or statement.get("status") != "not_affected" or statement.get("justification") not in ALLOWED_JUSTIFICATIONS:
                raise ValueError("unsupported or unknown vulnerability state")
            for field in ("evidence", "review_evidence"):
                refs = binding[field]
                if not refs:
                    raise ValueError("evidence is missing")
                for ref in refs:
                    path = (evidence_root / ref["path"]).resolve()
                    if not path.is_relative_to(evidence_root.resolve()) or file_hash(path) != ref["sha256"]:
                        raise ValueError("evidence path or checksum mismatch")
            products = statement["products"]
            if len(products) != 1 or products[0]["@id"].partition("?")[0].rsplit("@", 1)[-1] != image_digest:
                raise ValueError("OpenVEX product image does not match")
            actual_purls = {sub["@id"] for product in products for sub in product.get("subcomponents", [])}
            cve = statement["vulnerability"]["name"]
            package_purl = binding["purl"]
            if actual_purls != {package_purl}:
                raise ValueError("exception must match exactly one package purl")
            matches = [r for r in risks if r["cve"] == cve and r["purl"] == package_purl and r["version"] == binding["package_version"]]
            if not matches or any(r["severity"] == "UNKNOWN" for r in matches):
                raise ValueError("CVE/package/version is absent or unknown")
            closed.add((cve, package_purl))
        except (KeyError, TypeError, ValueError, OSError, AttributeError) as exc:
            invalid.append({"cve": statement.get("vulnerability", {}).get("name"), "reason": str(exc)})
    effective = [r for r in risks if (r["cve"], r["purl"]) not in closed]
    report = {"status": "passed" if not effective and not invalid else "blocked", "runtime_profile": runtime_profile, "image_digest": image_digest, "architecture": architecture, "raw_high_critical_unknown": len(risks), "closed_findings": len(risks) - len(effective), "unclosed_risks": effective, "invalid_exceptions": invalid, "evaluated_at": now.isoformat()}
    if runtime_profile == "infrastructure":
        report["runtime_acceptance"] = "not_executed"
    return report


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    for field in ("raw", "sbom", "vex", "conditions", "image-digest", "architecture", "evidence-root", "output"):
        p.add_argument("--" + field, required=True)
    p.add_argument("--runtime-profile", choices=("application", "caddy", "infrastructure"), default="application")
    args = p.parse_args()
    try:
        report = gate(*[json.loads(Path(getattr(args, field)).read_text()) for field in ("raw", "sbom", "vex", "conditions")], args.image_digest, args.architecture, Path(args.evidence_root), runtime_profile=args.runtime_profile)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        report = {"status": "blocked", "error": str(exc)}
    Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({key: report[key] for key in ("status", "raw_high_critical_unknown", "closed_findings", "error") if key in report}, ensure_ascii=False))
    raise SystemExit(0 if report["status"] == "passed" else 1)


if __name__ == "__main__":
    main()
