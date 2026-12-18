import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

ROOT = Path(__file__).resolve().parent.parent


class ConfigModel(BaseModel):
    """Reject unknown configuration keys rather than silently ignoring them."""

    model_config = ConfigDict(extra="forbid")


class Rules(ConfigModel):
    """Confidence and data-freshness thresholds used during quote review."""

    low_confidence: Decimal = Decimal("0.85")
    stock_max_age_hours: int = 24
    reporting_max_age_hours: int = 36

    @model_validator(mode="after")
    def validate_thresholds(self):
        """Reject invalid confidence and freshness thresholds."""
        if not 0 <= self.low_confidence <= 1:
            raise ValueError("Invalid confidence threshold")
        if self.stock_max_age_hours <= 0 or self.reporting_max_age_hours <= 0:
            raise ValueError("Freshness thresholds must be positive")
        return self


class Condition(ConfigModel):
    """A comparison against an unrounded net total or effective discount."""

    field: Literal["effective_discount_pct", "net_total"]
    operator: Literal["gt", "gte", "lt", "lte", "eq"]
    value: Decimal = Field(allow_inf_nan=False)


class ApproverRule(ConfigModel):
    """Role and region used to select an additional approver."""

    role: str = Field(min_length=1)
    region: str = Field(min_length=1)


class Tier(ConfigModel):
    """An ordered tier matching any of its conditions."""

    name: str = Field(min_length=1)
    any: list[Condition] = Field(min_length=1)
    approver: ApproverRule


class ApprovalPolicy(ConfigModel):
    """Ordered approval tiers; the first matching tier wins."""

    tiers: list[Tier] = Field(min_length=1)


def load_policy(path: Path) -> ApprovalPolicy:
    """Load and validate a policy JSON file, propagating file and validation errors."""
    with path.open(encoding="utf-8") as file:
        return ApprovalPolicy.model_validate(json.load(file))


class Settings(ConfigModel):
    """Service paths, stock retry settings, business clock, and review thresholds."""

    database_path: Path = ROOT / "quotes.sqlite3"
    reporting_path: Path = ROOT / "data-pack_platform" / "reporting_db"
    stock_url: str = "http://127.0.0.1:8080"
    stock_timeout_seconds: float = Field(default=2, gt=0)
    stock_attempts: int = Field(default=3, ge=1)
    stock_backoff_seconds: float = Field(default=0.25, ge=0)
    fixed_time: datetime | None = datetime.fromisoformat("2026-10-12T09:30:00-05:00")
    business_timezone: str = "America/Chicago"
    approval_policy_path: Path = ROOT / "approval_rules.json"
    rules: Rules = Field(default_factory=Rules)

    @model_validator(mode="after")
    def validate_clock(self):
        """Validate timezone, fixed timestamp, and separation from read-only data."""
        ZoneInfo(self.business_timezone)
        if self.fixed_time is not None and self.fixed_time.utcoffset() is None:
            raise ValueError("fixed_time must include a UTC offset")
        if self.database_path.resolve().is_relative_to((ROOT / "data-pack_platform").resolve()):
            raise ValueError("The quote database cannot be stored in the read-only data pack")
        if self.database_path.resolve().is_relative_to(self.reporting_path.resolve()):
            raise ValueError("The quote database cannot be stored in the reporting export")
        return self

    def now(self) -> datetime:
        """Return fixed or current time in the configured business timezone."""
        return (self.fixed_time or datetime.now().astimezone()).astimezone(
            ZoneInfo(self.business_timezone)
        )


def load_settings(path: Path = ROOT / "settings.json") -> Settings:
    """Load and validate service settings from JSON."""
    with path.open(encoding="utf-8") as file:
        return Settings.model_validate(json.load(file))
"""Validated service settings and declarative approval-policy models."""

