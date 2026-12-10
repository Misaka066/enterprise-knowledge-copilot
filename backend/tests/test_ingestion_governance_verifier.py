from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from scripts import verify_ingestion_governance as verifier


class VerificationDatabaseSafetyTest(unittest.TestCase):
    def test_requires_explicit_test_database_variable(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(
                verifier.VerificationError,
                "TEST_POSTGRES_DATABASE_URL is required",
            ):
                verifier._test_database_url()

    def test_rejects_non_test_database(self) -> None:
        with self.assertRaisesRegex(
            verifier.VerificationError,
            "must contain 'test' or 'verify'",
        ):
            verifier._test_database_url(
                "postgresql+asyncpg://postgres:secret@localhost/production"
            )

    def test_derives_bounded_safe_database_names(self) -> None:
        base = verifier._test_database_url(
            "postgresql+asyncpg://postgres:secret@localhost/ingestion_test"
        )

        target = verifier._database_url(base, "historical")

        self.assertEqual("ingestion_test_historical", target.database)
        self.assertLessEqual(len(target.database or ""), 63)


class VerificationEvidenceTest(unittest.IsolatedAsyncioTestCase):
    async def test_report_contains_assertions_without_captured_payload(self) -> None:
        raw_pii = "13800138000"

        async def sanitized_scenario():
            captured_in_memory = raw_pii
            self.assertEqual(raw_pii, captured_in_memory)
            return {
                "provider_calls": 1,
                "raw_pii_occurrences": 0,
                "passed": True,
            }

        with patch.dict(
            verifier._SCENARIOS,
            {"governance": sanitized_scenario},
            clear=True,
        ):
            report = await verifier._execute("governance")

        serialized = json.dumps(report, ensure_ascii=False)
        self.assertEqual("passed", report["status"])
        self.assertNotIn(raw_pii, serialized)
        self.assertEqual(
            0,
            report["results"]["governance"]["assertions"]["raw_pii_occurrences"],
        )

    async def test_all_runs_each_registered_scenario_once(self) -> None:
        calls: list[str] = []

        def scenario(name: str):
            async def run():
                calls.append(name)
                return {"passed": True}

            return run

        with patch.dict(
            verifier._SCENARIOS,
            {"migration": scenario("migration"), "faults": scenario("faults")},
            clear=True,
        ):
            report = await verifier._execute("all")

        self.assertEqual(["migration", "faults"], calls)
        self.assertEqual({"migration", "faults"}, set(report["results"]))

    async def test_unexpected_error_message_does_not_expose_payload(self) -> None:
        raw_pii = "11010519491231002X"

        message = verifier._safe_error(RuntimeError(raw_pii))

        self.assertEqual("RuntimeError", message)
        self.assertNotIn(raw_pii, message)


class AntivirusSettingRestorationTest(unittest.TestCase):
    def test_clamav_settings_are_restored(self) -> None:
        previous = (
            verifier.settings.clamav_enabled,
            verifier.settings.clamav_host,
            verifier.settings.clamav_port,
        )

        with verifier._clamav_settings("verification.invalid", 3320):
            self.assertTrue(verifier.settings.clamav_enabled)
            self.assertEqual("verification.invalid", verifier.settings.clamav_host)
            self.assertEqual(3320, verifier.settings.clamav_port)

        self.assertEqual(
            previous,
            (
                verifier.settings.clamav_enabled,
                verifier.settings.clamav_host,
                verifier.settings.clamav_port,
            ),
        )


if __name__ == "__main__":
    unittest.main()
