"""A project whose repository already has code: the first message of the analyst and the architect says so, gives them
the inventory of the last commit, and asks what to change. An empty repository gets none of it."""

import pytest

from tests.conftest import run_git
from tests.flow_env import make_api

TODO = {
    "README.md": "# To-do\n\nRun the tests with `python3 -m unittest`.\n",
    "todo.py": "def add(items, text):\n    return [*items, text]\n",
    "tests/test_todo.py": "import unittest\n",
}


def commit(repo, files):
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "work")


def first_messages(tmp_path, repo, monkeypatch, then=()):
    """role -> the first message of its run, for a project registered from `repo` and one chat message."""
    client, f = make_api(tmp_path, repo, monkeypatch, existing_project=True)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        if then:
            run_git(repo, *then)
        f.ok(f.post("/discovery/messages", {"text": "Hello."}), 202)
        f.until(lambda: {role for role, _ in f.script.calls} >= {"analyst", "architect"}, "both first messages")
    return dict(reversed(f.script.calls))


def test_a_repository_with_code_is_named_and_listed_to_both_roles(tmp_path, repo, monkeypatch):
    commit(repo, TODO)

    said = first_messages(tmp_path, repo, monkeypatch)

    for text in said.values():
        assert "This project's repository already has code" in text
        assert "todo.py (2)" in text and "tests/test_todo.py (1)" in text  # the inventory
        assert "the README, the manifests and the tests" in text
    assert '"What do you want to change?"' in said["analyst"]
    assert "current_state" in said["architect"] and "test_run_command" in said["architect"]


@pytest.mark.parametrize("files", [{}, {"LICENSE": "x\n", "COPYING": "x\n", ".gitattributes": "* text\n"}], ids=["new", "papers only"])
def test_a_repository_without_code_gets_nothing_of_it(tmp_path, repo, monkeypatch, files):
    if files:
        commit(repo, files)

    said = first_messages(tmp_path, repo, monkeypatch)

    for text in said.values():
        assert "already has code" not in text and "What do you want to change?" not in text


def test_a_long_inventory_gives_its_first_part_and_says_that_there_is_more(tmp_path, repo, monkeypatch):
    commit(repo, {f"src/{'n' * 200}{i:03}.py": "x\n" for i in range(200)})

    said = first_messages(tmp_path, repo, monkeypatch)

    assert "000.py (1)" in said["analyst"] and "199.py (1)" not in said["analyst"]
    assert "Only the first part of the inventory is shown" in said["analyst"]


def test_a_repository_that_cannot_be_listed_still_starts_discovery(tmp_path, repo, monkeypatch):
    commit(repo, TODO)

    said = first_messages(tmp_path, repo, monkeypatch, then=("checkout", "-q", "--orphan", "other"))  # no commit

    assert all("already has code" not in text for text in said.values())
