# Ingestion governance benchmark

This corpus contains 30 generated, anonymous files covering native and malformed
PDF, ordered and merged-cell DOCX, long tables, repeated boilerplate, numeric
content and deterministic/contextual PII. Regenerate it with:

```bash
PYTHONPATH=. uv run python benchmarks/ingestion/generate_fixtures.py
```

Run the mandatory local gate:

```bash
PYTHONPATH=. uv run python benchmarks/ingestion/run_benchmark.py \
  --enforce-gates --output benchmarks/ingestion/local-report.json
```

Install and run isolated candidates:

```bash
uv sync --group benchmark
PYTHONPATH=. uv run --group benchmark python \
  benchmarks/ingestion/run_benchmark.py --presidio \
  --output benchmarks/ingestion/presidio-report.json
PYTHONPATH=. uv run --group benchmark python \
  benchmarks/ingestion/run_benchmark.py --docling \
  --output benchmarks/ingestion/docling-report.json
```

The optional packages are benchmark-only. `presidio_eligible` requires at least
three F1 points over the local rules with no recall loss. `docling_eligible`
requires the planned failure, table-cell, reading-order, provenance and latency
gates. A missing metric fails closed.
