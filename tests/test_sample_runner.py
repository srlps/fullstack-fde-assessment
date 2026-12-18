import json
import os
import subprocess
import sys
from contextlib import ExitStack
from unittest.mock import Mock

import httpx
import pytest
from pydantic import ValidationError

from quote_service import sample_runner, sample_server
from quote_service.config import ROOT


@pytest.fixture
def synthetic_drafts():
    return [
        {
            "draft_id": draft_id, "rfq_id": "RFQ-TEST", "customer_id": "C1002",
            "created_at": "2026-10-12T08:05:00-05:00", "prepared_by": "S01",
            "proposed_discount_pct": 5,
            "lines": [{"line": 1, "part_number": "TEST", "quantity": 1,
                       "unit": "EA", "extraction_confidence": 0.9}],
        }
        for draft_id in ("TEST-1", "TEST-2")
    ]


def result(draft_id, **overrides):
    value = {
        "draft_id": draft_id, "status": "specialist_only", "workflow_status": "pending_specialist_review",
        "net_total": 10, "effective_discount_pct": 5.2, "approver_id": None,
        "specialist_review_flags": [], "duplicate_of": None,
    }
    value.update(overrides)
    return value


def test_synthetic_drafts_are_submitted_in_order_and_output_is_exact(tmp_path, synthetic_drafts):
    seen = []

    def handle(request):
        body = json.loads(request.content)
        seen.append((request.url.path, body["draft_id"], request.headers["X-User-ID"]))
        if body["draft_id"] == "TEST-2":
            return httpx.Response(201, json=result(
                "TEST-2", status="duplicate", net_total=None,
                effective_discount_pct=None, duplicate_of="TEST-1",
            ))
        return httpx.Response(201, json=result("TEST-1"))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        results = sample_runner.process_drafts(client, "http://example.test", synthetic_drafts)
    assert seen == [("/quotes", "TEST-1", "sample-runner"), ("/quotes", "TEST-2", "sample-runner")]
    output = tmp_path / "routing_results.json"
    sample_runner.write_results(output, results)
    text = output.read_text(encoding="utf-8")
    assert '"net_total": 10.00' in text
    assert '"effective_discount_pct": 5.20' in text
    parsed = json.loads(text)
    assert [row["draft_id"] for row in parsed] == ["TEST-1", "TEST-2"]
    assert set(parsed[0]) == {
        "draft_id", "status", "net_total", "effective_discount_pct", "approver_id",
        "specialist_review_flags", "duplicate_of",
    }
    assert parsed[1]["status"] == "duplicate" and parsed[1]["duplicate_of"] == "TEST-1"
    assert parsed[1]["net_total"] is None and parsed[0]["specialist_review_flags"] == []


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503),
        httpx.Response(200, json=result("TEST-1")),
        httpx.Response(201, json=result("OTHER")),
        httpx.Response(201, json=result("TEST-1", status="pricing_unavailable", net_total=None)),
        httpx.Response(201, json=result("TEST-1", status="approver_required", approver_id=None)),
        httpx.Response(201, json=result("TEST-1", status="duplicate", duplicate_of=None)),
    ],
)
def test_invalid_responses_stop_processing(synthetic_drafts, response):
    calls = []

    def handle(request):
        calls.append(request)
        return response

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(RuntimeError, match="TEST-1"):
            sample_runner.process_drafts(client, "http://example.test", synthetic_drafts)
    assert len(calls) == 1


def test_invalid_draft_is_rejected_before_submission(synthetic_drafts):
    synthetic_drafts[0]["lines"][0]["quantity"] = 0
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500))) as client:
        with pytest.raises(ValidationError):
            sample_runner.process_drafts(client, "http://example.test", synthetic_drafts)


def test_readiness_waits_and_detects_exit(monkeypatch):
    monkeypatch.setattr(sample_runner.time, "sleep", lambda _: None)
    process = Mock()
    process.poll.return_value = None
    responses = iter([httpx.Response(503), httpx.Response(200)])
    with httpx.Client(transport=httpx.MockTransport(lambda request: next(responses))) as client:
        sample_runner.wait_ready(client, process, "http://example.test/health")
    process.poll.return_value = 1
    process.returncode = 1
    with httpx.Client() as client:
        with pytest.raises(RuntimeError, match="code 1"):
            sample_runner.wait_ready(client, process, "http://example.test/health")


def test_readiness_checks_launched_service_identity(monkeypatch):
    monkeypatch.setattr(sample_runner.time, "sleep", lambda _: None)
    process = Mock()
    process.poll.return_value = None
    responses = iter([
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"run_id": "unrelated"}),
        httpx.Response(200, json={"run_id": "ours"}),
    ])
    with httpx.Client(transport=httpx.MockTransport(lambda request: next(responses))) as client:
        sample_runner.wait_ready(client, process, "http://example.test", run_id="ours")


def test_readiness_timeout_and_connection_failure(monkeypatch):
    monkeypatch.setattr(sample_runner.time, "sleep", lambda _: None)
    ticks = iter([0, 0, 2])
    monkeypatch.setattr(sample_runner.time, "monotonic", lambda: next(ticks))
    process = Mock()
    process.poll.return_value = None

    def fail(request):
        raise httpx.ConnectError("unavailable", request=request)

    with httpx.Client(transport=httpx.MockTransport(fail)) as client:
        with pytest.raises(TimeoutError):
            sample_runner.wait_ready(client, process, "http://example.test", timeout=1)


def test_cleanup_targets_only_owned_process_and_kills_after_timeout():
    process = Mock()
    process.poll.return_value = None
    process.wait.side_effect = [subprocess.TimeoutExpired("service", 10), 0]
    sample_runner.stop_process(process)
    process.terminate.assert_called_once()
    process.kill.assert_called_once()
    assert process.wait.call_count == 2
    finished = Mock()
    finished.poll.return_value = 0
    sample_runner.stop_process(finished)
    finished.terminate.assert_not_called()


def test_failed_output_replacement_preserves_existing_file(monkeypatch, tmp_path):
    output = tmp_path / "routing_results.json"
    output.write_text("existing", encoding="utf-8")
    parsed = sample_runner.RoutingResult.model_validate(result("TEST-1"))
    monkeypatch.setattr(sample_runner.os, "replace", Mock(side_effect=OSError("write failed")))
    with pytest.raises(OSError, match="write failed"):
        sample_runner.write_results(output, [parsed])
    assert output.read_text(encoding="utf-8") == "existing"
    assert list(tmp_path.iterdir()) == [output]


def test_runner_uses_mock_defaults_and_distinct_free_ports(monkeypatch, tmp_path, synthetic_drafts):
    source_dir = tmp_path / "data-pack_platform"
    source_dir.mkdir()
    (source_dir / "draft_quotes.json").write_text(
        json.dumps({"drafts": synthetic_drafts * 5}), encoding="utf-8"
    )
    monkeypatch.setattr(sample_runner, "ROOT", tmp_path)
    monkeypatch.setenv("MOCK_FAILURE_RATE", "0")
    monkeypatch.setenv("MOCK_LATENCY_MS", "0")
    ports = Mock(side_effect=[18234, 18234, 18235])
    monkeypatch.setattr(sample_runner, "free_port", ports)
    processes = [Mock(), Mock()]
    for process in processes:
        process.poll.return_value = None
    spawn = Mock(side_effect=processes)
    monkeypatch.setattr(sample_runner.subprocess, "Popen", spawn)
    monkeypatch.setattr(sample_runner, "wait_ready", Mock())
    submit = Mock(return_value=[])
    monkeypatch.setattr(sample_runner, "process_drafts", submit)
    write = Mock()
    monkeypatch.setattr(sample_runner, "write_results", write)

    sample_runner.main()

    env = spawn.call_args_list[0].kwargs["env"]
    assert env["PORT"] == "18234"
    assert "MOCK_FAILURE_RATE" not in env
    assert "MOCK_LATENCY_MS" not in env
    server_args = spawn.call_args_list[1].args[0]
    assert server_args[server_args.index("--port") + 1] == "18235"
    assert os.environ["MOCK_FAILURE_RATE"] == "0"
    assert os.environ["MOCK_LATENCY_MS"] == "0"
    assert submit.call_args.args[1] == "http://127.0.0.1:18235"
    for process in processes:
        process.terminate.assert_called_once()


def test_sample_server_uses_isolated_database_and_fixed_clock(monkeypatch, tmp_path):
    database = tmp_path / "sample.sqlite3"
    monkeypatch.setattr("sys.argv", [
        "sample_server", "--database", str(database), "--stock-port", "18234",
        "--port", "18235", "--run-id", "test-run"
    ])
    run = Mock()
    monkeypatch.setattr(sample_server.uvicorn, "run", run)
    sample_server.main()
    app = run.call_args.args[0]
    settings = app.state.service.settings
    assert settings.database_path == database
    assert settings.stock_url == "http://127.0.0.1:18234"
    assert settings.now().isoformat() == "2026-10-12T09:30:00-05:00"
    assert run.call_args.kwargs == {"host": "127.0.0.1", "port": 18235}
    ready = next(route for route in app.routes if getattr(route, "path", "") == "/_sample-ready")
    assert ready.endpoint() == {"run_id": "test-run"}


def test_real_local_services_with_synthetic_drafts(tmp_path, synthetic_drafts):
    for draft in synthetic_drafts:
        draft["lines"][0]["part_number"] = "RL104165"
    stock_port = sample_runner.free_port()
    service_port = sample_runner.free_port()
    while service_port == stock_port:
        service_port = sample_runner.free_port()
    env = os.environ.copy()
    env.update(PORT=str(stock_port), MOCK_FAILURE_RATE="0", MOCK_LATENCY_MS="0")
    with ExitStack() as cleanup, httpx.Client(trust_env=False) as client:
        mock = subprocess.Popen(
            [sys.executable, "-u", str(ROOT / "data-pack_platform" / "mock_stock_api.py")],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        cleanup.callback(sample_runner.stop_process, mock)
        sample_runner.wait_ready(client, mock, f"http://127.0.0.1:{stock_port}/v1/health")
        service = subprocess.Popen(
            [sys.executable, "-m", "quote_service.sample_server",
             "--database", str(tmp_path / "synthetic.sqlite3"),
             "--stock-port", str(stock_port), "--port", str(service_port),
             "--run-id", "synthetic-test"],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        cleanup.callback(sample_runner.stop_process, service)
        url = f"http://127.0.0.1:{service_port}"
        sample_runner.wait_ready(client, service, f"{url}/_sample-ready", run_id="synthetic-test")
        results = sample_runner.process_drafts(client, url, synthetic_drafts)
    assert [item.draft_id for item in results] == ["TEST-1", "TEST-2"]
    assert results[0].status == "specialist_only"
    assert results[1].duplicate_of == "TEST-1"
