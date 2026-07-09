"""Pydantic schemas for the subscription module — EPIC-15 (STORY-056)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel


class CheckoutSubscriptionIn(BaseModel):
    plan_id: Literal["silver", "gold"]
    cycle: Literal["monthly", "yearly"]


class CheckoutUrlOut(BaseModel):
    url: str


class PortalUrlOut(BaseModel):
    url: str
