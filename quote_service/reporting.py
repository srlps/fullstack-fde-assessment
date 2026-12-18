import csv
import json
import operator
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from quote_service.config import ApprovalPolicy, Rules
from quote_service.models import Draft


class ReportingData:
    """Load product, customer, pricing, and approver records from CSV exports."""

    def __init__(self, path: Path):
        def rows(name: str) -> list[dict[str, str]]:
            with (path / name).open(encoding="utf-8-sig", newline="") as file:
                return list(csv.DictReader(file))

        self.products = {row["part_number"]: row for row in rows("products.csv")}
        self.customers = {row["customer_id"]: row for row in rows("customers.csv")}
        self.contracts = rows("contract_prices.csv")
        self.approvers = {row["approver_id"]: row for row in rows("approvers.csv")}
        with (path / "export_metadata.json").open(encoding="utf-8") as file:
            self.exported_at = datetime.fromisoformat(json.load(file)["exported_at"])
        if self.exported_at.utcoffset() is None:
            raise ValueError("Reporting export timestamp must include a UTC offset")

    def price(self, draft: Draft, now: datetime, rules: Rules) -> tuple[dict, list[dict]]:
        """Return quote totals and review flags for the draft at the given time."""
        flags = [
            {"line": line.line, "reason": f"extraction confidence {line.extraction_confidence}"}
            for line in draft.lines if line.extraction_confidence < rules.low_confidence
        ]
        if now - self.exported_at > timedelta(hours=rules.reporting_max_age_hours):
            flags.append({"line": None, "reason": "reporting data is stale"})
        if draft.customer_id not in self.customers:
            flags.append({"line": None, "reason": "customer pricing unavailable"})
            return {"net_total": None, "effective_discount_pct": None}, flags

        list_total = Decimal(0)
        net_total = Decimal(0)
        missing = False
        for line in draft.lines:
            product = self.products.get(line.part_number)
            if not product or not product["list_price"]:
                flags.append({"line": line.line, "reason": "list pricing unavailable"})
                missing = True
                continue
            if product["unit"] != line.unit:
                flags.append({"line": line.line, "reason": "unit does not match product pricing"})
                missing = True
                continue
            list_price = Decimal(product["list_price"])
            if list_price <= 0:
                flags.append({"line": line.line, "reason": "invalid list price"})
                missing = True
                continue
            matches = [
                contract for contract in self.contracts
                if contract["customer_id"] == draft.customer_id
                and contract["part_number"] == line.part_number
            ]
            valid = [contract for contract in matches if
                     date.fromisoformat(contract["valid_from"]) <= now.date()
                     <= date.fromisoformat(contract["valid_to"])]
            if len(valid) > 1:
                flags.append({"line": line.line, "reason": "ambiguous contract pricing"})
                missing = True
                continue
            if valid:
                unit_price = Decimal(valid[0]["contract_price"])
                if unit_price < 0:
                    flags.append({"line": line.line, "reason": "invalid contract price"})
                    missing = True
                    continue
            else:
                unit_price = list_price
                if any(date.fromisoformat(row["valid_to"]) < now.date() for row in matches):
                    flags.append({"line": line.line, "reason": "contract price expired"})
            list_total += list_price * line.quantity
            net_total += unit_price * line.quantity * (Decimal(1) - draft.proposed_discount_pct / 100)

        if missing or list_total == 0:
            return {"net_total": None, "effective_discount_pct": None}, flags
        return {
            "net_total": str(net_total.quantize(Decimal("0.01"))),
            "effective_discount_pct": str(((1 - net_total / list_total) * 100).quantize(Decimal("0.01"))),
            "_net_unrounded": str(net_total),
            "_discount_unrounded": str((1 - net_total / list_total) * 100),
        }, flags

    def route(self, customer_id: str, net: Decimal, discount: Decimal,
              today: date, policy: ApprovalPolicy) -> str | None:
        """Resolve the matching tier and available backup, or None for specialist-only.

        Raise ValueError when no unique approver or valid backup can be resolved.
        """
        values = {"net_total": net, "effective_discount_pct": discount}
        comparisons = {
            "gt": operator.gt, "gte": operator.ge, "lt": operator.lt,
            "lte": operator.le, "eq": operator.eq,
        }
        selected = next((
            tier for tier in policy.tiers
            if any(comparisons[condition.operator](values[condition.field], condition.value)
                   for condition in tier.any)
        ), None)
        if selected is None:
            return None
        region = (self.customers[customer_id]["region"]
                  if selected.approver.region == "$customer" else selected.approver.region)
        matching = [
            person["approver_id"] for person in self.approvers.values()
            if person["role"] == selected.approver.role and person["region"] == region
        ]
        if len(matching) != 1:
            raise ValueError(f"Expected one {selected.approver.role} approver for {region}")
        approver_id = matching[0]
        visited = set()
        while approver_id:
            if approver_id in visited or approver_id not in self.approvers:
                raise ValueError("Invalid or cyclic approver backup chain")
            visited.add(approver_id)
            person = self.approvers[approver_id]
            start, end = person["out_of_office_from"], person["out_of_office_to"]
            if not start and not end:
                return approver_id
            if not start or not end:
                raise ValueError(f"Incomplete out-of-office dates for {approver_id}")
            if not date.fromisoformat(start) <= today <= date.fromisoformat(end):
                return approver_id
            approver_id = person["backup_approver_id"]
        raise ValueError("No available backup approver")
"""Read-only reporting data, pricing, and approval routing."""

