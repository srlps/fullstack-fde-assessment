"""Run the supplied drafts through isolated local services."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from quote_service.config import ROOT
from quote_service.models import Draft


class ReviewFlag(BaseModel):
    """A specialist review reason, optionally scoped to a line."""

    model_config = ConfigDict(extra="forbid")
    line: int | None
    reason: str


class RoutingResult(BaseModel):
    """The assessment's seven-field output record."""

    model_config = ConfigDict(extra="ignore")
    draft_id: str
    status: Literal["specialist_only", "approver_required", "duplicate"]
    net_total: Decimal | None = Field(allow_inf_nan=False)
    effective_discount_pct: Decimal | None = Field(allow_inf_nan=False)
    approver_id: str | None
    specialist_review_flags: list[ReviewFlag]
    duplicate_of: str | None

    @model_validator(mode="after")
    def validate_routing(self):
        """Reject contradictory or incomplete routing results."""
        if self.status == "duplicate":
            if (not self.duplicate_of or self.approver_id is not None
                    or self.net_total is not None or self.effective_discount_pct is not None):
                raise ValueError("A duplicate must reference its original and have no totals or approver")
        elif self.duplicate_of is not None or self.net_total is None or self.effective_discount_pct is None:
            raise ValueError("A non-duplicate must have totals and no duplicate reference")
        elif (self.status == "approver_required") != (self.approver_id is not None):
            raise ValueError("Approver does not match routing status")
        return self


def free_port() -> int:
    """Find an available localhost port; startup still handles binding failures."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_ready(client: httpx.Client, process: subprocess.Popen, url: str,
               timeout: float = 20, run_id: str | None = None) -> None:
    """Wait for a spawned service to answer, failing if it exits or times out."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Service exited with code {process.returncode} before readiness: {url}")
        try:
            response = client.get(url, timeout=1)
            if response.is_success and process.poll() is None:
                if run_id is None or response.json() == {"run_id": run_id}:
                    return
        except httpx.RequestError:
            pass
        except ValueError:
            pass
        time.sleep(0.1)
    raise TimeoutError(f"Service did not become ready: {url}")


def process_drafts(client: httpx.Client, url: str, drafts: list[dict]) -> list[RoutingResult]:
    """Submit drafts sequentially and validate every assessment output record."""
    results = []
    for raw in drafts:
        draft = Draft.model_validate(raw)
        try:
            response = client.post(
                f"{url}/quotes", json=draft.model_dump(mode="json"),
                headers={"X-User-ID": "sample-runner"},
                timeout=60,
            )
            response.raise_for_status()
            if response.status_code != 201:
                raise ValueError(f"Expected HTTP 201, got {response.status_code}")
            result = RoutingResult.model_validate(response.json())
        except (httpx.HTTPError, ValueError) as exc:
            raise RuntimeError(f"Failed to process draft {draft.draft_id}: {exc}") from exc
        if result.draft_id != draft.draft_id:
            raise RuntimeError(f"Received wrong draft ID for {draft.draft_id}")
        results.append(result)
    return results


def write_results(path: Path, results: list[RoutingResult]) -> None:
    """Atomically write output JSON, formatting numeric amounts to two decimals."""
    path.parent.mkdir(parents=True, exist_ok=True)
    blocks = []
    for result in results:
        fields = []
        for key, value in result.model_dump().items():
            if isinstance(value, Decimal):
                rendered = format(value, ".2f")
            else:
                rendered = json.dumps(value, ensure_ascii=False)
            fields.append(f"    {json.dumps(key)}: {rendered}")
        blocks.append("  {\n" + ",\n".join(fields) + "\n  }")
    content = "[\n" + ",\n".join(blocks) + "\n]\n"
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp"
        ) as file:
            temp_path = Path(file.name)
            file.write(content)
        os.replace(temp_path, path)
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()


def stop_process(process: subprocess.Popen) -> None:
    """Stop only a process started by this runner."""
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)


def main() -> None:
    """Process the ten supplied drafts and write their routing results."""
    source = ROOT / "data-pack_platform" / "draft_quotes.json"
    with source.open(encoding="utf-8") as file:
        drafts = json.load(file)["drafts"]
    if not isinstance(drafts, list) or len(drafts) != 10:
        raise ValueError("The sample file must contain exactly 10 drafts")
    for draft in drafts:
        Draft.model_validate(draft)

    output_dir = ROOT / "outputs"
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix="sample-run-", suffix=".sqlite3", dir=output_dir, delete=False) as file:
        database = Path(file.name)
    print(f"Sample database: {database}", flush=True)
    stock_port = free_port()
    service_port = free_port()
    while service_port == stock_port:
        service_port = free_port()
    run_id = uuid.uuid4().hex
    env = os.environ.copy()
    env["PORT"] = str(stock_port)
    env.pop("MOCK_FAILURE_RATE", None)
    env.pop("MOCK_LATENCY_MS", None)
    with ExitStack() as cleanup:
        mock = subprocess.Popen(
            [sys.executable, "-u", str(ROOT / "data-pack_platform" / "mock_stock_api.py")],
            cwd=ROOT, env=env,
        )
        cleanup.callback(stop_process, mock)
        with httpx.Client(trust_env=False) as client:
            wait_ready(client, mock, f"http://127.0.0.1:{stock_port}/v1/health")
            service = subprocess.Popen(
                [sys.executable, "-m", "quote_service.sample_server",
                 "--database", str(database), "--stock-port", str(stock_port),
                 "--port", str(service_port), "--run-id", run_id],
                cwd=ROOT,
            )
            cleanup.callback(stop_process, service)
            service_url = f"http://127.0.0.1:{service_port}"
            wait_ready(client, service, f"{service_url}/_sample-ready", run_id=run_id)
            results = process_drafts(client, service_url, drafts)
        write_results(output_dir / "routing_results.json", results)
        print(f"Wrote {len(results)} routing results to {output_dir / 'routing_results.json'}")


if __name__ == "__main__":
    main()
