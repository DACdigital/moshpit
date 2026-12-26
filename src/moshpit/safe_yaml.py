"""A YAML loader that refuses deep or exploding input instead of recursing on it.

`yaml.safe_load` composes nested collections by recursion, about five frames per level, so a few hundred nested
`[` (or indented `-` lines) in an agent-written file reach Python's recursion limit. A file can also hide depth and
size behind aliases (`a1: &a1 [*a0]`, ...), which PyYAML shares instead of copying but which every later walk over
the data pays for in full.

`load` counts both while it composes, and refuses BEFORE it recurses past the limit, so the stack never gets near
Python's limit. Refusal is `YamlRefused`, a ValueError whose message names the limit and never contains the text.
Everything else behaves like `yaml.safe_load` (same tags, same YAMLError for malformed input).

It uses the pure-Python SafeLoader on purpose: the guard is an override of its `compose_node`, which the C loader
(CSafeLoader) does not have. tests/test_safe_yaml.py runs it on a 400-frame stack, so a PyYAML that renames the
hook fails a test instead of silently going back to unbounded recursion."""

from typing import Any

import yaml

MAX_DEPTH = 32  # collections nested inside collections. The deepest document moshpit writes is about 5.
MAX_NODES = 20_000  # nodes in the document once every alias is counted as many times as it is used


class YamlRefused(ValueError):
    """The document nests deeper, or expands to more nodes, than the limits allow. Says which limit; no content."""


class _Loader(yaml.SafeLoader):
    def __init__(self, stream: str, max_depth: int, max_nodes: int) -> None:
        super().__init__(stream)
        self.max_depth = max_depth
        self.max_nodes = max_nodes
        self.open_collections = 0
        self.shape: dict[int, tuple[int, int]] = {}  # id(node) -> (levels of collections below it, nodes incl. aliases)

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            node = super().compose_node(parent, index)  # resolves the anchor, or raises ComposerError
            if id(node) not in self.shape:
                raise YamlRefused("YAML alias points to a collection that is still open")
            levels = self.shape[id(node)][0]  # its size needs no check here: `measure` refused it when it was built
            if self.open_collections + levels > self.max_depth:
                raise YamlRefused(f"YAML is nested deeper than max_depth={self.max_depth} (through an alias)")
            return node
        is_collection = self.check_event(yaml.SequenceStartEvent, yaml.MappingStartEvent)
        if is_collection:
            self.open_collections += 1
            if self.open_collections > self.max_depth:  # before super(): nothing deeper is ever composed
                raise YamlRefused(f"YAML is nested deeper than max_depth={self.max_depth}")
        try:
            node = super().compose_node(parent, index)
        finally:
            if is_collection:
                self.open_collections -= 1
        if node is not None:  # PyYAML's signature allows None; a composed node never is
            self.shape[id(node)] = self.measure(node)
        return node

    def measure(self, node: yaml.Node) -> tuple[int, int]:
        if isinstance(node, yaml.ScalarNode):
            return 0, 1
        kids = node.value if isinstance(node, yaml.SequenceNode) else [n for pair in node.value for n in pair]
        levels = 1 + max((self.shape[id(k)][0] for k in kids), default=0)
        nodes = 1 + sum(self.shape[id(k)][1] for k in kids)
        self.limit_nodes(nodes)
        return levels, nodes

    def limit_nodes(self, nodes: int) -> None:
        if nodes > self.max_nodes:
            raise YamlRefused(f"YAML has more than max_nodes={self.max_nodes} nodes once aliases are expanded")


class Unreadable(ValueError):
    """`read` could not read the text. `message` is the error type and the place, never anything of the text."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class Unbuilt:
    """What `marked` puts where a value could not be built."""

    def __init__(self, kind: str) -> None:
        self.kind = kind


class _Marking(yaml.SafeLoader):
    def construct_object(self, node: yaml.Node, deep: bool = False) -> Any:
        try:
            return super().construct_object(node, deep)
        except Exception as e:
            return Unbuilt(type(e).__name__)


def marked(text: str) -> Any:
    """The document with an Unbuilt wherever a value could not be built, for a caller that needs only some of its
    values. Raises what `yaml.safe_load` raises for text that is no document at all."""
    loader = _Marking(text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


class _Placed(yaml.SafeLoader):
    failed_at: Any = None  # the mark of the innermost value that could not be built

    def construct_object(self, node: yaml.Node, deep: bool = False) -> Any:
        try:
            return super().construct_object(node, deep)
        except Exception:
            if self.failed_at is None:
                self.failed_at = node.start_mark
            raise


def read(text: str) -> Any:
    """`yaml.safe_load` for a file whose failure is shown to a user. Raises only Unreadable: dates and tagged values
    are built by plain Python, so a YAMLError is not the only failure and any error's words may quote the file."""
    loader = None
    try:
        loader = _Placed(text)  # it checks the characters here, before anything is read
        return loader.get_single_data()
    except yaml.YAMLError as e:
        raise Unreadable(f"{type(e).__name__}{place(e)}") from None
    except Exception as e:
        raise Unreadable(f"{type(e).__name__}{_at(loader.failed_at if loader else None)}") from None
    finally:
        if loader:
            loader.dispose()


def place(e: yaml.YAMLError) -> str:
    """" at line N, column M" for a parse error, "" when it has no place. All that a message may take from the
    error: its own words quote tags, alias names and lines of the file."""
    return _at(getattr(e, "problem_mark", None))


def _at(mark: Any) -> str:
    return f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""


def load(text: str | bytes, *, max_depth: int = MAX_DEPTH, max_nodes: int = MAX_NODES) -> Any:
    """Parse one YAML document like `yaml.safe_load`. It can raise:
      YamlRefused           too deep, too many nodes, or an alias to its own collection (a ValueError)
      UnicodeDecodeError    bytes that are not UTF-8 (a ValueError)
      yaml.YAMLError        malformed YAML, including ComposerError (undefined alias) and ConstructorError (unknown
                            tag, or a tag on the wrong kind of node)
      ValueError            a bad scalar for its type: `!!float abc`, `!!int abc`, an int over 4300 digits,
                            `2020-02-30`, `!!timestamp 2020-02-30`
      KeyError              a bad `!!bool maybe`
      AttributeError        a bad `!!timestamp nonsense`
    Callers must catch Exception, not only YAMLError. The messages of YAMLError and of the ValueErrors can hold
    pieces of the input: log the class name only, never the message. Only YamlRefused's message is
    free of input text."""
    if isinstance(text, bytes):
        text = text.decode("utf-8")
    loader = _Loader(text, max_depth, max_nodes)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()
