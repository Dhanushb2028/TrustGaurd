"""Tenant (institution) model, plan tiers and per-tenant settings."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class PlanTier(StrEnum):
    STARTER = "starter"
    GROWTH = "growth"
    PRO = "pro"


@dataclass(frozen=True)
class PlanLimits:
    monthly_price_usd: int
    max_members: int
    max_autonomy_level: int


# Build prompt section 14.6. The autonomy cap is also a CHECK constraint on the tenants table.
PLAN_LIMITS: dict[PlanTier, PlanLimits] = {
    PlanTier.STARTER: PlanLimits(monthly_price_usd=750, max_members=10_000, max_autonomy_level=1),
    PlanTier.GROWTH: PlanLimits(monthly_price_usd=2_000, max_members=50_000, max_autonomy_level=2),
    PlanTier.PRO: PlanLimits(monthly_price_usd=4_500, max_members=150_000, max_autonomy_level=3),
}

TRIAL_DAYS = 60

AUTONOMY_LEVEL_NAMES = {0: "Observe", 1: "Assist", 2: "Act with oversight", 3: "Autonomous"}


class TenantSettings(BaseModel):
    """Per-tenant tunables stored in tenants.settings (JSONB). Later phases add their own
    keys (score thresholds, outreach windows); unknown keys are preserved, not dropped."""

    model_config = ConfigDict(extra="allow")

    rate_limit_per_sec: int = Field(default=200, ge=1)
    home_country: str = Field(default="US", pattern=r"^[A-Z]{2}$")
    retention_days_transactions: int = Field(default=7 * 365, ge=30)


class Tenant(BaseModel):
    tenant_id: UUID
    slug: str
    display_name: str
    is_demo: bool
    plan_tier: PlanTier
    autonomy_level: int
    status: str
    trial_ends_at: datetime | None
    timezone: str
    settings: TenantSettings
    created_at: datetime

    @property
    def plan_limits(self) -> PlanLimits:
        return PLAN_LIMITS[self.plan_tier]


class AutonomyNotAllowed(ValueError):
    """Raised when an autonomy level is outside what the tenant's plan permits."""
