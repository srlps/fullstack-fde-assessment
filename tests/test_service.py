import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import quote_service.config as config_module
from quote_service.config import ROOT, Settings, load_policy, load_settings
from quote_service.main import create_app
from quote_service.models import Draft
from quote_service.reporting import ReportingData
from quote_service.service import QuoteService
from quote_service.stock import StockClient


@pytest.fixture
def drafts():
    return json.loads((ROOT / "data-pack_platform" / "draft_quotes.json").read_text())["drafts"]


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_path=tmp_path / "test.sqlite3",
        fixed_time="2026-10-12T09:30:00-05:00",
        stock_backoff_seconds=0,
    )


@pytest.fixture
def stock_data():
    return json.loads((ROOT / "data-pack_platform" / "stock_fixture.json").read_text())


@pytest.fixture
def service(settings, stock_data):
    def handler(request):
        part = request.url.path.rsplit("/", 1)[-1]
        if part not in stock_data:
            return httpx.Response(404)
        return httpx.Response(200, json=stock_data[part])

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return QuoteService(settings, StockClient(settings, client, sleep=lambda _: None))


@pytest.fixture
def api(service):
    with TestClient(create_app(service=service)) as client:
        yield client


def create(api, draft, actor="extractor"):
    return api.post("/quotes", json=draft, headers={"X-User-ID": actor})


def action(api, draft_id, name, actor):
    return api.post(f"/quotes/{draft_id}/{name}", headers={"X-User-ID": actor})


@pytest.mark.parametrize(
    ("net", "discount", "customer", "expected"),
    [
        ("24999.99", "15", "C1002", None),
        ("24999.99", "15.0001", "C1002", "U01"),
        ("25000", "0", "C1002", "U01"),
        ("1", "25", "C1007", "U04"),
        ("25000", "25.0001", "C1007", "U05"),
    ],
)
def test_approval_tiers_and_backup(settings, net, discount, customer, expected):
    reporting = ReportingData(settings.reporting_path)
    assert reporting.route(customer, Decimal(net), Decimal(discount),
                           settings.now().date(), load_policy(settings.approval_policy_path)) == expected


def test_policy_is_configurable_without_python_changes(settings, tmp_path):
    data = json.loads(settings.approval_policy_path.read_text())
    data["tiers"][1]["any"][0]["value"] = 10
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(data))
    reporting = ReportingData(settings.reporting_path)
    assert reporting.route("C1002", Decimal("1"), Decimal("12"),
                           settings.now().date(), load_policy(path)) == "U01"
    data["tiers"][1]["any"][0]["operatr"] = "gt"
    path.write_text(json.dumps(data))
    with pytest.raises(ValidationError):
        load_policy(path)


def test_contract_price_is_used_for_net_and_effective_discount(api, drafts):
    draft = deepcopy(drafts[2])
    draft["lines"] = draft["lines"][:1]
    quote = create(api, draft).json()
    assert quote["net_total"] == 89.20
    assert quote["effective_discount_pct"] == 33.69
    assert quote["approver_id"] == "U05"


def test_creation_and_specialist_workflow(api, drafts):
    response = create(api, drafts[0])
    assert response.status_code == 201
    quote = response.json()
    assert quote["status"] == "specialist_only"
    assert quote["net_total"] is not None
    draft_id = quote["draft_id"]
    assert action(api, draft_id, "approve", "S01").status_code == 409
    assert action(api, draft_id, "review", "U01").status_code == 403
    assert action(api, draft_id, "review", "S01").json()["workflow_status"] == "pending_specialist_final"
    assert action(api, draft_id, "approve", "S01").json()["workflow_status"] == "approved"
    assert action(api, draft_id, "approve", "S01").status_code == 409
    history = api.get(f"/quotes/{draft_id}/audit").json()
    assert [entry["action"] for entry in history] == ["create", "review", "approve"]
    assert history[1]["before"]["workflow_status"] == "pending_specialist_review"
    assert history[1]["after"]["workflow_status"] == "pending_specialist_final"
    assert api.get("/quotes").json()[0]["draft_id"] == draft_id
    assert api.get(f"/quotes/{draft_id}").json()["workflow_status"] == "approved"


def test_routed_workflow_and_access(api, drafts):
    quote = create(api, drafts[1]).json()
    assert quote["status"] == "approver_required"
    assert quote["approver_id"] == "U01"
    draft_id = quote["draft_id"]
    assert action(api, draft_id, "review", "S02").json()["workflow_status"] == "pending_manager"
    assert action(api, draft_id, "approve", "S02").status_code == 403
    assert action(api, draft_id, "approve", "U02").status_code == 403
    assert action(api, draft_id, "approve", "U01").json()["workflow_status"] == "pending_specialist_final"
    assert action(api, draft_id, "approve", "U01").status_code == 403
    assert action(api, draft_id, "approve", "S01").json()["workflow_status"] == "approved"


def test_edit_quote_stub_does_not_change_quote_or_audit(api, drafts):
    quote = create(api, drafts[0]).json()
    draft_id = quote["draft_id"]
    before_audit = api.get(f"/quotes/{draft_id}/audit").json()
    response = api.patch(f"/quotes/{draft_id}", json={"proposed_discount_pct": 20})
    assert response.status_code == 501
    assert response.json() == {"detail": "Quote editing is not implemented"}
    assert api.get(f"/quotes/{draft_id}").json() == quote
    assert api.get(f"/quotes/{draft_id}/audit").json() == before_audit
    assert api.patch("/quotes/unknown").status_code == 501
    assert "501" in api.get("/openapi.json").json()["paths"]["/quotes/{draft_id}"]["patch"]["responses"]


@pytest.mark.parametrize("stage", ["review", "manager", "final"])
def test_rejection(api, drafts, stage):
    quote = create(api, drafts[1]).json()
    draft_id = quote["draft_id"]
    actor = "S01"
    if stage != "review":
        action(api, draft_id, "review", "S01")
        actor = "U01"
    if stage == "final":
        action(api, draft_id, "approve", "U01")
        actor = "S01"
    assert action(api, draft_id, "reject", actor).json()["workflow_status"] == "rejected"


def test_duplicate_and_duplicate_id(api, drafts):
    assert create(api, drafts[1]).status_code == 201
    duplicate = create(api, drafts[9]).json()
    assert duplicate["status"] == "duplicate"
    assert duplicate["duplicate_of"] == drafts[1]["draft_id"]
    assert action(api, duplicate["draft_id"], "review", "S01").status_code == 409
    assert create(api, drafts[1]).status_code == 409
    assert len(api.get("/quotes").json()) == 2


def test_duplicate_window(service, drafts):
    first = Draft.model_validate(drafts[1])
    service.create(first, "extractor")
    service.settings.fixed_time += timedelta(hours=24, seconds=1)
    other = first.model_copy(update={"draft_id": "NEW"})
    assert service.create(other, "extractor")["duplicate_of"] is None


def test_flags_expired_contract_missing_stock_and_low_confidence(api, drafts):
    expired = create(api, drafts[6]).json()
    assert any("contract price expired" in flag["reason"] for flag in expired["specialist_review_flags"])
    low = create(api, drafts[4]).json()
    assert any(flag["line"] == 3 and "confidence" in flag["reason"] for flag in low["specialist_review_flags"])
    stale = create(api, drafts[3]).json()
    assert any("stock reading is stale" in flag["reason"] for flag in stale["specialist_review_flags"])
    absent = create(api, drafts[2]).json()
    assert any("not found" in flag["reason"] for flag in absent["specialist_review_flags"])
    out = create(api, drafts[7]).json()
    assert any("out of stock" in flag["reason"] for flag in out["specialist_review_flags"])


def test_stale_reporting_and_unavailable_pricing(api, drafts, service):
    service.reporting.exported_at -= timedelta(hours=5)
    draft = deepcopy(drafts[0])
    draft["lines"][0]["part_number"] = "UNKNOWN"
    quote = create(api, draft).json()
    assert quote["workflow_status"] == "pricing_unavailable"
    assert quote["net_total"] is None
    reasons = [flag["reason"] for flag in quote["specialist_review_flags"]]
    assert "reporting data is stale" in reasons
    assert "list pricing unavailable" in reasons
    assert action(api, quote["draft_id"], "review", "S01").status_code == 409


def test_unknown_customer_and_validation(api, drafts):
    draft = deepcopy(drafts[0])
    draft["customer_id"] = "UNKNOWN"
    assert create(api, draft).json()["net_total"] is None
    draft["draft_id"] = "ANOTHER"
    draft["lines"][0]["quantity"] = -1
    assert create(api, draft).status_code == 422
    assert api.post("/quotes", json=draft).status_code == 422
    assert api.get("/quotes/MISSING").status_code == 404
    assert api.get("/quotes/MISSING/audit").status_code == 404
    assert action(api, "MISSING", "review", "S01").status_code == 404


def test_mismatched_unit_cannot_be_priced(api, drafts):
    draft = deepcopy(drafts[0])
    draft["lines"][0]["unit"] = "BOX"
    quote = create(api, draft).json()
    assert quote["net_total"] is None
    assert any("unit does not match" in flag["reason"] for flag in quote["specialist_review_flags"])


def test_retry_and_exhaustion(settings):
    calls = []

    def fail(request):
        calls.append(request)
        return httpx.Response(503)

    sleeps = []
    stock = StockClient(settings, httpx.Client(transport=httpx.MockTransport(fail)), sleep=sleeps.append)
    assert stock.fetch("RL104165") == (None, "stock unavailable after retries")
    assert len(calls) == 3
    assert len(sleeps) == 2


def test_retry_then_success(settings, stock_data):
    calls = []

    def flaky(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError("unavailable", request=request)
        return httpx.Response(200, json=stock_data["RL104165"])

    stock = StockClient(settings, httpx.Client(transport=httpx.MockTransport(flaky)), sleep=lambda _: None)
    assert stock.fetch("RL104165")[0].part_number == "RL104165"
    assert len(calls) == 2


def test_stock_down_still_creates_quote_with_review_flags(settings, drafts):
    calls = []

    def fail(request):
        calls.append(request)
        return httpx.Response(503)

    stock = StockClient(settings, httpx.Client(transport=httpx.MockTransport(fail)), sleep=lambda _: None)
    service = QuoteService(settings, stock)
    quote = service.create(Draft.model_validate(drafts[0]), "extractor")
    assert quote["workflow_status"] == "pending_specialist_review"
    assert all(flag["reason"] == "stock unavailable after retries"
               for flag in quote["specialist_review_flags"])
    assert len(calls) == len(drafts[0]["lines"]) * settings.stock_attempts


def test_missing_approver_returns_error_without_persisting(api, drafts, service):
    del service.reporting.approvers["U01"]
    response = create(api, drafts[1])
    assert response.status_code == 503
    assert "routing unavailable" in response.json()["detail"].lower()
    assert api.get("/quotes").json() == []


def test_unexpected_stock_client_error_is_explicit(settings, drafts):
    transport = httpx.MockTransport(lambda request: httpx.Response(400))
    stock = StockClient(settings, httpx.Client(transport=transport), sleep=lambda _: None)
    with TestClient(create_app(service=QuoteService(settings, stock))) as api:
        response = create(api, drafts[0])
        assert response.status_code == 502
        assert "HTTP 400" in response.json()["detail"]
        assert api.get("/quotes").json() == []


def test_clock_configuration_and_rules_validation(settings):
    assert settings.now().isoformat() == "2026-10-12T09:30:00-05:00"
    settings.fixed_time = None
    assert abs((settings.now().astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()) < 5
    with pytest.raises(ValidationError):
        Settings(fixed_time="2026-10-12T09:30:00")
    with pytest.raises(ValidationError):
        Settings(rules={"low_confidence": 2})
    with pytest.raises(ValidationError):
        Settings(database_path=ROOT / "data-pack_platform" / "unwanted.sqlite3")
    with pytest.raises(ValidationError):
        Settings(database_path=settings.reporting_path / "unwanted.sqlite3")
    assert load_settings().stock_attempts >= 1


@pytest.fixture(params=["fixed", "system"])
def controlled_clock(request, settings, monkeypatch):
    class SystemClock(datetime):
        current = datetime.fromisoformat("2026-10-12T09:30:00-05:00")

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz is not None else cls.current

    if request.param == "system":
        settings.fixed_time = None
        monkeypatch.setattr(config_module, "datetime", SystemClock)

    def set_time(value):
        instant = datetime.fromisoformat(value)
        if request.param == "fixed":
            settings.fixed_time = instant
        else:
            SystemClock.current = instant

    return set_time


def test_default_assessment_clock():
    assert Settings().now().isoformat() == "2026-10-12T09:30:00-05:00"
    assert load_settings().now().isoformat() == "2026-10-12T09:30:00-05:00"
    assert Settings(fixed_time=None).fixed_time is None


@pytest.mark.parametrize(
    ("timestamp", "expected_total", "expired"),
    [
        ("2025-12-31T12:00:00-06:00", 104.93, False),
        ("2026-01-01T00:00:00-06:00", 89.20, False),
        ("2026-12-31T23:59:59-06:00", 89.20, False),
        ("2027-01-01T00:00:00-06:00", 104.93, True),
    ],
)
def test_clock_controls_contract_validity(controlled_clock, service, drafts, timestamp, expected_total, expired):
    controlled_clock(timestamp)
    draft = deepcopy(drafts[2])
    draft["lines"] = draft["lines"][:1]
    quote = service.create(Draft.model_validate(draft), "extractor")
    assert quote["net_total"] == expected_total
    assert any(flag["reason"] == "contract price expired"
               for flag in quote["specialist_review_flags"]) is expired


def test_clock_controls_freshness_boundaries(controlled_clock, service, drafts, stock_data):
    baseline = datetime.fromisoformat("2026-10-12T09:30:00-05:00")
    service.reporting.exported_at = baseline - timedelta(hours=36)
    stock_data["RL104165"]["as_of"] = (baseline - timedelta(hours=24)).isoformat()
    draft = deepcopy(drafts[0])
    draft["lines"] = draft["lines"][:1]

    controlled_clock(baseline.isoformat())
    fresh = service.create(Draft.model_validate(draft), "extractor")
    assert not any("stale" in flag["reason"] for flag in fresh["specialist_review_flags"])

    controlled_clock((baseline + timedelta(microseconds=1)).isoformat())
    draft.update(draft_id="STALE", rfq_id="STALE")
    stale = service.create(Draft.model_validate(draft), "extractor")
    reasons = {flag["reason"] for flag in stale["specialist_review_flags"]}
    assert {"reporting data is stale", "stock reading is stale"} <= reasons


@pytest.mark.parametrize(
    ("timestamp", "approver"),
    [
        ("2026-10-11T23:59:59-05:00", "U02"),
        ("2026-10-12T00:00:00-05:00", "U04"),
        ("2026-10-16T23:59:59-05:00", "U04"),
        ("2026-10-17T00:00:00-05:00", "U02"),
    ],
)
def test_clock_controls_backup_availability(controlled_clock, service, drafts, timestamp, approver):
    controlled_clock(timestamp)
    draft = deepcopy(drafts[1])
    draft["customer_id"] = "C1007"
    quote = service.create(Draft.model_validate(draft), "extractor")
    assert quote["approver_id"] == approver


@pytest.mark.parametrize(
    ("first_time", "boundary_time"),
    [
        ("2026-11-01T01:30:00-05:00", "2026-11-02T00:30:00-06:00"),
        ("2026-03-08T01:30:00-06:00", "2026-03-09T02:30:00-05:00"),
    ],
)
def test_clock_controls_duplicate_window_across_dst(
    controlled_clock, service, drafts, first_time, boundary_time
):
    draft = Draft.model_validate(drafts[1])
    controlled_clock(first_time)
    service.create(draft, "extractor")
    controlled_clock(boundary_time)
    duplicate = service.create(draft.model_copy(update={"draft_id": "AT-BOUNDARY"}), "extractor")
    assert duplicate["duplicate_of"] == draft.draft_id
    after_boundary = datetime.fromisoformat(boundary_time) + timedelta(seconds=1)
    controlled_clock(after_boundary.isoformat())
    quote = service.create(draft.model_copy(update={"draft_id": "AFTER-BOUNDARY"}), "extractor")
    assert quote["duplicate_of"] is None


def test_real_mock_api_processes_all_sample_drafts(settings, drafts):
    import os
    import socket
    import subprocess
    import sys
    import time

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = os.environ.copy()
    env.update(PORT=str(port), MOCK_FAILURE_RATE="0", MOCK_LATENCY_MS="0")
    process = subprocess.Popen(
        [sys.executable, str(ROOT / "data-pack_platform" / "mock_stock_api.py")],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    try:
        settings.stock_url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 10
        while True:
            if process.poll() is not None:
                raise RuntimeError(f"Mock API exited: {process.stderr.read().decode()}")
            try:
                response = httpx.get(f"{settings.stock_url}/v1/health", timeout=0.5)
                response.raise_for_status()
                break
            except httpx.RequestError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Mock API did not become ready")
                time.sleep(0.05)

        with TestClient(create_app(settings=settings)) as api:
            results = [create(api, draft) for draft in drafts]
        assert all(result.status_code == 201 for result in results)
        quotes = [result.json() for result in results]
        assert [quote["draft_id"] for quote in quotes] == [draft["draft_id"] for draft in drafts]
        assert quotes[9]["duplicate_of"] == drafts[1]["draft_id"]
        assert {quote["status"] for quote in quotes} == {
            "specialist_only", "approver_required", "duplicate"
        }
        assert any(quote["approver_id"] == "U05" for quote in quotes)
    finally:
        process.terminate()
        process.wait(timeout=10)
        if process.stderr:
            process.stderr.close()
