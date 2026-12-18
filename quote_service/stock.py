import time
from datetime import datetime, timedelta
from typing import Callable

import httpx
from pydantic import BaseModel, ValidationError, field_validator

from quote_service.config import Settings
from quote_service.models import Draft


class StockItem(BaseModel):
    """Validated stock snapshot for one part across warehouses."""

    part_number: str
    warehouses: dict[str, int]
    as_of: datetime

    @field_validator("as_of")
    @classmethod
    def aware_timestamp(cls, value: datetime) -> datetime:
        """Require a stock timestamp with a UTC offset."""
        if value.utcoffset() is None:
            raise ValueError("Stock timestamp must include a UTC offset")
        return value

    @field_validator("warehouses")
    @classmethod
    def valid_warehouses(cls, value: dict[str, int]) -> dict[str, int]:
        """Require at least one warehouse and nonnegative quantities."""
        if not value or any(quantity < 0 for quantity in value.values()):
            raise ValueError("Invalid warehouse quantities")
        return value


class StockClient:
    """Read stock with bounded retries and produce specialist review flags."""

    def __init__(self, settings: Settings, client: httpx.Client | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.settings = settings
        self.client = client or httpx.Client(timeout=settings.stock_timeout_seconds)
        self.sleep = sleep

    def check(self, draft: Draft, now: datetime) -> list[dict]:
        """Check each draft line and return missing, unavailable, or stale flags."""
        flags = []
        for line in draft.lines:
            item, reason = self.fetch(line.part_number)
            if reason:
                flags.append({"line": line.line, "reason": reason})
            elif item is not None:
                if not any(item.warehouses.values()):
                    flags.append({"line": line.line, "reason": "out of stock in all warehouses"})
                if now - item.as_of > timedelta(hours=self.settings.rules.stock_max_age_hours):
                    flags.append({"line": line.line, "reason": "stock reading is stale"})
        return flags

    def fetch(self, part_number: str) -> tuple[StockItem | None, str | None]:
        """Return an item or review reason; propagate non-retryable HTTP errors."""
        for attempt in range(self.settings.stock_attempts):
            try:
                response = self.client.get(
                    f"{self.settings.stock_url.rstrip('/')}/v1/stock/{part_number}",
                    timeout=self.settings.stock_timeout_seconds,
                )
                if response.status_code == 404:
                    return None, "part not found in stock API"
                if response.status_code >= 500 or response.status_code == 429:
                    response.raise_for_status()
                response.raise_for_status()
                item = StockItem.model_validate(response.json())
                if item.part_number != part_number:
                    raise ValueError("Stock response part number mismatch")
                return item, None
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code < 500 and exc.response.status_code != 429:
                    raise
            except (httpx.RequestError, ValidationError, ValueError):
                pass
            if attempt + 1 < self.settings.stock_attempts:
                self.sleep(self.settings.stock_backoff_seconds * (2 ** attempt))
        return None, "stock unavailable after retries"
"""Stock API access and freshness checks."""

