"""The structured roadmap draft: what is accepted, what is refused (with a path), what is stored and read back."""

import copy
import os
from collections.abc import Hashable

import pytest
import yaml

from moshpit.flow import roadmap_draft as rd

# A first roadmap of a sample project, mapped to the format.
SAMPLE_ROADMAP = {"phases": [
    {"id": "P0", "name": "PoCs", "goal": "Prove the risky parts in about one week.",
     "exit_check": "Usage and tokens are measurable per run, the CLI is controllable, the sandbox blocks cross-project reads.",
     "items": [{"id": "E0-T1", "title": "Usage and token measurement", "size": "S"},
               {"id": "E0-T2", "title": "CLI control", "size": "S"},
               {"id": "E0-T3", "title": "Sandbox read block", "size": "M"}]},
    {"id": "P1", "name": "One project end to end", "goal": "Discovery, design and build to merged code for one pilot project.",
     "exit_check": "The pilot goes from notes to merged, tested code; the audit tamper check passes.", "after": ["P0"],
     "items": [{"id": "1a", "title": "Build path", "size": "L", "exit_check": "5 real tasks merged, audit chain verifies."},
               {"id": "1b", "title": "Discovery and design", "size": "L", "after": ["1a"],
                "exit_check": "Signed brief, architecture and reviewed mockups."},
               {"id": "1c", "title": "Lead agent decides a gate", "size": "M", "after": ["1b"], "epics": ["E3"],
                "exit_check": "A human switches it back and the switch is audited."}]},
    {"id": "P2", "name": "Portfolio", "exit_check": "Three projects run in parallel for two weeks.", "after": ["P1"]},
    {"id": "P3", "name": "Hardening", "exit_check": "Runbook written, more users and roles.", "after": ["P2"]},
]}


def good(**over) -> dict:
    d = {"phases": [{"id": "P1", "name": "First", "exit_check": "It works.",
                     "items": [{"id": "a", "title": "Do a", "size": "S"}, {"id": "b", "title": "Do b", "size": "M"}]},
                    {"id": "P2", "name": "Second", "exit_check": "It scales.", "after": ["P1"]}]}
    d.update(over)
    return d


def mut(fn) -> dict:
    d = copy.deepcopy(good())
    fn(d)
    return d


def phase(**over) -> dict:
    return {"id": "Px", "name": "n", "exit_check": "c", **over}


def item(**over) -> dict:
    return {"id": "ix", "title": "t", "size": "S", **over}


# Every refusal class: input, then the one problem expected (path, message) --------------------------

BAD = {
    "not an object": ([], [("draft", "must be an object")]),
    "missing phases": ({}, [("phases", "is required")]),
    "unknown top key": (good(extra=1), [("draft", "unknown key 'extra'")]),
    "phases not a list": ({"phases": "x"}, [("phases", "must be a list")]),
    "no phases": ({"phases": []}, [("phases", "needs 1 to 8 phases")]),
    "nine phases": ({"phases": [phase(id=f"P{n}") for n in range(9)]}, [("phases", "needs 1 to 8 phases")]),
    "phase not an object": ({"phases": ["x"]}, [("phases[0]", "must be an object")]),
    "unknown phase key": ({"phases": [phase(colour="red")]}, [("phases[0]", "unknown key 'colour'")]),
    "missing id": ({"phases": [{"name": "n", "exit_check": "c"}]}, [("phases[0].id", "is required")]),
    "id with space": ({"phases": [phase(id="a b")]}, [("phases[0].id", "must be 1 to 20 letters, digits, '.', '_' or '-'")]),
    "id too long": ({"phases": [phase(id="a" * 21)]}, [("phases[0].id", "must be 1 to 20 letters, digits, '.', '_' or '-'")]),
    "id not a string": ({"phases": [phase(id=1)]}, [("phases[0].id", "must be text")]),
    "duplicate phase id": ({"phases": [phase(id="A"), phase(id="A")]}, [("phases[1].id", "duplicate id 'A'")]),
    "item id equals a phase id": ({"phases": [phase(id="A", items=[item(id="A")])]},
                                  [("phases[0].items[0].id", "duplicate id 'A'")]),
    "duplicate item id": ({"phases": [phase(id="A", items=[item(id="i"), item(id="i")])]},
                          [("phases[0].items[1].id", "duplicate id 'i'")]),
    "name missing": ({"phases": [{"id": "A", "exit_check": "c"}]}, [("phases[0].name", "is required")]),
    "name empty": ({"phases": [phase(name="  ")]}, [("phases[0].name", "must not be empty")]),
    "name too long": ({"phases": [phase(name="n" * 61)]}, [("phases[0].name", "is over 60 characters")]),
    "name not a string": ({"phases": [phase(name=["x"])]}, [("phases[0].name", "must be text")]),
    "goal too long": ({"phases": [phase(goal="g" * 301)]}, [("phases[0].goal", "is over 300 characters")]),
    "exit check missing": ({"phases": [{"id": "A", "name": "n"}]}, [("phases[0].exit_check", "is required")]),
    "exit check too long": ({"phases": [phase(exit_check="c" * 301)]}, [("phases[0].exit_check", "is over 300 characters")]),
    "newline in text": ({"phases": [phase(goal="a\nb")]}, [("phases[0].goal", "must be one line without control characters")]),
    "NUL in text": ({"phases": [phase(name="a\x00b")]}, [("phases[0].name", "must be one line without control characters")]),
    "escape in text": ({"phases": [phase(name="a\x1b[31m")]}, [("phases[0].name", "must be one line without control characters")]),
    "line separator in text": ({"phases": [phase(name="a\u2028b")]},
                               [("phases[0].name", "must be one line without control characters")]),
    "bidi override in text": ({"phases": [phase(name="a\u202eb")]},
                              [("phases[0].name", "must be one line without control characters")]),
    "after not a list": ({"phases": [phase(after="P0")]}, [("phases[0].after", "must be a list")]),
    "after item not text": ({"phases": [phase(after=[1])]}, [("phases[0].after[0]", "must be text")]),
    "after too many": ({"phases": [phase(id=f"P{n}") for n in range(7)] + [phase(id="Y", after=[f"P{n}" for n in range(7)])]},
                       [("phases[7].after", "has more than 6 entries")]),
    "after unknown id": ({"phases": [phase(after=["nope"])]}, [("phases[0].after[0]", "no phase or item has the id 'nope'")]),
    "after itself": ({"phases": [phase(id="A", after=["A"])]}, [("phases[0].after[0]", "'A' cannot wait for itself")]),
    "after listed twice": ({"phases": [phase(id="A"), phase(id="B", after=["A", "A"])]},
                           [("phases[1].after[1]", "'A' is listed twice")]),
    "after a later phase": ({"phases": [phase(id="A", after=["B"]), phase(id="B")]},
                            [("phases[0].after[0]", "'B' comes later: reorder so it is listed first")]),
    "item after a later item": ({"phases": [phase(id="A", items=[item(id="i", after=["j"]), item(id="j")])]},
                                [("phases[0].items[0].after[0]", "'j' comes later: reorder so it is listed first")]),
    "phase after its own item": ({"phases": [phase(id="A", after=["i"], items=[item(id="i")])]},
                                 [("phases[0].after[0]", "'i' comes later: reorder so it is listed first")]),
    "items not a list": ({"phases": [phase(items="x")]}, [("phases[0].items", "must be a list")]),
    "13 items in a phase": ({"phases": [phase(items=[item(id=f"i{n}") for n in range(13)])]},
                            [("phases[0].items", "has more than 12 items")]),
    "41 items in total": ({"phases": [phase(id=f"P{p}", items=[item(id=f"i{p}{n}") for n in range(11)]) for p in range(4)]},
                          [("phases", "has more than 40 items in total")]),
    "item not an object": ({"phases": [phase(items=["x"])]}, [("phases[0].items[0]", "must be an object")]),
    "unknown item key": ({"phases": [phase(items=[item(owner="me")])]}, [("phases[0].items[0]", "unknown key 'owner'")]),
    "item title missing": ({"phases": [phase(items=[{"id": "i", "size": "S"}])]}, [("phases[0].items[0].title", "is required")]),
    "item title too long": ({"phases": [phase(items=[item(title="t" * 81)])]},
                            [("phases[0].items[0].title", "is over 80 characters")]),
    "size missing": ({"phases": [phase(items=[{"id": "i", "title": "t"}])]}, [("phases[0].items[0].size", "is required")]),
    "size XL": ({"phases": [phase(items=[item(size="XL")])]}, [("phases[0].items[0].size", "must be S, M or L")]),
    "size lowercase": ({"phases": [phase(items=[item(size="s")])]}, [("phases[0].items[0].size", "must be S, M or L")]),
    "size not text": ({"phases": [phase(items=[item(size=3)])]}, [("phases[0].items[0].size", "must be S, M or L")]),
    "size true": ({"phases": [phase(items=[item(size=True)])]}, [("phases[0].items[0].size", "must be S, M or L")]),
    "item exit check too long": ({"phases": [phase(items=[item(exit_check="c" * 301)])]},
                                 [("phases[0].items[0].exit_check", "is over 300 characters")]),
    "item after too many": ({"phases": [phase(id="A", items=[item(id=f"i{n}") for n in range(7)] + [
        item(id="z", after=[f"i{n}" for n in range(7)])])]}, [("phases[0].items[7].after", "has more than 6 entries")]),
    "epics not a list": ({"phases": [phase(items=[item(epics="E1")])]}, [("phases[0].items[0].epics", "must be a list")]),
    "epic not an id": ({"phases": [phase(items=[item(epics=["a b"])])]},
                       [("phases[0].items[0].epics[0]", "must be 1 to 20 letters, digits, '.', '_' or '-'")]),
    "id ends with a newline": ({"phases": [phase(id="A\n")]}, [("phases[0].id", "must be 1 to 20 letters, digits, '.', '_' or '-'")]),
    "after entry ends with a newline": ({"phases": [phase(id="A"), phase(id="B", after=["A\n"])]},
                                        [("phases[1].after[0]", "must be 1 to 20 letters, digits, '.', '_' or '-'")]),
    "epic ends with a newline": ({"phases": [phase(items=[item(epics=["E\n"])])]},
                                 [("phases[0].items[0].epics[0]", "must be 1 to 20 letters, digits, '.', '_' or '-'")]),
    "item waits for its own phase": ({"phases": [phase(id="A", items=[item(id="i", after=["A"])])]},
                                     [("phases[0].items[0].after[0]", "an item cannot wait for its own phase")]),
    "10 MB name": ({"phases": [phase(name="x" * 10_000_000)]}, [("phases[0].name", "is over 60 characters")]),
    "too long and with a newline": ({"phases": [phase(name="x" * 100 + "\n")]}, [("phases[0].name", "is over 60 characters")]),
    "too many epics": ({"phases": [phase(items=[item(epics=[f"E{n}" for n in range(7)])])]},
                       [("phases[0].items[0].epics", "has more than 6 entries")]),
}


@pytest.mark.parametrize("name", BAD)
def test_validate_refuses_with_a_path_and_a_message(name):
    obj, expected = BAD[name]
    draft, problems = rd.validate(obj)
    assert draft is None
    assert [(p["path"], p["message"]) for p in problems] == expected


def test_validate_reports_every_problem_not_only_the_first():
    obj = {"phases": [phase(name=""), phase(id="B", exit_check="x" * 301, items=[item(size="Q")])]}
    _, problems = rd.validate(obj)
    assert [p["path"] for p in problems] == ["phases[0].name", "phases[1].exit_check", "phases[1].items[0].size"]


def test_1000_unknown_keys_give_a_short_list_that_ends_with_too_many():
    _, problems = rd.validate({"phases": [phase(**{f"k{n}": 1 for n in range(1000)})]})
    assert len(problems) == 51
    assert problems[-1] == {"path": "draft", "message": "too many problems: fix these first"}


def test_a_10_mb_unknown_key_gives_the_unknown_key_problem_with_the_key_cut():
    _, problems = rd.validate({"phases": [phase(**{"k" * 10_000_000: 1})]})
    assert problems == [{"path": "phases[0]", "message": "unknown key '" + "k" * 41}]


def test_an_unknown_key_is_never_given_to_ascii_longer_than_the_cut(monkeypatch):
    # Kills `ascii(str(k))[:42]` too, which the repr-recording test below cannot see.
    import builtins

    longest: list[int] = []

    def spy(x):
        longest.append(len(x) if isinstance(x, str) else 0)
        return builtins.ascii(x)

    monkeypatch.setattr(rd, "ascii", spy, raising=False)
    rd.validate({"phases": [phase(**{"k" * 1000: 1})]})
    assert longest and max(longest) <= 42


def test_a_huge_integer_key_gives_a_problem_and_does_not_raise():
    # ascii(10**5000) raises ValueError (the int to text limit): a non-text key is named by its type.
    _, problems = rd.validate({"phases": [{**phase(), 10**5000: 1}]})
    assert problems == [{"path": "phases[0]", "message": "unknown key <int>"}]


ODD = {
    "datetime": __import__("datetime").datetime(2020, 1, 1, 1, 1),
    "date": __import__("datetime").date(2020, 1, 1),
    "bytes": b"phases",
    "set": {1, 2},
    "tuple": ("phases",),
    "inf": float("inf"),
    "nan": float("nan"),
    "huge int": 10**5000,
    "None": None,
}


@pytest.mark.parametrize("name", ODD)
def test_validate_gives_problems_and_never_raises_on_odd_types(name):
    odd = ODD[name]
    cases = [
        odd,
        {"phases": odd},
        {"phases": [odd]},
        *([{odd: 1}, {"phases": [{**phase(), odd: 1}]}] if isinstance(odd, Hashable) else []),  # a set cannot be a key
        {"phases": [phase(id=odd)]},
        {"phases": [phase(name=odd)]},
        {"phases": [phase(exit_check=odd)]},
        {"phases": [phase(after=odd)]},
        {"phases": [phase(after=[odd])]},
        {"phases": [phase(items=odd)]},
        {"phases": [phase(items=[odd])]},
        {"phases": [phase(items=[item(id=odd)])]},
        {"phases": [phase(items=[item(size=odd)])]},
        {"phases": [phase(items=[item(after=[odd])])]},
        {"phases": [phase(items=[item(epics=[odd])])]},
        *([{"phases": [phase(items=[{**item(), odd: 1}])]}] if isinstance(odd, Hashable) else []),
    ]
    for obj in cases:
        draft, problems = rd.validate(obj)
        assert draft is None and problems, obj


def test_an_unknown_key_is_cut_before_it_is_turned_into_text():
    # The cut text is the same either way, so the output cannot tell "cut first" from "cut last". A key that
    # records every time the whole value is rendered can: it must not be rendered at all.
    rendered: list[int] = []

    class Key(str):
        def __repr__(self) -> str:
            rendered.append(1)
            return super().__repr__()

    _, problems = rd.validate({"phases": [phase(**{Key("k" * 1000): 1})]})
    assert problems == [{"path": "phases[0]", "message": "unknown key '" + "k" * 41}]
    assert rendered == []


def test_validate_names_no_agent_text_beyond_a_short_key():
    _, problems = rd.validate({"phases": [phase(**{"k" * 500: 1})]})
    assert len(problems[0]["message"]) < 80


def test_a_draft_over_24_kb_is_refused():
    big = {"phases": [phase(id=f"P{p}", name="\u00e9" * 60, goal="\u00e9" * 300, exit_check="\u00e9" * 300,
                            items=[item(id=f"i{p}-{n}", title="\u00e9" * 80, exit_check="\u00e9" * 300) for n in range(5)])
                      for p in range(8)]}
    _, problems = rd.validate(big)
    assert [(p["path"], p["message"]) for p in problems] == [("draft", "is over 24 KB when stored")]


def test_a_draft_cannot_be_a_cycle_by_construction():
    # `after` may only point at an id listed earlier, so a loop is refused as a reorder or a self-wait.
    obj = {"phases": [phase(id="A", after=["B"]), phase(id="B", after=["A"])]}
    _, problems = rd.validate(obj)
    assert [p["path"] for p in problems] == ["phases[0].after[0]"]


# What is accepted -------------------------------------------------------------------------------

def test_the_real_example_is_accepted_and_normalised():
    draft, problems = rd.validate(SAMPLE_ROADMAP)
    assert problems == []
    assert [p["id"] for p in draft["phases"]] == ["P0", "P1", "P2", "P3"]
    p1 = draft["phases"][1]
    assert [(i["id"], i["exit_check"] != "") for i in p1["items"]] == [("1a", True), ("1b", True), ("1c", True)]
    assert draft["phases"][0]["items"][0] == {"id": "E0-T1", "title": "Usage and token measurement", "size": "S",
                                              "exit_check": "", "after": [], "epics": []}
    assert draft["phases"][2]["after"] == ["P1"] and draft["phases"][3]["after"] == ["P2"]
    assert draft["phases"][2]["items"] == [] and draft["phases"][2]["goal"] == ""


def test_text_is_kept_as_typed_not_interpreted():
    t = "<img src=x onerror=alert(1)> [x](javascript:alert(1))"
    draft, problems = rd.validate({"phases": [phase(name=t)]})
    assert problems == [] and draft["phases"][0]["name"] == t


def test_an_item_may_wait_for_a_phase_listed_earlier():
    d = {"phases": [phase(id="A"), phase(id="B", items=[item(id="i", after=["A"])])]}
    assert rd.validate(d)[1] == []


def test_validate_does_not_change_its_input():
    obj = copy.deepcopy(SAMPLE_ROADMAP)
    rd.validate(obj)
    assert obj == SAMPLE_ROADMAP


# write and read -----------------------------------------------------------------------------------

@pytest.fixture
def project(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    return {"id": "p1", "repo_path": str(repo)}


def file_of(project):
    return os.path.join(project["repo_path"], ".moshpit", "discovery", "roadmap-draft.yaml")


def test_write_then_read_round_trips(project):
    assert rd.write(project, SAMPLE_ROADMAP) == []
    assert rd.read(project) == rd.validate(SAMPLE_ROADMAP)[0]
    assert yaml.safe_load(open(file_of(project)).read()) == rd.validate(SAMPLE_ROADMAP)[0]


def test_write_replaces_the_earlier_draft(project):
    rd.write(project, good())
    rd.write(project, SAMPLE_ROADMAP)
    assert [p["id"] for p in rd.read(project)["phases"]] == ["P0", "P1", "P2", "P3"]


@pytest.mark.parametrize("name", ["unknown top key", "size XL", "name with NUL"])
def test_a_problem_writes_nothing_and_keeps_the_earlier_file(project, name):
    bad = {"unknown top key": good(extra=1), "size XL": mut(lambda d: d["phases"][0]["items"][0].update(size="XL")),
           "name with NUL": mut(lambda d: d["phases"][0].update(name="a\x00"))}[name]
    assert rd.write(project, bad) != []
    assert not os.path.exists(file_of(project))
    rd.write(project, good())
    before = open(file_of(project), "rb").read()
    assert rd.write(project, bad) != []
    assert open(file_of(project), "rb").read() == before
    assert sorted(os.listdir(os.path.dirname(file_of(project)))) == ["roadmap-draft.yaml"]


def test_write_goes_to_the_fixed_path_and_a_link_there_is_not_followed(project, tmp_path):
    d = os.path.join(project["repo_path"], ".moshpit", "discovery")
    os.makedirs(d)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    os.symlink(victim, os.path.join(d, "roadmap-draft.yaml"))
    assert rd.write(project, good()) == []
    assert victim.read_text() == "keep"
    assert rd.read(project) is not None


def test_write_refuses_a_link_in_the_folder_chain(project, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    os.makedirs(os.path.join(project["repo_path"], ".moshpit"))
    os.symlink(outside, os.path.join(project["repo_path"], ".moshpit", "discovery"))
    with pytest.raises(ValueError):
        rd.write(project, good())
    assert os.listdir(outside) == []


def test_read_of_a_missing_file_is_none(project):
    assert rd.read(project) is None


def put(project, data: bytes) -> None:
    os.makedirs(os.path.dirname(file_of(project)), exist_ok=True)
    with open(file_of(project), "wb") as f:
        f.write(data)


def test_read_of_a_link_is_none_and_leaks_nothing(project, tmp_path):
    secret = tmp_path / "secret.yaml"
    secret.write_text(yaml.safe_dump(good()))
    os.makedirs(os.path.dirname(file_of(project)))
    os.symlink(secret, file_of(project))
    assert rd.read(project) is None


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_read_of_a_directory_or_fifo_is_none(project, kind):
    os.makedirs(os.path.dirname(file_of(project)))
    (os.mkdir if kind == "directory" else os.mkfifo)(file_of(project))
    assert rd.read(project) is None


def test_read_of_a_too_big_file_is_none(project):
    put(project, yaml.safe_dump(rd.validate(good())[0]).encode() + b"#" + b"x" * 40_000)
    assert rd.read(project) is None


BAD_FILES = {
    "bad yaml": b"phases: [unclosed",
    "not utf-8": b"phases: \xff\xfe",
    "a list": b"- 1\n- 2\n",
    "empty": b"",
    "invalid content": yaml.safe_dump(good(extra=1)).encode(),
    "a python tag": b"phases: !!python/object/apply:os.system ['true']\n",
    "a date as size": b"phases:\n- {id: A, name: n, exit_check: c, items: [{id: i, title: t, size: 2020-01-01}]}\n",
    "a number as id": b"phases:\n- {id: 1, name: n, exit_check: c}\n",
    # With unsafe_load this tag builds the string 'ok' and the draft would be valid: only safe_load refuses it.
    "a python tag in a valid draft": b"phases:\n- id: A\n  name: !!python/object/apply:str ['ok']\n  exit_check: c\n",
    # safe_load raises these (ValueError, KeyError), not a YAMLError: the read must still give None.
    "an impossible date": b"phases: 2020-02-30\n",
    "an impossible time": b"phases: 2020-01-01 25:61:00\n",
    "int tag with text": b"phases: !!int abc\n",
    "float tag with text": b"phases: !!float abc\n",
    "int tag with a bad binary": b"phases: !!int 0b2\n",
    "timestamp tag with a bad date": b"phases: !!timestamp 2020-99-99\n",
    "an int over 4300 digits": b"phases: " + b"1" * 5000 + b"\n",
    "bool tag with text": b"phases: !!bool maybe\n",
    "nesting deeper than the parser allows": b"phases: " + b"[" * 6000 + b"]" * 6000 + b"\n",
}


@pytest.mark.parametrize("name", BAD_FILES)
def test_read_of_a_bad_file_is_none(project, name):
    put(project, BAD_FILES[name])
    assert rd.read(project) is None


@pytest.mark.parametrize("body, secret", [
    (b"phases: !!bool maybe\n", "maybe"),  # KeyError('maybe'): its text is the agent's
    (b"phases: !!int " + b"zq" * 200 + b"\n", "zqzq"),  # ValueError: its text holds the agent's string
])
def test_read_logs_the_exception_type_and_never_agent_text(project, caplog, body, secret):
    put(project, body)
    with caplog.at_level("DEBUG"):
        assert rd.read(project) is None
    assert caplog.records, "a refused file is logged"
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    for r in caplog.records:
        assert secret not in r.getMessage() and secret not in str(r.args)
        assert r.exc_info is None and r.exc_text is None  # no traceback either: it would repeat the text
    assert secret not in caplog.text and project["repo_path"] not in caplog.text
    assert any(name in caplog.text for name in ("KeyError", "ValueError"))


def test_read_checks_the_content_again_even_if_the_file_was_not_written_by_write(project):
    ok = yaml.safe_dump(rd.validate(good())[0]).encode()
    put(project, ok)
    assert rd.read(project) is not None
    put(project, ok.replace(b"size: S", b"size: XL"))
    assert rd.read(project) is None


def test_read_of_an_alias_bomb_is_none_and_finishes(project):
    pad = "  "
    lines = ["phases:", "- id: A", "  name: n", "  exit_check: c", pad + "a0: &a0 [x, x, x, x, x, x, x, x, x]"]
    lines += [f"{pad}a{n}: &a{n} [" + ", ".join([f"*a{n - 1}"] * 8) + "]" for n in range(1, 12)]
    put(project, ("\n".join(lines) + "\n").encode())
    assert rd.read(project) is None
