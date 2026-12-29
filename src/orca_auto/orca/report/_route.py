"""Selected input shared by the optional report renderers."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..route_rules import RouteFacts, route_facts


def selected_route(
    state: Mapping[str, Any],
    route: RouteFacts | None = None,
    *,
    defer_errors: bool = False,
) -> RouteFacts | None:
    """Only the publisher's initial read may defer errors to each renderer."""
    selected = str(state.get("selected_inp") or "").strip()
    if not selected:
        return None
    if route is not None:
        return route
    try:
        return route_facts(Path(selected))
    except Exception:
        if defer_errors:
            return None
        raise
