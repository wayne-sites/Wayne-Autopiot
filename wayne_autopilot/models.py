"""Small immutable domain object for scheduled goals."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Goal:
    id: str
    title: str
    objective: str
    cadence: str
    status: str
    next_run_at: str | None
    last_run_at: str | None
    run_count: int
    failed_attempts: int
    last_result: str | None
    last_error: str | None
    created_at: str
    updated_at: str
    active_run_id: int | None = None
