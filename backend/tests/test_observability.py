import json
import logging
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from starlette.requests import Request

from app.config import settings
from app.main import _metrics_client_allowed
from app.observability.context import bind_context, reset_context
from app.observability.logging import JsonFormatter, redact
from app.observability.metrics import (
    _label,
    _route_label,
    observe_budget_circuit,
    observe_rag,
    set_recovery_duration,
    set_worker_queue_backlog,
    set_worker_queue_oldest_age,
)
from app.observability.operational_state import refresh_operational_freshness


def _request(client_host: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/metrics",
            "headers": [],
            "client": (client_host, 12345),
            "server": ("backend", 8000),
            "scheme": "http",
        }
    )


class ObservabilityTest(unittest.TestCase):
    def test_structured_logs_redact_headers_credentials_and_sensitive_tool_fields(self) -> None:
        record = logging.LogRecord(
            "test",
            logging.INFO,
            __file__,
            1,
            "Authorization: Bearer secret-token password=plain",
            (),
            None,
        )
        record.event = "provider.call"
        record.request_id = "request-1"
        record.tool = "create_ticket"
        record.arguments = {"api_key": "secret", "summary": "VPN"}
        record.prompt = "private prompt"
        record.document_content = "raw private document"
        record.raw_response = "raw provider response"

        payload = json.loads(JsonFormatter().format(record))

        self.assertEqual("provider.call", payload["event"])
        self.assertEqual("request-1", payload["request_id"])
        self.assertIn("message", payload)
        self.assertIn("Bearer [redacted]", payload["message"])
        self.assertNotIn("secret-token", json.dumps(payload))
        self.assertNotIn("plain", json.dumps(payload))
        self.assertNotIn("private prompt", json.dumps(payload))
        self.assertNotIn("raw private document", json.dumps(payload))
        self.assertNotIn("raw provider response", json.dumps(payload))
        self.assertNotIn("VPN", json.dumps(payload))
        self.assertEqual("[redacted]", redact({"Authorization": "x"})["Authorization"])

    def test_structured_logs_include_correlators_and_pseudonymize_tenant_ids(self) -> None:
        workspace_id = uuid.uuid4()
        user_id = uuid.uuid4()
        context_token = bind_context(
            request_id="request-7",
            trace_id="trace-7",
            workspace_id=workspace_id,
            user_id=user_id,
            job_id="job-7",
        )
        try:
            record = logging.LogRecord(
                "test", logging.INFO, __file__, 1, "provider call completed", (), None
            )
            record.event = "provider.call"
            record.model_call_id = "model-call-7"
            record.latency_ms = 123
            record.retry_count = 2
            record.cost_usd = 0.0123
            payload = json.loads(JsonFormatter().format(record))
        finally:
            reset_context(context_token)

        serialized = json.dumps(payload)
        self.assertEqual("provider call completed", payload["message"])
        self.assertEqual("request-7", payload["request_id"])
        self.assertEqual("trace-7", payload["trace_id"])
        self.assertEqual("job-7", payload["task_id"])
        self.assertEqual("model-call-7", payload["model_call_id"])
        self.assertEqual(123, payload["duration_ms"])
        self.assertEqual(2, payload["retry_count"])
        self.assertEqual(0.0123, payload["cost_usd"])
        self.assertRegex(payload["workspace_ref"], r"^ws_[0-9a-f]{16}$")
        self.assertRegex(payload["user_ref"], r"^usr_[0-9a-f]{16}$")
        self.assertNotIn(str(workspace_id), serialized)
        self.assertNotIn(str(user_id), serialized)

    def test_metrics_reject_uuid_and_dynamic_request_routes(self) -> None:
        self.assertEqual("unknown", _label("a0bb6b5c-50fd-4e4a-8a3f-9ac6921782b4"))
        self.assertEqual("unmatched", _route_label("/api/v1/agent-runs/a0bb6b5c-50fd-4e4a-8a3f-9ac6921782b4"))
        self.assertEqual("unmatched", _route_label("/api/v1/chat?q=raw-question"))
        self.assertEqual("/api/v1/agent-runs/{run_id}", _route_label("/api/v1/agent-runs/{run_id}"))

    def test_metrics_endpoint_accepts_only_configured_private_networks(self) -> None:
        with patch.object(settings, "metrics_trusted_networks", ["127.0.0.1/32", "10.0.0.0/8"]):
            self.assertTrue(_metrics_client_allowed(_request("127.0.0.1")))
            self.assertTrue(_metrics_client_allowed(_request("10.7.2.3")))
            self.assertFalse(_metrics_client_allowed(_request("203.0.113.9")))

    def test_operational_markers_ignore_malformed_data_and_read_valid_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker_dir = Path(directory) / ".operations"
            marker_dir.mkdir()
            (marker_dir / "backup-success.json").write_text(
                '{"completed_at":"2026-07-19T00:00:00+00:00"}', encoding="utf-8"
            )
            (marker_dir / "restore-drill-success.json").write_text("not-json", encoding="utf-8")

            freshness = refresh_operational_freshness(directory)

        self.assertGreater(freshness["backup"], 0)
        self.assertEqual(0.0, freshness["restore_drill"])
        self.assertEqual(0.0, freshness["restore_drill_duration"])

    def test_operational_marker_publishes_restore_duration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker_dir = Path(directory) / ".operations"
            marker_dir.mkdir()
            (marker_dir / "restore-drill-success.json").write_text(
                json.dumps(
                    {
                        "started_at": "2026-07-19T00:00:00+00:00",
                        "completed_at": "2026-07-19T00:02:30+00:00",
                    }
                ),
                encoding="utf-8",
            )

            freshness = refresh_operational_freshness(directory)

        self.assertEqual(150.0, freshness["restore_drill_duration"])

    def test_budget_rejection_keeps_legacy_circuit_and_new_reason_metric(self) -> None:
        with (
            patch("app.observability.metrics.BUDGET_CIRCUITS") as circuit,
            patch("app.observability.metrics.BUDGET_REJECTIONS") as rejection,
        ):
            observe_budget_circuit("workspace", reason="workspace_budget_exhausted")

        circuit.labels.assert_called_once_with("workspace")
        circuit.labels.return_value.inc.assert_called_once_with()
        rejection.labels.assert_called_once_with(
            "workspace", "workspace_budget_exhausted"
        )
        rejection.labels.return_value.inc.assert_called_once_with()

    def test_queue_and_recovery_gauges_clamp_negative_values(self) -> None:
        with (
            patch("app.observability.metrics.WORKER_QUEUE_BACKLOG") as backlog,
            patch("app.observability.metrics.WORKER_QUEUE_OLDEST_AGE") as oldest,
            patch("app.observability.metrics.RECOVERY_DURATION") as recovery,
        ):
            set_worker_queue_backlog(-4, queue="arq")
            set_worker_queue_oldest_age(-1.5, queue="arq")
            set_recovery_duration(-9, operation="restore_drill")

        backlog.labels.assert_called_once_with("arq")
        backlog.labels.return_value.set.assert_called_once_with(0)
        oldest.labels.assert_called_once_with("arq")
        oldest.labels.return_value.set.assert_called_once_with(0.0)
        recovery.labels.assert_called_once_with("restore_drill")
        recovery.labels.return_value.set.assert_called_once_with(0.0)

    def test_rag_disconnect_records_sse_interruption(self) -> None:
        with (
            patch("app.observability.metrics.RAG_REQUESTS"),
            patch("app.observability.metrics.RAG_DURATION"),
            patch("app.observability.metrics.RAG_TTFT"),
            patch("app.observability.metrics.SSE_INTERRUPTION") as interruption,
        ):
            observe_rag(
                outcome="client_disconnected",
                duration_seconds=1.2,
                first_token_seconds=0.2,
            )

        interruption.labels.assert_called_once_with("rag", "client_disconnected")
        interruption.labels.return_value.inc.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
