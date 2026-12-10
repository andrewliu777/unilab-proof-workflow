"""Status summaries for UniLab proof ledgers.

This module remains the stable public facade for status helpers.  The projection
logic lives in `unilab.projections` so v1.2 can evolve controller-facing views
without changing existing status CLI behavior.
"""

from __future__ import annotations

from typing import Any

from .projections import ProjectionBuilder, artifact_counts, project_routes, project_tasks


def summarize_ledger(ledger_data: dict[str, Any], *, latest_limit: int = 5) -> dict[str, Any]:
    return ProjectionBuilder().build(ledger_data, latest_limit=latest_limit).status
