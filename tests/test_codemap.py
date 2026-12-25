import subprocess

from moshpit.flow.codemap import code_map


def _repo(tmp_path, files):
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    for name, text in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            p.write_bytes(text)
        else:
            p.write_text(text)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@invalid", "commit", "-qm", "x"],
                   check=True)
    return str(tmp_path)


def test_code_map_lists_files_and_public_python_names(tmp_path):
    repo = _repo(tmp_path, {
        "app/store.py": "class Store:\n    def get(self): ...\n    def _hidden(self): ...\n\ndef open_store(): ...\n"
                        "def _helper(): ...\n",
        "app/broken.py": "def (:\n",
        "tests/test_store.py": "def test_x(): ...\n",
        "ui/main.ts": "export {}\n",
        ".moshpit/project.yaml": "id: x\n",
    })
    m = code_map(repo, "main")
    assert "app/store.py: class Store (get); def open_store" in m
    assert "_hidden" not in m and "_helper" not in m
    assert "app/broken.py" in m and "ui/main.ts" in m and "tests/test_store.py" in m
    assert ".moshpit" not in m


def test_code_map_is_cut_to_size(tmp_path):
    repo = _repo(tmp_path, {f"m{i}.py": f"def f{i}(): ...\n" for i in range(50)})
    m = code_map(repo, "main", max_chars=100)
    assert len(m) < 160 and "more files" in m


def test_code_map_of_a_missing_ref_is_empty(tmp_path):
    repo = _repo(tmp_path, {"a.py": "x = 1\n"})
    assert code_map(repo, "nope") == "(empty)"


def test_code_map_survives_a_file_that_is_not_utf8(tmp_path):
    repo = _repo(tmp_path, {"app/latin.py": b"# caf\xe9\nx = 1\n", "app/ok.py": "def f(): ...\n"})
    m = code_map(repo, "main")
    assert "app/latin.py" in m and "app/ok.py: def f" in m


def test_code_map_shows_an_accented_name_with_its_functions(tmp_path):
    repo = _repo(tmp_path, {"café.py": "def f(): ...\n"})
    m = code_map(repo, "main")
    assert "café.py: def f" in m


def test_code_map_leaves_out_an_accented_name_under_docs(tmp_path):
    repo = _repo(tmp_path, {"docs/é.md": "x\n", "src/a.py": "def f(): ...\n"})
    m = code_map(repo, "main")
    assert "src/a.py: def f" in m and "docs" not in m and "\\" not in m


def test_a_file_name_with_a_newline_takes_one_line(tmp_path):
    repo = _repo(tmp_path, {"a\nb.py": "def f(): ...\n", "z.py": "def g(): ...\n"})
    m = code_map(repo, "main")
    assert len(m.splitlines()) == 2
