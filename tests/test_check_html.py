"""check_html is a strict backstop, not the render boundary (the render runs from a loopback origin with a CSP).
It is an allowlist: every attribute that can hold a URL, and every CSS url(), @import and image function, must hold
a relative path (no leading "/", no ".." segment, no scheme) or a data: URL, checked after entity, percent and CSS
escape decoding. <base>, <meta http-equiv> (but Content-Type and X-UA-Compatible), on* attributes, srcdoc,
javascript:, <script> and <noscript> are refused. Also refused: the parser-differential forms known to differ from
Chrome (abrupt comments, <style> in svg or math or with a "<" in it, CRLF read as LF). Other parser differences are an
accepted residual of this backstop. Rows for the raw-text and RCDATA elements pin the stdlib parser's handling.
"""

import pytest
import yaml

from moshpit.flow import design, render
from moshpit.gates.errors import GateError

ROWS = [
    # (what, html, allowed)
    # allowed
    ("plain page", "<html><body style='font-family:sans-serif'><h1>Calculator</h1><button>Add</button></body></html>", True),
    ("relative image", '<img src="images/a.png">', True),
    ("dot-relative image", '<img src="./images/a.png">', True),
    ("query image", '<img src="a.png?w=1">', True),
    ("empty src", '<img src="">', True),
    ("data image", '<img src="data:image/png;base64,AAAA">', True),
    ("relative link stylesheet", '<link rel="stylesheet" href="styles/a.css">', True),
    ("fragment anchor", '<a href="#top">top</a>', True),
    ("svg use fragment", '<svg><use href="#icon"></use></svg>', True),
    ("srcset with data url", '<img srcset="data:image/png;base64,AAAA 1x, b.png 2x">', True),
    ("css relative url", '<style>.a{background:url(img/a.png)}</style>', True),
    ("css fragment url", '<style>.a{background:url(#grad)}</style>', True),
    ("css data url", '<style>.a{background:url(data:image/svg+xml;base64,AA)}</style>', True),
    ("css relative import", '<style>@import url("styles/a.css");</style>', True),
    ("css url text in a string", '<style>.a:after{content:"/* x */"}</style><img src="a.png">', True),
    ("data attribute", '<div data-id="12" data-label="Total">x</div>', True),
    ("meta content-type", '<meta http-equiv="Content-Type" content="text/html; charset=utf-8">', True),
    ("meta x-ua-compatible", '<meta http-equiv="x-ua-compatible" content="IE=edge">', True),
    ("empty comment", "<!----><p>x</p>", True),
    ("style in html svg sibling", "<svg></svg><style>.a{color:red}</style>", True),
    # raw text and RCDATA: the text up to the end tag is not markup, as in Chrome (a stdlib that reads it as
    # markup would refuse these rows)
    ("title text is not markup", '<title><a href="https://x/y"></title>', True),
    ("textarea text is not markup", '<textarea><a href="https://x/y"></textarea>', True),
    ("xmp text is not markup", '<xmp><a href="https://x/y"></xmp>', True),
    ("iframe text is not markup", '<iframe><a href="https://x/y"></iframe>', True),
    ("noembed text is not markup", '<noembed><a href="https://x/y"></noembed>', True),
    ("noframes text is not markup", '<noframes><a href="https://x/y"></noframes>', True),
    # absolute and root-relative, and paths that leave the folder
    ("root path iframe", '<iframe src="/etc/hostname"></iframe>', False),
    ("root path image", '<img src="/images/a.png">', False),
    ("parent path iframe", '<iframe src="../../../.env"></iframe>', False),
    ("inner parent path", '<img src="a/../../b.png">', False),
    ("anchor to another site", '<a href="https://example.com">link</a>', False),
    ("mailto anchor", '<a href="mailto:hi@example.com">mail</a>', False),
    ("html data anchor", '<a href="data:text/html,x">x</a>', False),
    # decoding: entities, percent, whitespace, control characters, backslash
    ("entity slash", '<img src="&#47;etc/hostname">', False),
    ("entity scheme colon", '<img src="http&colon;//x/y.png">', False),
    ("entity dots", '<iframe src="&#46;&#46;/&#x2e;&#x2e;/x"></iframe>', False),
    ("percent dots", '<iframe src="%2e%2e/%2E%2e/x"></iframe>', False),
    ("percent slash", '<img src="%2Fetc/hostname">', False),
    ("double percent dots", '<iframe src="%252e%252e/x"></iframe>', False),
    ("tab in scheme", '<img src="ht&Tab;tp://x/y.png">', False),
    ("newline in scheme", '<img src="ht\ntp://x/y.png">', False),
    ("control character before scheme", '<img src="\x01 https://x/y.png">', False),
    ("leading space", '<a href=" //x/y">x</a>', False),
    ("backslash host", '<img src="\\\\x\\y.png">', False),
    ("backslash parent", '<iframe src="..\\..\\x"></iframe>', False),
    ("quoted greater-than", '<img alt=">" src="https://x/y.png">', False),
    ("upper-case tag and attribute", '<A HREF="https://x/y">x</A>', False),
    ("javascript href", '<a href="java&#x09;script:alert(1)">x</a>', False),
    ("javascript in a data attribute", '<div data-x="javascript:alert(1)">x</div>', False),
    # tags and attributes that load or navigate
    ("frame", '<frameset><frame src="https://x/y"></frameset>', False),
    ("input image", '<input type="image" src="https://x/y.png">', False),
    ("svg use", '<svg><use href="https://x/y.svg#a"></use></svg>', False),
    ("svg use xlink", '<svg><use xlink:href="//x/y.svg#a"></use></svg>', False),
    ("svg feImage", '<svg><filter><feImage href="https://x/y.png"></feImage></filter></svg>', False),
    ("svg anchor xlink", '<svg><a xlink:href="https://x/y.svg"><text>x</text></a></svg>', False),
    ("svg animate href", '<svg><a><animate attributeName="href" to="https://x/y"></animate></a></svg>', False),
    ("background attribute", '<body background="https://x/y.png">x</body>', False),
    ("table background", '<table><tr><td background="//x/y.png">x</td></tr></table>', False),
    ("meta without a known http-equiv", '<meta http-equiv="set-cookie" content="a=b">', False),
    ("meta refresh", '<meta http-equiv="refresh" content="0;url=https://x/y">', False),
    ("base", '<base href="https://x/">', False),
    ("object codebase", '<object codebase="https://x/" data="a.swf"></object>', False),
    ("html manifest", '<html manifest="https://x/a.appcache"><body>x</body></html>', False),
    ("form action", '<form action="https://x/y"><button>go</button></form>', False),
    ("button formaction", '<form><button formaction="//x/y">go</button></form>', False),
    ("anchor ping", '<a href="a.html" ping="https://x/log">x</a>', False),
    ("link imagesrcset", '<link rel="preload" as="image" imagesrcset="https://x/a.png 1x">', False),
    ("data-src", '<div data-src="https://x/y.png">x</div>', False),
    ("srcdoc", '<iframe srcdoc="<p>x</p>"></iframe>', False),
    ("onclick", '<button onclick="go()">x</button>', False),
    ("onerror", '<img src="a.png" onerror="go()">', False),
    ("onload on svg", '<svg onload="go()"></svg>', False),
    # CSS: escapes, comments, image functions
    ("css escaped url", '<style>.a{background:\\75rl(https://x/y.png)}</style>', False),
    ("css escaped scheme", '<style>.a{background:url(h\\74 tp://x/y.png)}</style>', False),
    ("css escaped slash", '<style>.a{background:url(\\2f etc/hostname)}</style>', False),
    ("css image-set string", '<style>.a{background:image-set("https://x/a.png" 1x)}</style>', False),
    ("css src function", '<style>.a{background:src("//x/a.png")}</style>', False),
    ("style attribute escape", '<div style="background:\\75 rl(//x/y.png)"></div>', False),
    ("style attribute entity", '<div style="background:url(&#47;&#47;x/y.png)"></div>', False),
    # scripts and markup the checker and a browser could read differently
    ("inline script", '<script>document.title = "x"</script>', False),
    ("script with relative src", '<script src="app.js"></script>', False),
    ("upper-case script", '<SCRIPT>go()</SCRIPT>', False),
    ("comment closed by bang", '<!-- a --!><a href="https://x/y">x</a>', False),
    ("cdata section", '<![CDATA[ > <a href="https://x/y">x</a> ]]>', False),
    ("style in svg", '<svg><style>.a{background:url(https://x/y.png)}</style></svg>', False),
    ("style in math", '<math><style><a href="https://x/y"></style></math>', False),
    ("unmatched math end tag before an svg style",
     '<svg></math><style>body{background:url(&#47;abs/path.png)}</style></svg>', False),
    ("style in svg after another svg", '<svg></svg><svg><g><style>x</style></g></svg>', False),
    ("less-than in style text", '<style>.a{content:"<"}</style>', False),
    ("less-than in an unclosed style", '<style>.a{color:red} <a href="https://x/y">', False),
    ("noscript", '<noscript><a href="a.html">x</a></noscript>', False),
    ("noscript with a hidden tag", '<noscript><p title="</noscript><iframe src=/x>"></noscript>', False),
    # each payload hides a reference from the checker unless its guard runs: html.parser reads "<!-->" as the start of a
    # comment that runs to the last "-->", and reads a CSS "\\" + CRLF as a string ended by the LF
    ("abrupt comment hides a frame", '<!--><iframe src="/etc/hostname"></iframe>-->', False),
    ("abrupt comment with a dash hides a frame", '<!---><iframe src="/etc/hostname"></iframe>-->', False),
    ("style text CRLF continues a string", '<style>.a{content:"\\\r\n/*"} .b{background:url(/etc/x.png)} .c{content:"*/"}</style>', False),
    ("style attribute CRLF continues a string", '<div style=\'content:"\\\r\n/*"; background:url(/etc/x.png); x:"*/"\'></div>', False),
    # raw text and RCDATA elements end at their own end tag; what follows is markup
    ("title hides an iframe", '<title><p title="</title><iframe src=/x>">', False),
    ("textarea hides an iframe", '<textarea><p title="</textarea><iframe src=/x>"></textarea>', False),
    ("xmp hides an iframe", '<xmp><p title="</xmp><iframe src=/x>"></xmp>', False),
    ("iframe hides an iframe", '<iframe><p title="</iframe><iframe src=/x>"></iframe>', False),
    ("noembed hides an iframe", '<noembed><p title="</noembed><iframe src=/x>"></noembed>', False),
    ("noframes hides an iframe", '<noframes><p title="</noframes><iframe src=/x>"></noframes>', False),
    ("style text holds an end tag", '<style>/* </style><iframe src=/x> */</style>', False),
    ("nul in a tag", '<im\x00g src="https://x/y.png">', False),
]


@pytest.mark.parametrize("what,html,allowed", ROWS, ids=[what for what, _, _ in ROWS])
def test_a_mockup_is_allowed_or_refused(what, html, allowed):
    if allowed:
        design.check_html(html)
        return
    with pytest.raises(GateError) as e:
        design.check_html(html)
    assert e.value.code == "EXTERNAL_RESOURCE"
    assert "/home" not in e.value.message and "etc/hostname" not in e.value.message  # no value is echoed back


def test_write_mockup_writes_the_text_it_checked(tmp_path, monkeypatch):
    """CRLF and a lone CR become LF before the check, and the file holds that same text."""
    monkeypatch.setattr(render, "render_png", lambda *a, **k: None)
    monkeypatch.setattr(design, "commit_paths", lambda *a, **k: "c")
    monkeypatch.setattr(design, "_ensure_row", lambda *a: None)
    monkeypatch.setattr(design, "current_version", lambda *a: 1)
    monkeypatch.setattr(design.audit, "record", lambda *a, **k: None)
    monkeypatch.setattr(design, "publish", lambda *a, **k: None)

    monkeypatch.setattr(design, "_refuse_closed", lambda *a: None)

    class Conn:
        def execute(self, *a):
            pass

        def commit(self):
            pass

    design.write_mockup(Conn(), None, {"id": "p", "repo_path": str(tmp_path)}, "one",
                        "<p>a\r\nb\rc</p>", actor_type="t", actor_id="t")
    assert (design.vdir(tmp_path, 1) / "one.html").read_bytes() == b"<p>a\nb\nc</p>"


def test_rerender_refuses_a_stored_mockup_that_fails_the_check(tmp_path, monkeypatch):
    """A file that reached the design folder some other way is checked again before any render."""
    d = design.vdir(tmp_path, 1)
    d.mkdir(parents=True)
    (d / "ok.html").write_text("<h1>fine</h1>")
    (d / "bad.html").write_text('<iframe src="../../../.env"></iframe>')
    screens = [{"id": s, "title": s, "file": f"{s}.html", "png": f"{s}.png", "phone_png": f"{s}.phone.png"}
               for s in ("ok", "bad")]
    (d / "screens.yaml").write_text(yaml.safe_dump({"screens": screens}))
    rendered = []
    monkeypatch.setattr(render, "render_png", lambda *a, **k: rendered.append(a))
    with pytest.raises(GateError) as e:
        design.rerender(None, None, {"id": "p", "repo_path": str(tmp_path)}, 1, actor_id="t")
    assert e.value.code == "EXTERNAL_RESOURCE" and e.value.message.startswith("bad: ")
    assert str(tmp_path) not in e.value.message
    assert rendered == []  # nothing was rendered, the ok screen included
