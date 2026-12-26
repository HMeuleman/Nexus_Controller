"""Battery command proposal shared by the planner and the control loop."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

DispatchMode = Literal["idle", "charge", "discharge"]


@dataclass(frozen=True)
class DispatchPlan:
    """Proposed battery mode and magnitude, without issuing any device command."""

    mode: DispatchMode
    power_w: float
    reason: str
