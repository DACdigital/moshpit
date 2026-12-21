"""Tests for streaming reads of one session file (src/moshpit/sessions/reader.py). Synthetic files only."""

import os

import pytest

from moshpit.sessions import reader
from moshpit.sessions.reader import SessionReadError, read_lines

FIXED_MESSAGE = "cannot read this session file"


def test_yields_numbered_objects_and_skips_blank_lines(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_bytes(b'{"type": "a", "n": 1}\n\n{"type": "b"}\n')
    assert list(read_lines(p)) == [(1, {"type": "a", "n": 1}), (3, {"type": "b"})]
    empty = tmp_path / "empty.jsonl"
    empty.write_bytes(b"")
    assert list(read_lines(empty)) == []


def test_skips_invalid_json_list_and_bad_utf8_lines(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_bytes(b"not json\n"
                  b'["a", "b"]\n'
                  b'{"ok": 1}\n'
                  b'{"bad": "\xff\xfe"}\n'  # bytes that are not UTF-8: the line is skipped
                  b'{"ok": 2}\n')
    assert list(read_lines(p)) == [(3, {"ok": 1}), (5, {"ok": 2})]


def test_deeply_nested_line_does_not_kill_the_read(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_bytes(b"[" * 100_000 + b"\n" + b'{"n": 1}\n')  # a parser recursion bomb, then a valid line
    assert list(read_lines(p)) == [(2, {"n": 1})]


def test_truncated_last_line_is_skipped(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_bytes(b'{"n": 1}\n{"n": 2')  # the last line has no newline: a writer died mid-line
    assert list(read_lines(p)) == [(1, {"n": 1})]


def test_a_valid_last_line_without_a_newline_is_not_yielded(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_bytes(b'{"n": 1}\n{"n": 2}')  # complete valid JSON, no newline: a record half written is dropped
    assert list(read_lines(p)) == [(1, {"n": 1})]


def test_a_line_longer_than_the_cap_is_skipped_and_numbering_stays(tmp_path, monkeypatch):
    monkeypatch.setattr(reader, "MAX_LINE_BYTES", 16)
    p = tmp_path / "s.jsonl"
    p.write_bytes(b'{"n": 1}\n' + b'{"big": "' + b"x" * 100 + b'"}\n' + b'{"n": 3}\n')
    assert list(read_lines(p)) == [(1, {"n": 1}), (3, {"n": 3})]


def test_a_truncated_last_line_longer_than_the_cap_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(reader, "MAX_LINE_BYTES", 16)
    p = tmp_path / "s.jsonl"
    p.write_bytes(b'{"n": 1}\n{"n": 2' + b"x" * 100)  # unterminated last line, over the cap
    assert list(read_lines(p)) == [(1, {"n": 1})]


def test_unknown_type_values_are_yielded_unchanged(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_bytes(b'{"type": "a-kind-we-do-not-know", "x": [1, {"y": null}]}\n')
    assert list(read_lines(p)) == [(1, {"type": "a-kind-we-do-not-know", "x": [1, {"y": None}]})]


def test_symlink_raises_session_read_error_with_no_path(tmp_path):
    target = tmp_path / "real.jsonl"
    target.write_bytes(b'{"n": 1}\n')
    link = tmp_path / "s.jsonl"
    os.symlink(target, link)
    with pytest.raises(SessionReadError) as ei:
        list(read_lines(link))
    assert str(ei.value) == FIXED_MESSAGE
    assert str(tmp_path) not in str(ei.value)


def test_directory_raises_session_read_error_with_no_path(tmp_path):
    d = tmp_path / "dir.jsonl"
    d.mkdir()
    with pytest.raises(SessionReadError) as ei:
        list(read_lines(d))
    assert str(ei.value) == FIXED_MESSAGE


def test_file_over_the_cap_raises_session_read_error(tmp_path):
    p = tmp_path / "big.jsonl"
    p.write_bytes(b'{"n": 1}\n' * 10)
    with pytest.raises(SessionReadError) as ei:
        list(read_lines(p, max_bytes=5))
    assert str(ei.value) == FIXED_MESSAGE


def test_file_grown_past_the_cap_during_read_raises_session_read_error(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_bytes(b'{"n": 1}\n' * 3)  # 27 bytes: under the cap when open_safe checks it
    lines = read_lines(p, max_bytes=32)
    with p.open("ab") as fh:
        fh.write(b'{"n": 2}\n' * 8)  # 72 more bytes: over the cap while the read is in progress
    with pytest.raises(SessionReadError) as ei:
        list(lines)
    assert str(ei.value) == FIXED_MESSAGE
    assert str(tmp_path) not in str(ei.value)  # the underlying FileTooLarge names the path; the refusal does not