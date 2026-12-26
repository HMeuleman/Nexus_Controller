"""Inverter efficiency model shared by the planner (pure, no Home Assistant calls)."""

from __future__ import annotations

from .const import ONE_WAY_EFFICIENCY


def inverter_efficiency(power_w: float, *, pv_share: float = 0.0) -> float:
    """Return the assumed one-way efficiency for grid or solar power."""
    return ONE_WAY_EFFICIENCY
