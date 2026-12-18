import json
import sqlite3
from contextlib import contextmanager
from datetime import timedelta, timezone
from decimal import Decimal
from collections.abc import Iterator
from quote_service.config import Settings, load_policy
from quote_service.models import Draft
from quote_service.reporting import ReportingData
from quote_service.stock import StockClient


class ServiceError(Exception):
    """A workflow failure with the HTTP status and message to return."""

    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def line_signature(draft: Draft) -> str:
    """Canonicalize part, quantity, and unit multisets for duplicate detection."""
    lines = sorted(
        (line.part_number, str(line.quantity.normalize()), line.unit)
        for line in draft.lines
    )
    return json.dumps(lines, separators=(",", ":"))


class QuoteService:
    """Process drafts and persist quote state and audit events in SQLite."""

    def __init__(self, settings: Settings, stock: StockClient | None = None):
        self.settings = settings
        self.reporting = ReportingData(settings.reporting_path)
        self.policy = load_policy(settings.approval_policy_path)
        self.stock = stock or StockClient(settings)
        self.initialize()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Yield a transactional connection and close it after commit or rollback."""
        connection = sqlite3.connect(self.settings.database_path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        """Create quote and audit tables and the duplicate lookup index if absent."""
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS quotes (
                    draft_id TEXT PRIMARY KEY,
                    rfq_id TEXT NOT NULL,
                    signature TEXT NOT NULL,
                    received_at REAL NOT NULL,
                    draft_json TEXT NOT NULL,
                    quote_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS quote_duplicate_lookup
                    ON quotes (rfq_id, signature, received_at);
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    draft_id TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    before_json TEXT,
                    after_json TEXT NOT NULL
                );
            """)

    def audit(self, db: sqlite3.Connection, draft_id: str, actor: str, action: str,
              before: dict | None, after: dict) -> None:
        """Append a state-change snapshot using the caller's transaction."""
        db.execute(
            "INSERT INTO audit (draft_id, actor, action, timestamp, before_json, after_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (draft_id, actor, action, self.settings.now().isoformat(),
             json.dumps(before) if before is not None else None, json.dumps(after)),
        )

    def create(self, draft: Draft, actor: str) -> dict:
        """Price and route a draft, or record it as a duplicate, atomically.

        Raise ServiceError for a reused draft ID or unavailable routing.
        """
        now = self.settings.now()
        signature = line_signature(draft)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM quotes WHERE draft_id = ?", (draft.draft_id,)).fetchone():
                raise ServiceError(409, "Draft ID already exists")
            duplicate = db.execute(
                "SELECT draft_id FROM quotes WHERE rfq_id = ? AND signature = ? "
                "AND received_at BETWEEN ? AND ? "
                "AND json_extract(quote_json, '$.status') != 'duplicate' "
                "ORDER BY received_at, rowid LIMIT 1",
                (draft.rfq_id, signature,
                 (now.astimezone(timezone.utc) - timedelta(hours=24)).timestamp(), now.timestamp()),
            ).fetchone()
            if duplicate:
                quote = {
                    "draft_id": draft.draft_id, "status": "duplicate",
                    "workflow_status": "duplicate", "net_total": None,
                    "effective_discount_pct": None, "approver_id": None,
                    "specialist_review_flags": [], "duplicate_of": duplicate["draft_id"],
                }
            else:
                price, flags = self.reporting.price(draft, now, self.settings.rules)
                flags.extend(self.stock.check(draft, now))
                net = price.pop("_net_unrounded", None)
                discount = price.pop("_discount_unrounded", None)
                if net is None or discount is None:
                    approver = None
                    status, workflow = "pricing_unavailable", "pricing_unavailable"
                else:
                    try:
                        approver = self.reporting.route(
                            draft.customer_id, Decimal(net), Decimal(discount),
                            now.date(), self.policy,
                        )
                    except (KeyError, ValueError) as exc:
                        raise ServiceError(503, f"Approval routing unavailable: {exc}") from exc
                    status = "approver_required" if approver else "specialist_only"
                    workflow = "pending_specialist_review"
                quote = {
                    "draft_id": draft.draft_id, "status": status,
                    "workflow_status": workflow,
                    "net_total": float(price["net_total"]) if price["net_total"] is not None else None,
                    "effective_discount_pct": float(price["effective_discount_pct"])
                    if price["effective_discount_pct"] is not None else None,
                    "approver_id": approver, "specialist_review_flags": flags,
                    "duplicate_of": None,
                }
            db.execute(
                "INSERT INTO quotes VALUES (?, ?, ?, ?, ?, ?)",
                (draft.draft_id, draft.rfq_id, signature, now.timestamp(),
                 draft.model_dump_json(), json.dumps(quote)),
            )
            self.audit(db, draft.draft_id, actor, "create", None, quote)
            return quote

    def list_quotes(self) -> list[dict]:
        """Return all persisted quotes in insertion order."""
        with self.connect() as db:
            return [json.loads(row["quote_json"]) for row in
                    db.execute("SELECT quote_json FROM quotes ORDER BY rowid")]

    def get_quote(self, draft_id: str) -> dict:
        """Return a quote or raise ServiceError if its draft ID is unknown."""
        with self.connect() as db:
            row = db.execute("SELECT quote_json FROM quotes WHERE draft_id = ?", (draft_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "Quote not found")
        return json.loads(row["quote_json"])

    def history(self, draft_id: str) -> list[dict]:
        """Return a quote's audit snapshots in recorded order."""
        self.get_quote(draft_id)
        with self.connect() as db:
            rows = db.execute("SELECT * FROM audit WHERE draft_id = ? ORDER BY id", (draft_id,))
            return [{
                "id": row["id"], "draft_id": row["draft_id"], "actor": row["actor"],
                "action": row["action"], "timestamp": row["timestamp"],
                "before": json.loads(row["before_json"]) if row["before_json"] else None,
                "after": json.loads(row["after_json"]),
            } for row in rows]

    def transition(self, draft_id: str, actor: str, action: str) -> dict:
        """Authorize and atomically apply a review, approval, or rejection."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT quote_json FROM quotes WHERE draft_id = ?", (draft_id,)).fetchone()
            if row is None:
                raise ServiceError(404, "Quote not found")
            quote = json.loads(row["quote_json"])
            before = quote.copy()
            workflow = quote["workflow_status"]
            person = self.reporting.approvers.get(actor)
            specialist = bool(person and person["role"] == "quote_specialist")
            if workflow == "pending_manager":
                authorized = actor == quote["approver_id"]
            else:
                authorized = specialist
            if not authorized:
                raise ServiceError(403, "Actor is not authorized for this approval step")
            if action == "review" and workflow == "pending_specialist_review":
                quote["workflow_status"] = (
                    "pending_manager" if quote["approver_id"] else "pending_specialist_final"
                )
            elif action == "approve" and workflow == "pending_manager":
                quote["workflow_status"] = "pending_specialist_final"
            elif action == "approve" and workflow == "pending_specialist_final":
                quote["workflow_status"] = "approved"
            elif action == "reject" and workflow in (
                "pending_specialist_review", "pending_manager", "pending_specialist_final"
            ):
                quote["workflow_status"] = "rejected"
            else:
                raise ServiceError(409, "Action is invalid for the current quote status")
            db.execute("UPDATE quotes SET quote_json = ? WHERE draft_id = ?",
                       (json.dumps(quote), draft_id))
            self.audit(db, draft_id, actor, action, before, quote)
            return quote
"""SQLite-backed quote processing, approval workflow, and audit history."""

