"""Links between the screens of a design version: a link that leads to no screen is named to the designer when the
screen is saved, and listed for the current version in GET /design."""

import pytest

from moshpit.flow import design
from tests.flow_env import _designer_script, make_api

PID = "demo"


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.script.on["designer"] = _designer_script
        f.ok(f.post("/design/start"), 201)
        f.until(lambda: "Design v1: home" in f.git("log", "--format=%s"), "v1 saved")
        yield f


def save(f, screen, body):
    service = f.c.app.state.flow
    with service.conn() as c:
        return design.write_mockup(c, service.bus, service.project(c, PID), screen, f"<html><body>{body}</body></html>",
                                   actor_type="agent", actor_id="designer-1")


def links(*hrefs):
    return "".join(f'<a href="{h}">go</a>' for h in hrefs)


def current(f):
    d = f.get("/design").json()
    return next(v for v in d["versions"] if v["version"] == d["current"])


@pytest.mark.parametrize("href", ["home.html", "./home.html", "home.html#cart", "home.html?step=2", "home%2Ehtml",
                                  "#open", "", "cart.html", "data:text/plain,x", "home.png", " home.html "])
def test_a_link_that_leads_somewhere_is_not_reported(flow, href):
    saved = save(flow, "cart", links(href))
    assert saved["warning"] is None and current(flow)["dead_links"] == []


@pytest.mark.parametrize("href,named", [("payment.html", "payment"), ("payment.html#top", "payment"),
                                        ("payment", "payment"), ("pages/home.html", "pages/home"),
                                        ("Home.html", "Home"), ("home", "home")])  # home is saved: no ".html"
def test_a_link_to_no_screen_is_named_to_the_designer_and_listed(flow, href, named):
    saved = save(flow, "cart", links(href, href))
    assert saved["rendered"]
    assert saved["warning"] == f"links that lead to no screen: {named} (a link needs <screen-id>.html)"
    assert current(flow)["dead_links"] == [{"from": "cart", "to": named}]


def test_the_designer_is_told_of_a_dead_link_and_that_the_pictures_were_rendered(flow):
    replies = []

    async def designer(client, text, tools):
        replies.append(await tools.design_write("cart", f"<html><body>{links('payment.html')}</body></html>", "Cart"))

    flow.script.on["designer"] = designer
    flow.ok(flow.post("/design/request-changes", {"note": "add a cart"}), 201)
    flow.until(lambda: replies, "the designer's save was answered")
    said = str(replies[0])
    assert "saved v2/cart. Rendered desktop and phone pictures. Warning: links that lead to no screen: payment" in said


def test_a_link_stops_being_dead_when_its_screen_is_saved(flow):
    save(flow, "cart", links("payment.html", "home.html") + '<area href="done.html">')
    assert current(flow)["dead_links"] == [{"from": "cart", "to": "done"}, {"from": "cart", "to": "payment"}]
    save(flow, "payment", links("cart.html"))
    assert current(flow)["dead_links"] == [{"from": "cart", "to": "done"}]


def test_only_the_current_version_lists_its_dead_links(flow):
    save(flow, "cart", links("payment.html"))
    flow.ok(flow.post("/design/request-changes", {"note": "bigger"}), 201)
    old, new = flow.get("/design").json()["versions"]
    assert "dead_links" not in old and new["dead_links"] == [{"from": "cart", "to": "payment"}]


def test_a_long_list_of_dead_links_is_cut(flow):
    saved = save(flow, "cart", links(*[f"s{n:03}.html" for n in range(60)], "a" * 200 + ".html"))  # sorts first: kept
    listed = current(flow)["dead_links"]
    assert len(listed) == 20 and max(len(d["to"]) for d in listed) <= 80
    assert saved["warning"].count(",") == 19


@pytest.mark.parametrize("kind", ["not UTF-8", "missing", "a link"])
def test_a_screen_file_that_cannot_be_read_does_not_break_the_page(flow, tmp_path, kind):
    save(flow, "cart", links("payment.html"))
    f = flow.repo / ".moshpit/design/v1/cart.html"
    f.unlink()
    if kind == "not UTF-8":
        f.write_bytes(b"\xff\xfe<a href='x.html'>")
    elif kind == "a link":
        (tmp_path / "outside.html").write_text(links("x.html"))
        f.symlink_to(tmp_path / "outside.html")
    assert current(flow)["dead_links"] == []
