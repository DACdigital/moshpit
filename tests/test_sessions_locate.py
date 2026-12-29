"""Tests for locating session files: encode_cwd, repo_cwds and list_sessions (src/moshpit/sessions/locate.py).

Everything is synthetic: a fake store under tmp_path, fake UUIDs, fixed timestamps. Never ~/.claude.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

from moshpit.sessions import locate
from moshpit.sessions.locate import encode_cwd, list_sessions, repo_cwds
from tests.conftest import run_git

ID_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ID_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
ID_C = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
NOW = 1_700_000_000.0  # a fixed fake clock value, passed to list_sessions as `now`


def make_store(tmp_path) -> Path:
    store = tmp_path / "store"
    store.mkdir()
    return store


def session_folder(store: Path, cwd: str) -> Path:
    """The store folder of `cwd`, made if missing."""
    p = store / encode_cwd(cwd)
    p.mkdir(parents=True, exist_ok=True)
    return p


def write_session(path: Path, lines: list[str]) -> None:
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")


def one_session(store: Path, cwd: str, stem: str = ID_A) -> Path:
    p = session_folder(store, cwd) / f"{stem}.jsonl"
    write_session(p, [json.dumps({"type": "user", "timestamp": "2026-01-01T10:00:00Z"})])
    return p


# --- encode_cwd


def test_encode_cwd_maps_non_alphanumeric_to_dash():
    assert encode_cwd("/home/a/my.repo") == "-home-a-my-repo"
    assert encode_cwd("/a.b/c.d/e") == "-a-b-c-d-e"
    assert encode_cwd("/plain/path") == "-plain-path"
    assert encode_cwd("/home/a/my repo_v2.x") == "-home-a-my-repo-v2-x"


# --- repo_cwds


def test_repo_cwds_is_just_the_repo_without_worktrees(repo):
    assert repo_cwds(repo) == [str(repo)]


def test_repo_cwds_includes_worktree_paths(repo, tmp_path):
    wt = tmp_path / "wt-one"
    run_git(repo, "worktree", "add", "-b", "wt-one", str(wt), "main")
    assert repo_cwds(repo) == [str(repo), str(wt)]


def test_repo_cwds_keeps_a_worktree_path_with_a_newline(repo, tmp_path):
    wt = tmp_path / "wt\none"
    run_git(repo, "worktree", "add", "-b", "wt-one", str(wt), "main")
    assert repo_cwds(repo) == [str(repo), str(wt)]


def test_repo_cwds_on_a_symlinked_repo_does_not_list_the_real_path(repo, tmp_path):
    link = tmp_path / "repo-link"
    os.symlink(repo, link)
    wt = tmp_path / "wt-one"
    run_git(repo, "worktree", "add", "-b", "wt-one", str(wt), "main")
    assert repo_cwds(link) == [str(link), str(wt)]


def test_repo_cwds_on_git_failure_is_just_the_repo(repo, tmp_path):
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    assert repo_cwds(plain) == [str(plain)]
    run_git(repo, "worktree", "add", "-b", "wt-one", str(tmp_path / "wt"), "main")
    run_git(repo, "config", "includeif.onbranch:x.path", "other.cfg")  # moshpit refuses to run git in such a repo
    assert repo_cwds(repo) == [str(repo)]


def test_repo_cwds_takes_no_path_from_a_git_that_failed(repo, monkeypatch):
    half = subprocess.CompletedProcess([], 128, stdout="worktree /half/listed\0", stderr="")
    monkeypatch.setattr(locate.gitsafe, "run", lambda *args, **kwargs: half)
    assert repo_cwds(repo) == [str(repo)]


def test_repo_cwds_adds_the_task_folders_it_is_given(repo, tmp_path):
    wt = tmp_path / "wt-one"
    run_git(repo, "worktree", "add", "-b", "wt-one", str(wt), "main")
    own = repo / ".worktrees" / "T-1"  # a folder with its own `.git`: git does not list it
    assert repo_cwds(repo, [str(wt), str(own), str(repo)]) == [str(repo), str(wt), str(own)]


def test_repo_cwds_keeps_the_task_folders_on_git_failure(tmp_path):
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    assert repo_cwds(plain, [str(plain / "T-1")]) == [str(plain), str(plain / "T-1")]


def test_list_sessions_finds_the_sessions_of_a_task_folder(repo, tmp_path):
    store = make_store(tmp_path)
    own = repo / ".worktrees" / "T-1"
    one_session(store, str(own))
    found = list_sessions(repo, store, NOW, [str(own)])
    assert [(s.id, s.cwd_rel) for s in found] == [(ID_A, "<worktree:T-1>")]


def test_repo_cwds_leaves_out_a_worktree_path_that_is_a_symlink_loop(repo, tmp_path):
    wt = tmp_path / "wt-loop"
    run_git(repo, "worktree", "add", "-b", "wt-loop", str(wt), "main")
    shutil.rmtree(wt)        # git keeps the worktree metadata; the path itself becomes the loop below
    os.symlink(str(wt), wt)  # a self-referencing symlink: resolve() raises RuntimeError naming this path
    assert repo_cwds(repo) == [str(repo)]  # nothing there says it is a worktree, and the listing survives


# --- list_sessions: the store and its folders


def test_missing_store_and_missing_folder_give_empty_list(repo, tmp_path):
    assert list_sessions(repo, store=tmp_path / "no-store", now=NOW) == []
    empty = tmp_path / "empty-store"
    empty.mkdir()
    assert list_sessions(repo, store=empty, now=NOW) == []


def test_session_folder_for_a_repo_path_with_space_and_underscore_is_found(tmp_path):
    store = make_store(tmp_path)
    folder = store / "-proj-my-repo-v2-x"  # the literal store folder of "/proj/my repo_v2.x"
    folder.mkdir()
    write_session(folder / f"{ID_A}.jsonl", [json.dumps({"timestamp": "2026-01-01T10:00:00Z"})])
    out = list_sessions(Path("/proj/my repo_v2.x"), store=store, now=NOW)
    assert [s.id for s in out] == [ID_A]


def test_two_sessions_sorted_by_ended_newest_first_none_last(repo, tmp_path):
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    a = folder / f"{ID_A}.jsonl"
    write_session(a, [json.dumps({"timestamp": "2026-01-01T10:00:00Z"}),
                      json.dumps({"timestamp": "2026-01-01T09:00:00Z"})])
    b = folder / f"{ID_B}.jsonl"
    write_session(b, [json.dumps({"timestamp": "2026-01-02T00:00:00Z"}),
                      json.dumps({"timestamp": "2026-01-03T00:00:00Z"})])
    c = folder / f"{ID_C}.jsonl"  # no timestamps: ended is None
    write_session(c, [json.dumps({"type": "user"})])
    out = list_sessions(repo, store=store, now=NOW)
    assert [s.id for s in out] == [ID_B, ID_A, ID_C]
    assert (out[1].started, out[1].ended) == ("2026-01-01T10:00:00Z", "2026-01-01T09:00:00Z")
    assert out[2].started is None and out[2].ended is None
    assert [s.bytes for s in out] == [p.stat().st_size for p in (b, a, c)]


def test_worktree_session_found_and_cwd_rel_is_never_absolute(repo, tmp_path):
    wt = tmp_path / "wt-one"
    run_git(repo, "worktree", "add", "-b", "wt-one", str(wt), "main")
    store = make_store(tmp_path)
    one_session(store, str(repo), ID_A)
    one_session(store, str(wt), ID_B)
    out = list_sessions(repo, store=store, now=NOW)
    rels = {s.id: s.cwd_rel for s in out}
    assert rels == {ID_A: "<repo>", ID_B: "<worktree:wt-one>"}
    for rel in rels.values():
        assert not rel.startswith("/") and str(repo) not in rel and str(wt) not in rel


def test_list_sessions_scans_the_real_path_of_a_symlinked_repo_too(repo, tmp_path):
    link = tmp_path / "repo-link"
    os.symlink(repo, link)
    store = make_store(tmp_path)
    one_session(store, str(repo), ID_A)  # stored under the real path's folder
    one_session(store, str(link), ID_B)  # and under the link path's folder
    out = list_sessions(link, store=store, now=NOW)
    assert {s.id: s.cwd_rel for s in out} == {ID_A: "<repo>", ID_B: "<repo>"}


def test_list_sessions_survives_a_repo_path_that_is_a_symlink_loop(tmp_path):
    loop = tmp_path / "repo-loop"
    os.symlink(str(loop), loop)  # git cannot read it and resolve() raises RuntimeError naming this path
    store = make_store(tmp_path)
    out = list_sessions(loop, store=store, now=NOW)  # no crash, no error carrying the path: an empty list
    assert out == []


def test_sibling_folder_with_shared_prefix_is_not_matched(repo, tmp_path):
    store = make_store(tmp_path)
    one_session(store, "/proj/app", ID_A)
    one_session(store, "/proj/app-extra", ID_B)  # same prefix, different folder
    out = list_sessions(Path("/proj/app"), store=store, now=NOW)
    assert [s.id for s in out] == [ID_A]


def test_two_cwds_encoding_to_one_folder_list_its_sessions_once(tmp_path):
    # the encoding is lossy: a repo "/t/x.c" and a worktree "/t/x-c" give the same folder name
    repo = tmp_path / "x.c"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("hello\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "init")
    wt = tmp_path / "x-c"
    run_git(repo, "worktree", "add", "-b", "wt-one", str(wt), "main")
    store = make_store(tmp_path)
    one_session(store, str(wt), ID_A)  # one session in the folder both cwds encode to
    out = list_sessions(repo, store=store, now=NOW)
    assert [s.id for s in out] == [ID_A]  # the folder is scanned once, the session listed once


# --- list_sessions: what is skipped


def test_symlinked_jsonl_is_skipped(repo, tmp_path):
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    one_session(store, str(repo), ID_A)
    target = store / "target.txt"
    write_session(target, [json.dumps({"timestamp": "2026-01-01T10:00:00Z"})])
    os.symlink(target, folder / f"{ID_B}.jsonl")
    out = list_sessions(repo, store=store, now=NOW)
    assert [s.id for s in out] == [ID_A]


def test_directory_named_like_a_session_is_skipped(repo, tmp_path):
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    one_session(store, str(repo), ID_A)
    (folder / f"{ID_B}.jsonl").mkdir()
    out = list_sessions(repo, store=store, now=NOW)
    assert [s.id for s in out] == [ID_A]


def test_file_over_the_cap_is_skipped(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(locate, "SESSION_MAX_BYTES", 64)
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    one_session(store, str(repo), ID_A)  # small, under the cap
    (folder / f"{ID_B}.jsonl").write_bytes(b"x" * 65)  # over the cap
    out = list_sessions(repo, store=store, now=NOW)
    assert [s.id for s in out] == [ID_A]


def test_non_uuid_stem_is_skipped(repo, tmp_path):
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    write_session(folder / "not-a-uuid.jsonl", [json.dumps({"type": "user"})])
    write_session(folder / "12345.jsonl", [json.dumps({"type": "user"})])
    one_session(store, str(repo), ID_A)
    out = list_sessions(repo, store=store, now=NOW)
    assert [s.id for s in out] == [ID_A]


def test_uuid_named_file_that_is_not_jsonl_is_skipped(repo, tmp_path):
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    one_session(store, str(repo), ID_A)
    write_session(folder / f"{ID_B}.txt", [json.dumps({"timestamp": "2026-01-01T10:00:00Z"})])  # UUID stem, wrong extension
    out = list_sessions(repo, store=store, now=NOW)
    assert [s.id for s in out] == [ID_A]


# --- list_sessions: fields from the file


def test_live_is_mtime_within_120_seconds_of_now(repo, tmp_path):
    store = make_store(tmp_path)
    session_folder(store, str(repo))
    fresh = one_session(store, str(repo), ID_A)
    old = one_session(store, str(repo), ID_B)
    os.utime(fresh, (NOW - 10, NOW - 10))
    os.utime(old, (NOW - 200, NOW - 200))
    out = list_sessions(repo, store=store, now=NOW)
    assert {s.id: s.live for s in out} == {ID_A: True, ID_B: False}


def test_title_is_the_last_custom_title_cut_to_120(repo, tmp_path):
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    write_session(folder / f"{ID_A}.jsonl", [
        json.dumps({"type": "custom-title", "customTitle": "first"}),
        json.dumps({"type": "custom-title", "customTitle": "y" * 200}),
    ])
    write_session(folder / f"{ID_B}.jsonl", [json.dumps({"type": "custom-title", "customTitle": 42})])
    out = list_sessions(repo, store=store, now=NOW)
    titles = {s.id: s.title for s in out}
    assert titles[ID_A] == "y" * 120
    assert titles[ID_B] is None


def test_a_session_the_person_did_not_name_takes_the_title_claude_gave_it(repo, tmp_path):
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    write_session(folder / f"{ID_A}.jsonl", [
        json.dumps({"type": "ai-title", "aiTitle": "first"}),
        json.dumps({"type": "ai-title", "aiTitle": "z" * 200}),
    ])
    write_session(folder / f"{ID_B}.jsonl", [
        json.dumps({"type": "custom-title", "customTitle": "mine"}),
        json.dumps({"type": "ai-title", "aiTitle": "later, but not the person's"}),
    ])
    write_session(folder / f"{ID_C}.jsonl", [json.dumps({"type": "ai-title", "aiTitle": 42})])
    titles = {s.id: s.title for s in list_sessions(repo, store=store, now=NOW)}
    assert titles == {ID_A: "z" * 120, ID_B: "mine", ID_C: None}


def test_a_long_branch_is_cut_to_120(repo, tmp_path):
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    write_session(folder / f"{ID_A}.jsonl", [json.dumps({"gitBranch": "b" * 3000})])
    assert [s.branch for s in list_sessions(repo, store=store, now=NOW)] == ["b" * 120]


def test_branch_is_the_last_git_branch(repo, tmp_path):
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    write_session(folder / f"{ID_A}.jsonl", [
        json.dumps({"gitBranch": "main"}),
        json.dumps({"type": "assistant", "gitBranch": "feat/x"}),
        json.dumps({"type": "custom-title", "customTitle": "t"}),
    ])
    one_session(store, str(repo), ID_B)  # no gitBranch at all
    out = list_sessions(repo, store=store, now=NOW)
    branches = {s.id: s.branch for s in out}
    assert branches[ID_A] == "feat/x"
    assert branches[ID_B] is None


def test_invalid_and_truncated_lines_do_not_crash_metadata(repo, tmp_path):
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    p = folder / f"{ID_A}.jsonl"
    p.write_bytes(
        json.dumps({"timestamp": "2026-01-01T10:00:00Z"}).encode() + b"\n"
        + b"not json!!!\n"
        + b'["a", "b"]\n'
        + json.dumps({"timestamp": "2026-01-01T11:00:00Z"}).encode() + b"\n"
        + b'{"timestamp": "2026-01-01T12:00:00Z"'  # truncated last line: no newline, never yielded
    )
    out = list_sessions(repo, store=store, now=NOW)
    assert [(s.id, s.started, s.ended) for s in out] == [(ID_A, "2026-01-01T10:00:00Z", "2026-01-01T11:00:00Z")]


def test_deeply_nested_line_does_not_crash_metadata(repo, tmp_path):
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    p = folder / f"{ID_A}.jsonl"
    p.write_bytes(b"[" * 100_000 + b"\n"  # a parser recursion bomb
                  + json.dumps({"timestamp": "2026-01-01T10:00:00Z"}).encode() + b"\n")
    out = list_sessions(repo, store=store, now=NOW)
    assert [(s.id, s.started, s.ended) for s in out] == [
        (ID_A, "2026-01-01T10:00:00Z", "2026-01-01T10:00:00Z")]


def test_a_valid_last_line_without_a_newline_does_not_contribute_metadata(repo, tmp_path):
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    p = folder / f"{ID_A}.jsonl"
    p.write_bytes(
        json.dumps({"timestamp": "2026-01-01T10:00:00Z", "gitBranch": "main"}).encode() + b"\n"
        + json.dumps({"timestamp": "2026-01-02T00:00:00Z", "gitBranch": "feat/x"}).encode()  # valid, no \n
    )
    out = list_sessions(repo, store=store, now=NOW)
    s = out[0]
    assert (s.started, s.ended, s.branch) == (
        "2026-01-01T10:00:00Z", "2026-01-01T10:00:00Z", "main")  # the unterminated line contributed nothing


def test_a_last_line_longer_than_the_tail_leaves_the_last_seen_values_none(repo, tmp_path):
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    p = folder / f"{ID_A}.jsonl"
    long_line = b'{"pad": "' + b"p" * (300 * 1024) + b'"}\n'  # the last line is longer than TAIL_BYTES
    p.write_bytes(
        json.dumps({"timestamp": "2026-01-01T10:00:00Z", "gitBranch": "main"}).encode() + b"\n"
        + json.dumps({"type": "custom-title", "customTitle": "old"}).encode() + b"\n"
        + json.dumps({"type": "ai-title", "aiTitle": "old too"}).encode() + b"\n"
        + long_line
    )
    out = list_sessions(repo, store=store, now=NOW)
    s = out[0]
    assert s.started == "2026-01-01T10:00:00Z"  # the head is the front of the file: started stays correct
    assert (s.ended, s.branch, s.title) == (None, None, None)  # no complete line in the tail: not stale head values


def test_sessions_with_unknown_ended_sort_by_mtime_newest_first(repo, tmp_path):
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    pad = b'{"pad": "' + b"p" * (300 * 1024) + b'"}\n'  # the last line is longer than TAIL_BYTES: ended is None
    older = folder / f"{ID_A}.jsonl"  # created first: the listing order is the opposite of the mtime order
    older.write_bytes(json.dumps({"timestamp": "2026-01-01T10:00:00Z"}).encode() + b"\n" + pad)
    os.utime(older, (NOW - 200, NOW - 200))
    newer = folder / f"{ID_B}.jsonl"
    newer.write_bytes(json.dumps({"timestamp": "2026-01-01T10:00:00Z"}).encode() + b"\n" + pad)
    os.utime(newer, (NOW - 10, NOW - 10))
    out = list_sessions(repo, store=store, now=NOW)
    assert [s.id for s in out] == [ID_B, ID_A]  # ended unknown on both: the file mtime decides
    assert all(s.ended is None and s.started == "2026-01-01T10:00:00Z" for s in out)  # the records keep ended None


def test_metadata_reads_only_the_head_and_the_tail(repo, tmp_path):
    # a file over the head (64 KiB) + tail (256 KiB) windows: a title inside the gap must not be seen
    store = make_store(tmp_path)
    folder = session_folder(store, str(repo))
    total = 400 * 1024
    pad = json.dumps({"pad": "p" * 900}).encode() + b"\n"
    title = json.dumps({"type": "custom-title", "customTitle": "gap title"}).encode() + b"\n"
    lines = [json.dumps({"timestamp": "2026-01-01T10:00:00Z"}).encode() + b"\n"]
    n = len(lines[0])
    while n < 100_000:
        lines.append(pad)
        n += len(pad)
    title_at = n
    lines.append(title)
    n += len(title)
    last = json.dumps({"gitBranch": "feat/x"}).encode() + b"\n"
    while n < total - len(last):
        lines.append(pad)
        n += len(pad)
    lines.append(last)
    p = folder / f"{ID_A}.jsonl"
    p.write_bytes(b"".join(lines))
    assert p.stat().st_size > 64 * 1024 + 256 * 1024
    assert 64 * 1024 < title_at < p.stat().st_size - 256 * 1024  # the title line sits inside the gap
    out = list_sessions(repo, store=store, now=NOW)
    s = out[0]
    assert (s.started, s.title, s.branch) == ("2026-01-01T10:00:00Z", None, "feat/x")