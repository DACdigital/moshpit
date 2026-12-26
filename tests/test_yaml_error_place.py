"""A project file, a role file or a sources file that cannot be read is refused with its name, the error type and the
place. The parser's own words, and the words of the errors Python raises for a value, quote the file."""

import pytest

from moshpit import loader
from moshpit.flow import sources
from moshpit.gates.errors import GateError

SECRET = "hunter2"
BAD = [  # the text, the error type, the line and column in the text
    pytest.param(f"a: !{SECRET}\n", "ConstructorError", (1, 4), id="tag"),
    pytest.param(f"a: !!{SECRET}\n", "ConstructorError", (1, 4), id="long-tag"),
    pytest.param(f"a: *{SECRET}\n", "ComposerError", (1, 4), id="alias"),
    pytest.param(f"b: {SECRET}\na: 2026-02-30\n", "ValueError", (2, 4), id="date"),
    pytest.param(f"a: !!float {SECRET}\n", "ValueError", (1, 4), id="tagged-float"),
    pytest.param(f"a: !!bool {SECRET}\n", "KeyError", (1, 4), id="tagged-bool"),
    pytest.param(f"a: !!timestamp {SECRET}\n", "AttributeError", (1, 4), id="tagged-date"),
    pytest.param(f"a: {SECRET}\x01\n", "ReaderError", None, id="control-character"),
]


def where(at, lines_above=0):
    return f" at line {at[0] + lines_above}, column {at[1]}" if at else ""


def refusal(read):
    with pytest.raises((loader.LoadError, GateError)) as e:
        read()
    assert e.value.__suppress_context__
    message = str(getattr(e.value, "problems", None) or e.value.message)
    assert SECRET not in message and "02-30" not in message
    return message


@pytest.mark.parametrize(("text", "kind", "at"), BAD)
def test_a_project_file(text, kind, at):
    message = refusal(lambda: loader._parse_yaml_text("project.yaml", text))

    assert f"project.yaml: invalid YAML: {kind}{where(at)}" in message


@pytest.mark.parametrize(("text", "kind", "at"), BAD)
def test_the_front_matter_of_a_role(tmp_path, text, kind, at):
    role = tmp_path / "extra.md"
    role.write_text(f"---\n{text}---\nbody\n")

    message = refusal(lambda: loader._read_front_matter(role))

    # the text starts on the line after the opening `---`
    assert f"extra.md: invalid YAML in front matter: {kind}{where(at, 1)}" in message


@pytest.mark.parametrize(("text", "kind", "at"), BAD)
def test_a_source_kinds_file(monkeypatch, text, kind, at):
    monkeypatch.setattr(sources, "_kinds_file", lambda repo: text)

    message = refusal(sources.kinds)

    assert f"sources.yaml does not parse: {kind}{where(at)}" in message
