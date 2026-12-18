from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, Field, model_validator


class DraftLine(BaseModel):
    """One extracted part, quantity, unit, and confidence value."""

    line: int = Field(gt=0)
    part_number: str = Field(min_length=1)
    description: str = ""
    quantity: Decimal = Field(gt=0, allow_inf_nan=False)
    unit: str = Field(min_length=1)
    extraction_confidence: Decimal = Field(ge=0, le=1, allow_inf_nan=False)


class Draft(BaseModel):
    """Draft quote submitted by the quote-generation service."""

    draft_id: str = Field(min_length=1)
    rfq_id: str = Field(min_length=1)
    customer_id: str = Field(min_length=1)
    created_at: datetime
    prepared_by: str = Field(min_length=1)
    proposed_discount_pct: Decimal = Field(ge=0, le=100, allow_inf_nan=False)
    lines: list[DraftLine] = Field(min_length=1)
    note: str | None = None

    @model_validator(mode="after")
    def validate_draft(self):
        """Require an offset-aware timestamp and unique line numbers."""
        if self.created_at.utcoffset() is None:
            raise ValueError("created_at must include a UTC offset")
        if len({line.line for line in self.lines}) != len(self.lines):
            raise ValueError("Line numbers must be unique")
        return self
"""Validated input models for quote drafts."""

