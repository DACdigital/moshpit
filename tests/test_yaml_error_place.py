"""A YAML file that does not parse is reported by line and column. The parser's own words quote the file."""

import pytest

from moshpit import loader
from moshpit.flow import sources
from moshpit.gates.errors import GateError

SECRET = "hunter2"
BAD = [f"a: !{SECRET}\n", f"a: !!{SECRET}\n", f"a: *{SECRET}\n", f"a: [{SECRET}\n"]


def parse_failure(read):
    with pytest.raises((loader.LoadError, GateError)) as e:
        read()
    return str(getattr(e.value, "problems", None) or e.value.message), e.value


@pytest.mark.parametrize("text", BAD, ids=["tag", "long-tag", "alias", "open-bracket"])
def test_a_project_file_is_reported_by_place(text):
    message, error = parse_failure(lambda: loader._parse_yaml_text("project.yaml", text))

    assert "project.yaml: invalid YAML at line" in message and "column" in message
    assert SECRET not in message and error.__suppress_context__


@pytest.mark.parametrize("text", BAD, ids=["tag", "long-tag", "alias", "open-bracket"])
def test_role_front_matter_is_reported_by_place(tmp_path, text):
    role = tmp_path / "extra.md"
    role.write_text(f"---\nid: extra\n{text}---\nbody\n")

    message, error = parse_failure(lambda: loader._read_front_matter(role))

    assert "extra.md: invalid YAML in front matter at line" in message
    assert SECRET not in message and error.__suppress_context__


@pytest.mark.parametrize("text", BAD, ids=["tag", "long-tag", "alias", "open-bracket"])
def test_a_source_kinds_file_is_reported_by_place(monkeypatch, text):
    monkeypatch.setattr(sources, "_kinds_file", lambda repo: text)

    message, error = parse_failure(sources.kinds)

    assert "sources.yaml does not parse at line" in message
    assert SECRET not in message and error.__suppress_context__
