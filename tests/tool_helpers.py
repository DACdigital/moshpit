"""Shared test helper: the names of the tools a run is offered, read from the tools that `build_tools` really builds."""

from types import SimpleNamespace

from moshpit.workers.mcp import build_tools


def tool_names(lead: bool, role_id: str | None = None, done_only: bool = False) -> list[str]:
    # the settings are on, so every tool the lead may use is built
    return [t.name for t in build_tools(SimpleNamespace(lead_findings=True, scenario_changes=True), lead, role_id, done_only)]
