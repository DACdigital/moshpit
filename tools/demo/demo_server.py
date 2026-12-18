"""Demo server for UI checks and screenshots: the real app with a fake SDK and scripted agents. No model calls.

Run: uv run python tools/demo/demo_server.py <data dir> [port]
It serves ui/dist. Create projects in the wizard; the first message starts scripted Discovery agents
that fill the brief and the architecture step by step. All content is invented.
"""

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402

from moshpit.api import create_app  # noqa: E402
from moshpit.gates.client import EngineGate  # noqa: E402
from moshpit.runs import manager as manager_mod  # noqa: E402
from moshpit.runs.manager import RunManager  # noqa: E402
from tests.fakes import FakeSDK  # noqa: E402
from tests.flow_env import Script  # noqa: E402
from tests.run_env import OkAdapter  # noqa: E402

STEP_S = 1.2

BRIEF = {
    "goal": "Stated: a shared log for a small rowing club. Real goal: stop losing boat bookings in group chats.",
    "metric": "Double bookings per month: from about 6 to 0 by week 8.",
    "owner": "Owner: the club secretary (invented example).",
    "users": "Club members who book boats; the boat captain who approves outings.",
    "scope": "Phase 1: book a boat, see the week, cancel. Web only.",
    "out_of_scope": "Payments, race results, native apps.",
    "acceptance": "1. A member books a free slot in under 30 s.\n2. A taken slot cannot be booked twice.",
    "requirements": "FR-01 book a slot.\nFR-02 cancel a booking.\nNFR-01 page loads in under 1 s on 3G.",
}
ARCH = {
    "current_state": "Existing system check: bookings live in a chat thread and a paper sheet. Greenfield code.",
    "decisions": "ADR-01: one small web app with SQLite. Alternative: a spreadsheet with a form. Rejected: no conflict check.",
    "risks": "R-01 members keep using the chat. Mitigation: the captain only approves bookings in the app.",
    "roadmap": "Phase 1: booking and week view. Phase 2: captain approvals and reminders.",
}
ESTIMATE = {"epics": [
    {"id": "E1", "title": "Booking", "conditional": False, "tasks": [
        {"id": "E1-T1", "title": "Slot model and conflict check", "role": "backend-dev", "hours": 6, "priority": "must",
         "input": "FR-01", "output": "API with tests", "refs": ["FR-01"], "blocker": None, "assumption": None},
        {"id": "E1-T2", "title": "Week view", "role": "frontend-dev", "hours": 8, "priority": "must",
         "input": "design", "output": "page", "refs": ["FR-01"], "blocker": None, "assumption": None}]},
    {"id": "E2", "title": "Cancel", "conditional": False, "tasks": [
        {"id": "E2-T1", "title": "Cancel a booking", "role": "backend-dev", "hours": 3, "priority": "should",
         "input": "FR-02", "output": "API with tests", "refs": ["FR-02"], "blocker": None, "assumption": None}]},
]}


SNAPSHOTS = {
    "discord": ("Boat booking thread", "2026-11-02 Kim (invented): we double booked the four again on Saturday.\n"
                "2026-11-02 Lee (invented): the paper sheet was wet, nobody could read it.\n"
                "2026-11-03 Kim: can we get something on the phone? Slots are 90 minutes.\n"
                "2026-11-03 Captain (invented): I approve outings over 2 h only."),
    "estimate": ("First estimate", "Epic E1 Booking: 14 h. Epic E2 Cancel: 3 h. Overhead 20 percent. All invented."),
    "drive": ("Club rules", "Rule 4: boats out of the water by sunset. Rule 7: juniors only with a coach."),
    "meetings": ("Committee call", "Invented transcript. Chair: bookings open 7 days ahead. Treasurer: no payments in phase 1."),
    "web": ("Club page", "Invented public page: the club rows Tuesday, Thursday and Saturday."),
    "sheets": ("Boat list", "Invented sheet: 6 boats, 2 singles, 2 doubles, 2 fours."),
    "link": ("Club wiki: safety", "Invented wiki page: life jackets for juniors, a coach boat on the water."),
}


async def fetcher(client, text, tools):
    if text.startswith("Fetch the Discovery sources"):
        for line in text.splitlines():
            if not line.startswith("- S-"):
                continue
            await asyncio.sleep(STEP_S)
            sid, kind = line[2:7], line.split("(")[1].split(")")[0]
            if kind in SNAPSHOTS:
                await tools.source_save(sid, *SNAPSHOTS[kind])
            else:
                await tools.source_failed(sid, "no thread matches the search")


async def analyst(client, text, tools):
    if text.startswith("Discovery for project"):
        for k, v in BRIEF.items():
            await asyncio.sleep(STEP_S)
            await tools.brief_update(k, v, True)
        await tools.discovery_ready("brief done")
    elif text.startswith("Challenge round"):
        await asyncio.sleep(STEP_S)
        await tools.challenge_write("The architecture serves the goal. Watch R-01, it is the real risk.", "ok")


async def architect(client, text, tools):
    if text.startswith("Discovery for project"):
        for k, v in ARCH.items():
            await asyncio.sleep(STEP_S * 1.5)
            await tools.architecture_update(k, v, True)
        await tools.estimate_write(ESTIMATE)
        await tools.discovery_ready("architecture done")
    elif text.startswith("Challenge round"):
        await asyncio.sleep(STEP_S)
        await tools.challenge_write("The brief is testable. FR-02 needs a cut-off time.", "ok")


async def lead(client, text, tools):
    if "Discovery verdict" in text:
        await asyncio.sleep(STEP_S)
        await tools.verdict_write(True, "Small, clear and worth shipping.",
                                  ["Reminders wait for phase 2", "No offline mode"])


def main() -> None:
    data = Path(sys.argv[1]).resolve()
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 8791
    data.mkdir(parents=True, exist_ok=True)
    manager_mod.build_server = lambda tools, lead=False, role_id=None: {"type": "sdk", "name": "moshpit", "tools": tools}
    app = create_app(data / "demo.db")
    sdk = FakeSDK()
    app.state.runs = RunManager(app.state.db_path, app.state.bus, OkAdapter(sdk), EngineGate(app.state.db_path, app.state.bus),
                                data / "runs", auth_check=False, idle_nudge=False)
    app.state.runs.flow = app.state.flow
    app.state.flow.feasibility_delay_s = 0.5
    script = Script(sdk)
    script.on.update({"analyst": analyst, "architect": architect, "lead": lead, "fetcher": fetcher})
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
