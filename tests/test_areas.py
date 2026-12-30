"""Cutting the files of a commit into areas: every file is in exactly one area or left out with its reason."""

import pytest

from moshpit.flow.areas import MAX_AREAS, MAX_FILE, MAX_SOURCE, cut


def _files(*paths, mode="100644", size=10):
    return {p: (mode, size) for p in paths}


def _many(folder, n, ext="py"):
    return _files(*(f"{folder}/f{i}.{ext}" for i in range(n)))


def _area_of(result, path):
    found = [a["name"] for a in result["areas"] if path in a["files"]]
    assert len(found) == 1, f"{path} is in {found}"
    return found[0]


@pytest.mark.parametrize(("path", "reason"), [
    ("logo.png", "picture"), ("a/B.JPG", "picture"), ("web/icon.svg", "picture"),
    ("fonts/x.woff2", "font"),
    ("uv.lock", "lock file"), ("ui/package-lock.json", "lock file"), ("go.sum", "lock file"),
    ("node_modules/x/i.js", "vendored or generated"), ("a/vendor/x.go", "vendored or generated"),
    ("ui/dist/app.js", "vendored or generated"), ("web/app.min.js", "vendored or generated"),
    ("api_pb2.py", "vendored or generated"),
    (".env", "settings with secrets"), ("conf/prod.env", "settings with secrets"),
    (".env.d/a.py", "settings with secrets"),
])
def test_a_file_that_is_not_read_is_listed_with_its_reason(path, reason):
    result = cut(_files(path, "src/a.py"))
    assert result["left_out"] == [(path, reason)]
    assert [f for a in result["areas"] for f in a["files"]] == ["src/a.py"]


@pytest.mark.parametrize(("mode", "reason"), [("120000", "link"), ("160000", "submodule")])
def test_a_link_and_a_submodule_are_left_out(mode, reason):
    assert cut({"x": (mode, 0)}) == {"areas": [], "left_out": [("x", reason)]}


def test_a_file_over_the_size_limit_is_left_out_and_one_at_the_limit_is_not():
    result = cut({"big.py": ("100644", MAX_FILE + 1), "ok.py": ("100755", MAX_FILE)})
    assert result["left_out"] == [("big.py", "over 200 KB")]
    assert _area_of(result, "ok.py")


def test_a_small_project_is_one_area_that_counts_source_and_tests():
    result = cut(_files("src/app/a.py", "src/app/b.py", "tests/test_a.py", "README.md"))
    [area] = result["areas"]
    assert (area["source"], area["tests"]) == (3, 1)
    assert area["files"] == ["README.md", "src/app/a.py", "src/app/b.py", "tests/test_a.py"]


def test_no_files_give_no_areas():
    assert cut({}) == {"areas": [], "left_out": []}


def test_a_large_project_is_cut_by_folder_and_every_file_is_in_exactly_one_area():
    files = _many("src/app/billing", 100) | _many("src/app/users", 90) | _many("docs", 60, "md") | _files("Makefile")
    result = cut(files)
    assert sorted(f for a in result["areas"] for f in a["files"]) == sorted(files)
    assert all(a["source"] <= MAX_SOURCE for a in result["areas"])
    assert _area_of(result, "src/app/billing/f0.py") == "src/app/billing"
    assert _area_of(result, "src/app/users/f0.py") == "src/app/users"


def test_small_neighbours_are_joined():
    files = _many("big", 140) | _many("a", 3) | _many("b", 4) | _many("c", 5) | _many("other", 40)
    result = cut(files)
    assert _area_of(result, "a/f0.py") == _area_of(result, "b/f0.py") == _area_of(result, "c/f0.py")
    assert _area_of(result, "a/f0.py") != _area_of(result, "big/f0.py")


def test_an_area_of_many_folders_names_two_and_counts_the_rest():
    files = _many("big", MAX_SOURCE) | _many("s1", 10) | _many("s2", 10) | _many("s3", 10)
    assert [a["name"] for a in cut(files)["areas"]] == ["big", "s1, s2 and 1 more"]


@pytest.mark.parametrize(("files", "names"), [
    (_many("web/components", 60) | _many("web/hooks", 60) | _many("api", 80), ["api", "web"]),
    (_many("big", MAX_SOURCE) | _many("s1", 10) | _many("s2", 10) | _many("s3", 10), ["big", "s1, s2 and 1 more"]),
    (_files("README.md", "LICENSE"), ["Project files"]),
])
def test_an_area_is_named_by_its_own_folder_not_by_its_files_deeper_folders(files, names):
    """A group is named by the folder it was cut into, not by where its files happen to lie: 'web' stays 'web' when its
    files are in web/components and web/hooks. Only the top-level group (folder "") is named by its files' folders."""
    assert [a["name"] for a in cut(files)["areas"]] == names


def test_there_are_never_more_areas_than_the_limit():
    files: dict = {}
    for n in range(40):
        files |= _many(f"m{n:02}", 100)
    result = cut(files)
    assert len(result["areas"]) == MAX_AREAS
    assert sorted(f for a in result["areas"] for f in a["files"]) == sorted(files)


def test_the_area_of_unmatched_tests_counts_against_the_limit():
    files = _files("tests/test_smoke.py")
    for n in range(40):
        files |= _many(f"m{n:02}", 100)
    result = cut(files)
    assert len(result["areas"]) == MAX_AREAS
    assert _area_of(result, "tests/test_smoke.py") == "tests"


def test_a_flat_folder_that_cannot_be_split_stays_one_area():
    [area] = cut(_many("flat", MAX_SOURCE + 50))["areas"]
    assert area["source"] == MAX_SOURCE + 50


@pytest.mark.parametrize("test", [
    "tests/test_invoice.py",  # by name
    "tests/billing/test_rounding.py",  # by folder
    "src/billing/rounding.test.ts",  # beside its code
    "src/billing/__tests__/rounding.ts",
    "tests/invoice_test.go",
    "spec/invoice.spec.js",
])
def test_a_test_goes_to_the_area_of_what_it_tests(test):
    files = _many("src/billing", 100) | _many("src/users", 100) | _files("src/billing/invoice.py", test)
    result = cut(files)
    assert _area_of(result, test) == _area_of(result, "src/billing/invoice.py")
    assert _area_of(result, test) != _area_of(result, "src/users/f0.py")


@pytest.mark.parametrize("path", [
    "docs/spec/p0.md", "docs/api-spec.md", "docs/export.spec.md", "docs/load_test.md", "tests/README.md",
    "spec/index.rst", "spec/index.adoc", "spec/openapi.yaml", "spec/schema.json", "spec/limits.yml",
    "docs/api.spec.yaml", "docs/requirements-spec.txt",
    "docs/api-spec.MD", "docs/api-spec.mdx", "docs/api-spec.markdown",
])
def test_a_document_or_a_description_is_not_counted_as_a_test(path):
    [area] = cut(_files("src/a.py", path))["areas"]
    assert (area["source"], area["tests"]) == (2, 0)


@pytest.mark.parametrize("path", [
    "tests/fixtures/invoice.json", "tests/data/expected.txt", "src/billing_test.yaml",
    "spec/fixtures/invoice.json", "spec/cassettes/charge.yml",
])
def test_the_data_of_a_test_stays_with_the_tests(path):
    assert sum(a["tests"] for a in cut(_files("src/a.py", path))["areas"]) == 1


def test_every_large_folder_is_split_even_after_one_gave_more_parts_than_areas():
    files = {}
    for n in range(30):
        files |= _many(f"a/s{n:02}", 20)
    for n in range(5):
        files |= _many(f"b/s{n}", 60)
    areas = cut(files)["areas"]
    assert len(areas) <= MAX_AREAS
    assert max(a["source"] for a in areas) <= MAX_SOURCE


def test_tests_that_match_nothing_get_an_area_of_their_own():
    files = _many("src/billing", 100) | _many("src/users", 100) | _files("tests/test_smoke.py", "tests/e2e/test_all.py")
    result = cut(files)
    assert _area_of(result, "tests/test_smoke.py") == _area_of(result, "tests/e2e/test_all.py") == "tests"
    tests = next(a for a in result["areas"] if a["name"] == "tests")
    assert (tests["source"], tests["tests"]) == (0, 2)


def test_tests_do_not_count_against_the_size_of_an_area():
    files = _many("src/billing", 100) | _files(*(f"src/billing/t{i}_test.py" for i in range(200)))
    [area] = cut(files)["areas"]
    assert (area["source"], area["tests"]) == (100, 200)


def test_past_the_join_bound_the_cut_merges_by_size_not_by_sibling_folder():
    """The neighbour join scans every group at every step: seconds on thousands of folders. Past a bound it is skipped
    and the smallest groups are merged by size until the area limit holds, so sibling folders can land apart."""
    files = (_many("p/one", 2) | _many("p/two", 140) | _many("p/three", 145)
             | {f"z{n}/x.py": ("100644", 10) for n in range(450)})
    result = cut(files)
    assert len(result["areas"]) == MAX_AREAS
    assert sorted(f for a in result["areas"] for f in a["files"]) == sorted(files)
    assert _area_of(result, "p/one/f0.py") != _area_of(result, "p/two/f0.py")


def test_the_same_files_in_another_order_give_the_same_areas():
    files = _many("a/x", 100) | _many("a/y", 80) | _many("b", 30) | _files("tests/test_f1.py")
    assert cut(files) == cut(dict(reversed(list(files.items()))))
