"""Read <data dir>/integrations.yaml. It lives outside the project repos on purpose: agents can change
repo files through merged work, so they must not be able to change where code is pushed.

The file is read at use time, so a change needs no restart. A missing file, project or key means the
feature is off, except review_posting and team_findings, which are on unless switched off (see
review_posting_enabled and team_findings_enabled),
and push.task_branches, which is on in autonomous mode once push.remote and push.key are set (see task_push)."""

import os
import sqlite3
from pathlib import Path

import yaml

from moshpit import safe_yaml
from moshpit.safe_read import ReadError, read_text_safe

FILE = "integrations.yaml"


def data_dir_of(conn: sqlite3.Connection) -> Path | None:
    """The folder of the database file behind `conn` (the moshpit data dir)."""
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main" and row[2]:
            return Path(row[2]).parent
    return None


class ConfigError(ValueError):
    """`message` is the text moshpit raised it with. `entry`: one entry is wrong, not the file as a whole."""

    def __init__(self, message: str, *, entry: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.entry = entry


def _reason(e: Exception) -> str:
    """The exception type and a short reason. Never the path, a snippet of the file or the parser's own words (they
    quote tags and alias names): the text reaches API replies, the audit log and pushed events."""
    name = type(e).__name__
    if isinstance(e, yaml.YAMLError):
        return f"{name}: invalid YAML{safe_yaml.place(e)}"
    if isinstance(e, UnicodeDecodeError):
        return f"{name}: {e.reason}"
    if isinstance(e, OSError):
        return f"{name}: {e.strerror or 'cannot be read'}"
    return name


def parse(text: str) -> object:
    """The YAML document of integrations.yaml. Raises ConfigError with a reason that never holds a value of the file."""
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"{FILE} cannot be read: {_reason(e)}") from None
    except Exception as e:  # dates, numbers and tagged values are built by plain Python, which raises its own errors
        key = _bad_key(text)
        raise ConfigError(f"{FILE}: {key or 'a value'} is not a valid value ({type(e).__name__})") from None


def _bad_key(text: str) -> str | None:
    """The dotted key of the first value that cannot be built, None when it cannot be told."""
    loader = yaml.SafeLoader(text)
    seen: set[int] = set()  # an alias shares its node: visit each once

    def fails(node: yaml.Node) -> bool:
        if not isinstance(node, yaml.ScalarNode):
            return False
        try:
            loader.construct_object(node)
        except Exception:
            return True
        return False

    def find(node: yaml.Node, path: list[str]) -> str | None:
        if id(node) in seen:
            return None
        seen.add(id(node))
        if isinstance(node, yaml.MappingNode):
            for k, v in node.value:
                merge = k.tag == "tag:yaml.org,2002:merge"  # `<<`: no value of its own, its keys are this mapping's
                if not merge and fails(k):  # the key is the bad value: name the mapping it is in, never the key
                    return ".".join(path) or None
                name = str(k.value) if isinstance(k, yaml.ScalarNode) else "?"
                if found := find(v, path if merge else [*path, name]):
                    return found
        elif isinstance(node, yaml.SequenceNode):
            for i, v in enumerate(node.value):
                if found := find(v, [*path, str(i)]):
                    return found
        elif fails(node):
            return ".".join(path) or None
        return None

    try:
        node = loader.get_single_node()
        return find(node, []) if node else None
    except Exception:  # the search is only for the message
        return None
    finally:
        loader.dispose()


def _built(node: object, seen: set[int]) -> bool:
    """Every value below `node` could be built."""
    if isinstance(node, safe_yaml.Unbuilt):
        return False
    if isinstance(node, (dict, list)) and id(node) not in seen:
        seen.add(id(node))  # an alias may point back
        parts = [*node.keys(), *node.values()] if isinstance(node, dict) else node
        return all(_built(part, seen) for part in parts)
    return True


def _read(data_dir: Path | str | None, only: str | None = None) -> tuple[bool, object]:
    """(found, parsed document). A missing file is (False, None). A file that cannot be read, decoded or parsed
    raises ConfigError naming the file, so no caller sees a bare UnicodeDecodeError, OSError or YAMLError. With
    `only`, a value that cannot be built is an error only when it is in that project's entry: the others go on."""
    if not data_dir:
        return False, None
    path = Path(data_dir) / FILE
    try:
        text = read_text_safe(path, default=None, follow_symlinks=True)  # the operator's own file, often a link
    except ReadError as e:  # unreadable or not UTF-8: do not guess what the file meant
        raise ConfigError(str(e)) from None
    if text is None:
        return False, None
    try:
        return True, parse(text)
    except ConfigError:
        if only is None:
            raise
        doc = _marked(text)
        if isinstance(doc, dict) and only in doc and not _built(doc[only], set()):
            raise
        if not isinstance(doc, dict):
            raise
        return True, doc


def _marked(text: str) -> object:
    try:
        return safe_yaml.marked(text)
    except Exception:  # no document at all: the caller keeps the error of the strict read
        return None


def push_keys(data_dir: Path | str | None) -> list[tuple[str, Path]]:
    """(project, `push.key`) of every entry of the file, projects moshpit does not know too. The sandbox and the runs
    hide these files, so this raises ConfigError when one of them cannot be told. A missing file, project, section or
    key means there is none, and a wrong value that is no key changes nothing here. A relative path is returned as it
    is: the callers hide every place it could mean."""
    if not data_dir:
        return []
    path = Path(data_dir) / FILE
    try:
        gone = path.is_symlink() and not path.exists()
    except OSError:  # exists raises for a folder it may not enter
        raise ConfigError(f"{FILE} cannot be read") from None
    if gone:
        raise ConfigError(f"{FILE} cannot be read: it is a link to a file that is not there")
    try:
        found, doc = _read(data_dir)
    except ConfigError as err:
        try:
            doc = _marked(read_text_safe(path, follow_symlinks=True))
        except ReadError:
            doc = None
        if not isinstance(doc, dict):
            raise err from None
        found = True
    if not found or doc is None:
        return []
    if not isinstance(doc, dict):
        raise ConfigError(f"{FILE} must be a mapping of project ids, not a {type(doc).__name__}")
    keys = []
    for pid, proj in doc.items():
        name = "a project" if isinstance(pid, safe_yaml.Unbuilt) else str(pid)
        if proj is None:
            continue
        if not isinstance(proj, dict):
            raise ConfigError(f"{FILE}: {name} must be a mapping, not a {_kind(proj)}", entry=True)
        push = proj.get("push")
        if push is None:
            continue
        if not isinstance(push, dict):
            raise ConfigError(f"{FILE}: {name}.push must be a mapping, not a {_kind(push)}", entry=True)
        key = push.get("key")
        if key is None or key == "":
            continue
        file = _key_file(key)
        if file is None:
            raise ConfigError(f"{FILE}: {name}.push.key must be the path of a file", entry=True)
        keys.append((name, file))
    return keys


def _kind(value: object) -> str:
    return "value that cannot be read" if isinstance(value, safe_yaml.Unbuilt) else type(value).__name__


def _key_file(value: object) -> Path | None:
    """The path `value` names, None when it is no path at all (not text, a NUL byte, an unknown `~user`)."""
    if not isinstance(value, str) or any(c in value for c in "\0\r\n"):  # a pasted key has lines
        return None
    try:
        file = Path(value).expanduser()
        os.fsencode(file)  # a lone surrogate is no file name
    except (RuntimeError, ValueError):
        return None
    return file


def load(data_dir: Path | str | None) -> dict:
    """The parsed file, {} when it is missing or not a mapping. Raises ConfigError when it cannot be read."""
    doc = _read(data_dir)[1]
    return doc if isinstance(doc, dict) else {}


def project_strict(data_dir: Path | str | None, project_id: str) -> dict | None:
    """The project's entry, None when the file, the entry or its content is missing. Unlike `load`, a file that
    exists with the wrong shape (not a mapping, or a project entry that is not a mapping) raises ConfigError."""
    found, doc = _read(data_dir, only=project_id)
    if not found or doc is None:
        return None
    if not isinstance(doc, dict):
        raise ConfigError(f"{FILE} must be a mapping of project ids, not a {type(doc).__name__}")
    proj = doc.get(project_id)
    if proj is not None and not isinstance(proj, dict):
        raise ConfigError(f"{FILE}: {project_id} must be a mapping, not a {type(proj).__name__}")
    return proj


def review_posting_enabled(data_dir: Path | str | None, project_id: str) -> bool:
    """Whether review rounds are posted on the project's pull requests: `review_posting: {enabled: true|false}`.
    Unlike the other sections this one is ON when the file, the project or the section is missing, so a
    project switches it off on purpose. It does not depend on the git host. Raises ConfigError for a value
    that is not a mapping with a boolean `enabled`."""
    found, doc = _read(data_dir, only=project_id)  # unreadable raises: an unknown file must not turn posting on
    if not found:
        return True
    proj = doc.get(project_id) if isinstance(doc, dict) else None
    if not isinstance(proj, dict) or proj.get("review_posting") is None:  # a null section counts as missing
        return True
    val = proj["review_posting"]
    where = f"{FILE}: {project_id}.review_posting"
    if not isinstance(val, dict):
        raise ConfigError(f"{where} must be a mapping such as {{enabled: false}}, not {type(val).__name__}")
    unknown = sorted(str(k) for k in val if k != "enabled")
    if unknown:
        raise ConfigError(f"{where} has unknown keys: {', '.join(unknown)} (only 'enabled' is allowed)")
    enabled = val.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{where}.enabled must be true or false")
    return enabled


def team_findings_enabled(data_dir: Path | str | None, project_id: str) -> bool:
    """Whether builders leave and get shared findings: on when the file, the project or `team_findings` is missing
    or empty, and with `{enabled: true}`. Any other value is off, also a misspelt key. Raises ConfigError for a file
    that cannot be read."""
    found, doc = _read(data_dir, only=project_id)
    if not found or doc is None:
        return True
    if not isinstance(doc, dict):
        return False
    proj = doc.get(project_id)
    if proj is None:
        return True
    if not isinstance(proj, dict):
        return False
    val = proj.get("team_findings")
    return val is None or isinstance(val, dict) and set(val) <= {"enabled"} and val.get("enabled", True) is True


def section(data_dir: Path | str | None, project_id: str, key: str) -> dict | None:
    """One project's section, None when it is missing or empty. Raises ConfigError when the file cannot be read."""
    doc = _read(data_dir, only=project_id)[1]
    proj = doc.get(project_id) if isinstance(doc, dict) else None
    val = proj.get(key) if isinstance(proj, dict) else None
    return val if isinstance(val, dict) and val else None
