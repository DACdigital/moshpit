"""A design save whose commit fails: the screens, pictures, list and git index are as before. The commit fails for
real: a pre-commit hook that exits 1."""

import pytest

from moshpit.flow import design
from moshpit.gates.errors import GateError
from tests.test_design_gate import CHANGED, PID, flow, save_screen, service  # noqa: F401 (flow is a fixture)

pytestmark = pytest.mark.usefixtures("repo_hooks_run")

V1 = ".moshpit/design/v1"


def refuse_commits(f, first: str = "") -> None:
    """Every commit of the project repo fails from now on; `first` is shell the hook runs before it refuses."""
    hook = f.repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(f"#!/bin/sh\n{first}\nexit 1\n")
    hook.chmod(0o755)


def call(f, fn, *args, **kw):
    s = service(f)
    with s.conn() as c:
        return fn(c, s.bus, s.project(c, PID), *args, **kw)


def add_screen(f, name):
    return call(f, design.write_mockup, name, CHANGED, actor_type="agent", actor_id="designer-1")


def files(f) -> dict[str, bytes]:
    root = f.repo / ".moshpit" / "design"
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def commit_earlier_pictures(f):
    for name in ("home.png", "home.phone.png"):
        (f.repo / V1 / name).write_bytes(b"the earlier picture")
    f.git("add", "--", V1)
    f.git("commit", "-q", "-m", "earlier pictures", "--", V1)


def assert_as_before(f, before):
    assert files(f) == before
    assert f.git("status", "--porcelain", "--", ".moshpit/design").strip() == ""


@pytest.mark.parametrize("save", [save_screen, lambda f: add_screen(f, "cart")], ids=["changed", "new"])
def test_a_screen_whose_commit_fails_leaves_the_version_as_it_was(flow, save):
    f = flow
    commit_earlier_pictures(f)
    before = files(f)
    refuse_commits(f)
    with pytest.raises(GateError) as e:
        save(f)
    assert e.value.code == "GIT_FAILED"
    assert_as_before(f, before)


def test_a_screen_changed_by_somebody_else_during_the_failed_commit_is_left(flow):
    f = flow
    before = files(f)
    refuse_commits(f, f"echo theirs > {V1}/home.html")
    with pytest.raises(GateError):
        save_screen(f)
    assert files(f) == {**before, "v1/home.html": b"theirs\n"}


def test_a_page_turned_into_a_link_during_the_failed_commit_is_left(flow):
    f = flow
    before = files(f)
    refuse_commits(f, f"ln -sf elsewhere {V1}/cart.html")
    with pytest.raises(GateError) as e:
        add_screen(f, "cart")
    assert e.value.code == "GIT_FAILED"
    assert (f.repo / V1 / "cart.html").is_symlink()
    assert files(f) == before  # the list and the new pictures are still put back


def test_a_list_rewritten_during_the_failed_commit_keeps_the_screen_it_may_name(flow):
    f = flow
    refuse_commits(f, f"echo '# theirs' >> {V1}/screens.yaml")
    with pytest.raises(GateError):
        add_screen(f, "cart")
    assert (f.repo / V1 / "cart.html").is_file()
    assert "cart.html" in (f.repo / V1 / "screens.yaml").read_text()


def test_a_new_version_whose_commit_fails_is_not_there(flow):
    f = flow
    before = files(f)
    refuse_commits(f)
    with pytest.raises(GateError):
        call(f, design.next_version, actor_id="t")
    assert_as_before(f, before)
    with service(f).conn() as c:
        assert design.current_version(c, PID) == 1


def test_a_render_whose_commit_fails_keeps_the_earlier_pictures(flow):
    f = flow
    commit_earlier_pictures(f)
    before = files(f)
    refuse_commits(f)
    with pytest.raises(GateError):
        call(f, design.rerender, 1, actor_id="t")
    assert_as_before(f, before)
