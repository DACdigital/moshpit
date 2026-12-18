import json
from pathlib import Path

import pytest

from tools import lead_usage

SECRET = "do not print this text"


def _a(mid: str, ts: str, model: str, inp: int, read: int, write: int, out: int, side: bool = False) -> dict:
    return {"type": "assistant", "timestamp": ts, "isSidechain": side,
            "message": {"id": mid, "model": model, "content": [{"type": "text", "text": SECRET}],
                        "usage": {"input_tokens": inp, "cache_read_input_tokens": read,
                                  "cache_creation_input_tokens": write, "output_tokens": out,
                                  "cache_creation": {"ephemeral_1h_input_tokens": write}}}}


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    rows = [
        {"type": "user", "message": {"content": SECRET}},
        _a("m1", "2026-12-01T10:00:00Z", "claude-opus-5-5", 2, 0, 1000, 10),
        _a("m1", "2026-12-01T10:00:01Z", "claude-opus-5-5", 2, 0, 1000, 10),  # repeat of the same call
        _a("m2", "2026-12-01T10:01:00Z", "claude-opus-5-5", 2, 1000, 500, 20),
        _a("m3", "2026-12-01T10:02:00Z", "claude-opus-5-5", 2, 1500, 100, 30),
        _a("s1", "2026-12-01T10:03:00Z", "claude-haiku-5-5", 5, 0, 0, 5, side=True),
        _a("x1", "2026-12-01T10:04:00Z", "claude-mystery-9", 1, 1, 1, 1),
    ]
    (tmp_path / "aaaa1111.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    (tmp_path / "bbbb2222.jsonl").write_text(
        json.dumps(_a("n1", "2026-12-05T09:00:00Z", "claude-sonnet-5-5", 10, 90, 0, 7)) + "\n")
    return tmp_path


def test_counts_dedupe_and_context(proj: Path) -> None:
    rows = {(r["session"], r["model"]): r for r in lead_usage.summarize(lead_usage.collect(proj, [], None, None))}
    r = rows[("aaaa1111", "claude-opus-5-5")]
    assert r["calls"] == 3
    assert (r["input"], r["cache_read"], r["cache_write"], r["output"]) == (6, 2500, 1600, 60)
    assert (r["context_min"], r["context_median"], r["context_max"]) == (1002, 1502, 1602)
    assert r["prefix"] == 1002
    assert ("aaaa1111", "claude-haiku-5-5") not in rows  # sidechain skipped


def test_cost_and_share(proj: Path) -> None:
    rows = lead_usage.summarize(lead_usage.collect(proj, [], None, None))
    opus = next(r for r in rows if r["model"] == "claude-opus-5-5")
    # 1h writes at 2x: (6 + 250 + 3200) * 5 / 1e6 + 60 * 25 / 1e6
    assert opus["cost_usd"] == round((6 + 2500 * 0.1 + 1600 * 2.0) * 5 / 1e6 + 60 * 25 / 1e6, 2)
    mystery = next(r for r in rows if r["model"] == "claude-mystery-9")
    assert mystery["cost_usd"] is None and mystery["cost_share_pct"] is None


def test_filters(proj: Path) -> None:
    assert set(lead_usage.collect(proj, ["bbbb"], None, None)) == {"bbbb2222"}
    assert set(lead_usage.collect(proj, [], "2026-12-03", None)) == {"bbbb2222"}
    assert set(lead_usage.collect(proj, [], None, "2026-12-03")) == {"aaaa1111"}
    with_side = lead_usage.collect(proj, ["aaaa"], None, None, sidechains=True)
    assert "claude-haiku-5-5" in with_side["aaaa1111"]


def test_never_prints_content(proj: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert lead_usage.main([str(proj)]) == 0
    out = capsys.readouterr().out
    assert SECRET not in out and "claude-sonnet-5-5" in out
    assert lead_usage.main([str(proj), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert {d["session"] for d in data} == {"aaaa1111", "bbbb2222"}


def test_bad_project(tmp_path: Path) -> None:
    assert lead_usage.main([str(tmp_path / "missing-xyz")]) == 2


def test_dash_leading_project_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                   capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    proj = tmp_path / ".claude" / "projects" / "-home-me-projects-app"
    proj.mkdir(parents=True)
    (proj / "ffff6666.jsonl").write_text(
        json.dumps(_a("d1", "2026-12-01T10:00:00Z", "claude-sonnet-5-5", 10, 90, 0, 7)) + "\n")
    assert lead_usage.main(["--json", "--", "-home-me-projects-app"]) == 0
    assert [d["session"] for d in json.loads(capsys.readouterr().out)] == ["ffff6666"]


def test_zero_usage_calls_count_but_not_context(tmp_path: Path) -> None:
    rows = [
        _a("z1", "2026-12-01T10:00:00Z", "claude-opus-5-5", 0, 0, 0, 0),
        _a("z2", "2026-12-01T10:01:00Z", "claude-opus-5-5", 2, 1000, 500, 20),
        _a("z3", "2026-12-01T10:02:00Z", "claude-opus-5-5", 2, 1500, 100, 30),
    ]
    (tmp_path / "cccc3333.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    (r,) = lead_usage.summarize(lead_usage.collect(tmp_path, [], None, None))
    assert r["calls"] == 3
    assert (r["context_min"], r["context_median"], r["context_max"]) == (1502, 1552, 1602)
    assert r["prefix"] == 1502


def test_share_uses_unrounded_costs(tmp_path: Path) -> None:
    # Each call costs a few millionths of a dollar, so the rounded totals are 0.00.
    (tmp_path / "dddd4444.jsonl").write_text(
        json.dumps(_a("t1", "2026-12-01T10:00:00Z", "claude-opus-5-5", 1, 0, 0, 1)) + "\n")
    (tmp_path / "eeee5555.jsonl").write_text(
        json.dumps(_a("t2", "2026-12-01T10:00:00Z", "claude-sonnet-5-5", 1, 0, 0, 1)) + "\n")
    rows = {r["session"]: r for r in lead_usage.summarize(lead_usage.collect(tmp_path, [], None, None))}
    assert rows["dddd4444"]["cost_usd"] == 0.0
    assert rows["dddd4444"]["cost_share_pct"] == 62.5
    assert rows["eeee5555"]["cost_share_pct"] == 37.5
