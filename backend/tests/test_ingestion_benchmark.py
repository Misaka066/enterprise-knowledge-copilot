import json
from pathlib import Path
import unittest

from benchmarks.ingestion.run_benchmark import run_local


class AnonymousIngestionBenchmarkTest(unittest.TestCase):
    def test_corpus_has_thirty_anonymous_files_and_passes_local_gates(self):
        root = Path(__file__).parents[1] / "benchmarks" / "ingestion" / "fixtures"
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))

        report, _ = run_local(root, manifest["cases"])

        self.assertTrue(manifest["anonymous"])
        self.assertGreaterEqual(len(manifest["cases"]), 30)
        self.assertEqual(report["malformed_total"], report["malformed_rejected"])
        self.assertEqual(1.0, report["pii"]["recall"])
        self.assertGreaterEqual(report["pii"]["precision"], 0.99)
