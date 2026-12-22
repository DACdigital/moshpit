"""The shared YAML loader: refuses deep or exploding input cleanly, and reads every real document like safe_load."""

import sys
import threading
from importlib import resources
from pathlib import Path

import pytest
import yaml

from moshpit.flow import roadmap_draft
from moshpit.safe_yaml import YamlRefused, load
from moshpit.template import write_template
from tests.test_roadmap_draft_format import SAMPLE_ROADMAP
from tests.test_roadmap_view import PLAN

SMALL_STACK = 400  # frames. Plain safe_load of a 200-deep document already dies here.


def on_a_small_stack(fn, *args, **kw):
    """Run fn in a fresh thread whose stack may only be SMALL_STACK frames deep, and return its result or error.
    The loader must refuse deep input long before the stack is near that limit, whatever PyYAML does inside."""
    out: dict = {}

    def run() -> None:
        try:
            out["value"] = fn(*args, **kw)
        except BaseException as e:  # the test reports what came out
            out["error"] = e

    old = sys.getrecursionlimit()
    sys.setrecursionlimit(SMALL_STACK)
    try:
        t = threading.Thread(target=run)
        t.start()
        t.join(30)
    finally:
        sys.setrecursionlimit(old)
    assert not t.is_alive()
    if "error" in out:
        raise out["error"]
    return out["value"]


def flow(n: int) -> str:
    return "[" * n + "x" + "]" * n + "\n"


def block_map(n: int) -> str:
    return "".join("  " * i + "k:\n" for i in range(n - 1)) + "  " * (n - 1) + "k: x\n"


def block_seq(n: int) -> str:
    return "".join("  " * i + "-\n" for i in range(n - 1)) + "  " * (n - 1) + "- x\n"


def inline_seq(n: int) -> str:
    return "- " * n + "x\n"


def depth_of(v: object) -> int:
    d = 0
    while isinstance(v, (list, dict)):
        v = next(iter(v.values())) if isinstance(v, dict) else v[0]
        d += 1
    return d


def anchor_chain(n: int) -> str:
    """n anchors, each a list holding the one before: a graph that is n deep through aliases only."""
    return "a0: &a0 [x]\n" + "".join(f"a{i}: &a{i} [*a{i - 1}]\n" for i in range(1, n))


def alias_bomb(levels: int, fan: int = 9) -> str:
    """Each level lists the one before `fan` times: fan**levels nodes when walked, a few hundred bytes of text."""
    lines = ["a0: &a0 [x]"]
    lines += [f"a{i}: &a{i} [{', '.join([f'*a{i - 1}'] * fan)}]" for i in range(1, levels)]
    return "\n".join(lines) + "\n"


DEEP = [("flow", flow), ("block mapping", block_map), ("block sequence", block_seq), ("inline dashes", inline_seq)]


@pytest.mark.parametrize("make", [f for _, f in DEEP], ids=[n for n, _ in DEEP])
def test_deep_input_is_refused_without_recursion(make):
    with pytest.raises(YamlRefused) as e:
        on_a_small_stack(load, make(6000))
    assert isinstance(e.value, ValueError) and "depth" in str(e.value) and "32" in str(e.value)


@pytest.mark.parametrize("make", [f for _, f in DEEP], ids=[n for n, _ in DEEP])
def test_a_document_exactly_at_max_depth_loads_and_one_more_level_is_refused(make):
    assert depth_of(on_a_small_stack(load, make(32))) == 32  # also proves construction stays shallow
    with pytest.raises(YamlRefused):
        load(make(33))


def test_max_depth_is_a_keyword_and_applies():
    assert load(flow(3), max_depth=3) == [[["x"]]]
    with pytest.raises(YamlRefused):
        load(flow(4), max_depth=3)


def test_depth_hidden_behind_aliases_is_counted():
    assert load(anchor_chain(10)) == yaml.safe_load(anchor_chain(10))
    with pytest.raises(YamlRefused) as e:
        on_a_small_stack(load, anchor_chain(3000))
    assert "depth" in str(e.value)


def test_an_alias_bomb_is_refused_by_its_expanded_size():
    assert load(alias_bomb(3)) == yaml.safe_load(alias_bomb(3))  # 9**3 nodes: fine
    with pytest.raises(YamlRefused) as e:
        on_a_small_stack(load, alias_bomb(12))  # 9**12 nodes, 20 lines of text
    assert "nodes" in str(e.value) and "20000" in str(e.value).replace("_", "")


def test_max_nodes_is_a_keyword_and_applies():
    text = "[" + ", ".join(["x"] * 50) + "]"
    assert len(load(text, max_nodes=60)) == 50
    with pytest.raises(YamlRefused):
        load(text, max_nodes=40)


def test_a_refusal_never_contains_the_input():
    for text in (flow(100).replace("x", "TOPSECRET"), "TOPSECRET: " + "[" * 100 + "]" * 100):
        with pytest.raises(YamlRefused) as e:
            load(text)
        assert "TOPSECRET" not in str(e.value) and "TOPSECRET" not in repr(e.value)


def test_one_long_line_is_not_refused_and_stays_flat():
    text = "a: [" + ", ".join(["1"] * 12000) + "]\n"
    assert load(text) == yaml.safe_load(text)
    assert load("a: " + "x" * 26000 + "\n") == {"a": "x" * 26000}


def test_bytes_are_read_as_utf_8_and_bad_bytes_are_a_value_error_without_content():
    assert load("k: zażółć\n".encode()) == {"k": "zażółć"}
    with pytest.raises(ValueError):
        load(b"k: \xff\xfe\n")


def test_ordinary_yaml_errors_stay_yaml_errors():
    with pytest.raises(yaml.YAMLError):
        load("a: [unclosed")
    with pytest.raises(yaml.YAMLError):
        load("a: !!python/object/apply:os.system ['true']")  # still the safe tag set


def test_an_empty_document_is_none_like_safe_load():
    assert load("") is None and load("# only a comment\n") is None


def templates() -> list[tuple[str, str]]:
    root = resources.files("moshpit").joinpath("template", "default")
    out: list[tuple[str, str]] = []

    def walk(d, prefix):
        for p in d.iterdir():
            if p.is_dir():
                walk(p, f"{prefix}{p.name}/")
            elif p.name.endswith((".yaml", ".yml")):
                out.append((f"{prefix}{p.name}", p.read_text()))

    walk(root, "")
    return out


def test_every_shipped_template_loads_like_safe_load():
    docs = templates()
    assert len(docs) >= 4
    for name, text in docs:
        assert load(text) == yaml.safe_load(text), name


def test_what_the_template_writer_produces_loads_like_safe_load(repo):
    write_template(repo, "Demo", project_type=None, share=0.5, max_agents=3, commit=False)
    files = sorted((Path(repo) / ".moshpit").rglob("*.yaml"))
    assert {f.name for f in files} >= {"project.yaml", "gates.yaml"}
    for f in files:
        assert load(f.read_bytes()) == yaml.safe_load(f.read_text()), f.name


def test_what_the_roadmap_draft_writer_produces_loads_like_safe_load(tmp_path):
    assert roadmap_draft.write({"repo_path": str(tmp_path)}, SAMPLE_ROADMAP) == []
    raw = (tmp_path / ".moshpit" / "discovery" / "roadmap-draft.yaml").read_bytes()
    assert load(raw) == yaml.safe_load(raw.decode()) and load(raw)["phases"][0]["id"] == "P0"


SHARED = ["a question", "another"]
INLINE = [  # the shapes the other readers (loader, discovery, plan, handoff, sources) are fed
    "gates:\n  merge: { mode: deny }\n  spec: { mode: reviewer }\n",
    "gates:\n  merge: { mode: human }\n  risky:\n    default: human\n    actions:\n      'Bash(rm -rf*)': deny\n"
    "roles:\n  qa:\n    merge: { mode: auto }\n    risky:\n      actions:\n        'Bash(pip*)': auto\n",
    "demo:\n  lead_handoff: {enabled: false}\n",
    "demo:\n  lead_handoff: {merged_tasks: nope}\n",
    "id: [closed]\n",
    yaml.safe_dump(PLAN, sort_keys=False),
    yaml.safe_dump({"types": [SHARED, SHARED], "q": {"a": SHARED}}),  # safe_dump writes anchors for shared lists
    yaml.safe_dump({"screens": [{"id": "s1", "title": "Home", "notes": None}]}, sort_keys=False),
    "# a comment\nname: \"a: b\"\nwhen: 2024-02-29\nn: 0x1f\nflag: yes\n",
]


@pytest.mark.parametrize("text", INLINE, ids=range(len(INLINE)))
def test_documents_other_readers_are_fed_load_like_safe_load(text):
    assert load(text) == yaml.safe_load(text)


def test_an_alias_to_its_own_collection_is_refused():
    with pytest.raises(YamlRefused):
        load("a: &a [x, *a]\n")  # safe_load builds a list that contains itself; every recursive walk then never ends


# Every class `load` documents, with an input that raises it. A caller catches these (roadmap_draft.read catches
# Exception) and must never log the message: all but YamlRefused can quote the input.
RAISES = [
    ("YamlRefused", YamlRefused, "a: &a [*a]"),
    ("UnicodeDecodeError", UnicodeDecodeError, b"a: \xff"),
    ("ParserError", yaml.parser.ParserError, "a: ["),
    ("ComposerError", yaml.composer.ComposerError, "a: *x"),
    ("ConstructorError", yaml.constructor.ConstructorError, "a: !!set [1]"),
    ("ValueError", ValueError, "a: !!float abc"),
    ("ValueError", ValueError, "a: 2020-02-30"),
    ("ValueError", ValueError, "a: !!int " + "1" * 5000),
    ("KeyError", KeyError, "a: !!bool maybe"),
    ("AttributeError", AttributeError, "a: !!timestamp nonsense"),
]


@pytest.mark.parametrize("name, cls, text", RAISES, ids=[f"{n}-{i}" for i, (n, _, _) in enumerate(RAISES)])
def test_the_documented_exception_classes_are_what_load_raises(name, cls, text):
    with pytest.raises(cls) as e:
        load(text)
    assert type(e.value).__name__ == name
