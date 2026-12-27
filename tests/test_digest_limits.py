"""The list limits of the texts the lead gets: the file names of a merge outside the task's owns (NAMES_LIMIT) and
the screens and open comments of a design gate (DESIGN_LIST_LIMIT). Each limit is checked at the limit and one entry
over, with the constants of moshpit.digest and not numbers copied here. The cut of a long question text with its
options whole is covered in test_lead.py."""

import pytest

from moshpit.digest import DESIGN_LIST_LIMIT, NAMES_LIMIT, approval_message
from moshpit.events import EventBus
from moshpit.flow import design
from moshpit.gates import approvals
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.autopilot_world import SWITCH, design_gate, design_project

HEAD = "a" * 40
MAIN_HEAD = "b" * 40


@pytest.fixture
def project(conn, repo):
    """An autonomous demo project: a merge gate with files outside the owns waits for the lead."""
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    conn.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
    conn.commit()
    return conn


@pytest.fixture
def design_message(conn, repo, monkeypatch):
    """The lead's message of a design gate of v1 holding `screens` screens and `comments` open comments."""
    monkeypatch.setattr(SWITCH, True)
    bus = design_project(conn, repo)
    conn.execute("INSERT INTO design_version (project_id, version, created_at) VALUES ('demo', 1, '2024-01-01')")
    conn.commit()
    row = dict(conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())

    def message(screens: int = 0, comments: int = 0) -> str:
        names = [f"screen-{i:02}" for i in range(screens)]
        folder = repo / ".moshpit" / "design" / "v1"
        folder.mkdir(parents=True, exist_ok=True)
        entries = "\n".join(f"- {{id: {n}, title: {n}, file: {n}.html, png: {n}.png, phone_png: {n}.phone.png}}"
                            for n in names)
        (folder / "screens.yaml").write_text("screens:\n" + entries + "\n")
        for i in range(comments):
            design.add_comment(conn, EventBus(), row, screen=names[0], x=1, y=1, text=f"cmt {i:02}", author="alex")
        return approval_message(conn, "demo", design_gate(conn, bus, 1)["id"])

    return message


def merge_message(conn, payload: dict) -> str:
    a = approvals.raise_gate(conn, EventBus(), "demo", "merge", "Merge feat/x", role="backend-dev",
                             payload=payload).approval
    return approval_message(conn, "demo", a["id"])


def file_names(count: int) -> list[str]:
    return [f"pkg/module_{i:03}.py" for i in range(count)]


def test_the_outside_files_at_the_limit_are_all_listed_and_counted(project):
    names = file_names(NAMES_LIMIT)
    text = merge_message(project, {"branch": "feat/x", "head": HEAD, "main_head": MAIN_HEAD,
                                   "outside_owns": names})
    assert f"{NAMES_LIMIT} file(s) outside the task's owns" in text
    assert all(name in text for name in names)
    assert "more" not in text  # at the limit no file is held back, so none is named as missing


def test_the_outside_files_one_over_the_limit_carry_a_more_note_with_the_right_number(project):
    names = file_names(NAMES_LIMIT + 1)
    text = merge_message(project, {"branch": "feat/x", "head": HEAD, "main_head": MAIN_HEAD,
                                   "outside_owns": names})
    assert f"{NAMES_LIMIT + 1} file(s) outside the task's owns" in text
    assert all(name in text for name in names[:NAMES_LIMIT])
    assert names[NAMES_LIMIT] not in text
    assert f" and {len(names) - NAMES_LIMIT} more. The whole list is on the approval card" in text


@pytest.mark.parametrize("heads", [{"head": HEAD, "main_head": MAIN_HEAD}, {"head": HEAD},
                                   {"main_head": MAIN_HEAD}, {}],
                         ids=["both heads", "only head", "only main head", "no heads"])
def test_the_diff_hint_appears_only_when_both_heads_are_present(project, heads):
    names = file_names(NAMES_LIMIT + 1)
    text = merge_message(project, {"branch": "feat/x", "outside_owns": names, **heads})
    assert f" and {len(names) - NAMES_LIMIT} more" in text  # over the limit whatever the heads are
    hint = f"`git diff --name-only {MAIN_HEAD}...{HEAD}` lists every changed file"
    assert (hint in text) == ("head" in heads and "main_head" in heads)


def test_the_design_screens_at_the_limit_are_all_listed(design_message):
    text = design_message(screens=DESIGN_LIST_LIMIT)
    assert all(f".moshpit/design/v1/screen-{i:02}.html" in text for i in range(DESIGN_LIST_LIMIT))
    assert "more" not in text


def test_the_design_screens_one_over_the_limit_carry_a_more_note_with_the_right_number(design_message):
    count = DESIGN_LIST_LIMIT + 1
    text = design_message(screens=count)
    assert f".moshpit/design/v1/screen-{DESIGN_LIST_LIMIT - 1:02}.html" in text
    assert f".moshpit/design/v1/screen-{DESIGN_LIST_LIMIT:02}.html" not in text
    assert f" and {count - DESIGN_LIST_LIMIT} more" in text


def test_the_design_comments_at_the_limit_are_all_listed(design_message):
    text = design_message(screens=1, comments=DESIGN_LIST_LIMIT)
    assert all(f'"cmt {i:02}"' in text for i in range(DESIGN_LIST_LIMIT))
    assert "more" not in text


def test_the_design_comments_one_over_the_limit_carry_a_more_note_with_the_right_number(design_message):
    count = DESIGN_LIST_LIMIT + 1
    text = design_message(screens=1, comments=count)
    assert f'"cmt {DESIGN_LIST_LIMIT - 1:02}"' in text
    assert f'"cmt {DESIGN_LIST_LIMIT:02}"' not in text
    assert f" and {count - DESIGN_LIST_LIMIT} more" in text