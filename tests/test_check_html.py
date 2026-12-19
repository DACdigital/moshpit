"""check_html: a mockup must be self-contained. Every URL a loading tag, CSS or an inline script would fetch has to be
relative or a data: URL — file://, blob:, javascript:, ftp: and every other scheme fail closed, as does a network call
in an inline script, whose target cannot be proven local. An anchor (<a href>) navigates on a click instead of
fetching when the page loads, so it stays allowed.
"""

import pytest

from moshpit.flow import design
from moshpit.gates.errors import GateError

REFUSED = [
    ("http image", '<img src="https://example.com/a.png">'),
    ("protocol-relative image", '<img src="//example.com/a.png">'),
    ("file script", '<script src="file:///etc/passwd"></script>'),
    ("file iframe", '<iframe src="file:///home/x/page.html"></iframe>'),
    ("file link stylesheet", '<link rel="stylesheet" href="file:///x/y.css">'),
    ("ftp image", '<img src="ftp://x/y.png">'),
    ("blob image", '<img src="blob:https://x/y">'),
    ("javascript image", '<img src="javascript:alert(1)">'),
    ("remote srcset candidate", '<img srcset="a.png 1x, https://x/b.png 2x">'),
    ("file srcset candidate", '<img srcset="a.png 1x, file:///x/b.png 2x">'),
    ("object data", '<object data="https://x/y.pdf"></object>'),
    ("video poster", '<video poster="https://x/p.jpg"></video>'),
    ("css url file", '<style>.a { background: url(file:///x/y.png) }</style>'),
    ("css import string", '<style>@import "//cdn.x/y.css";</style>'),
    ("inline fetch", '<script>fetch("https://x/api")</script>'),
    ("inline fetch relative", '<script>fetch("/api")</script>'),
    ("inline fetch variable", "<script>var u = base + '/api'; fetch(u)</script>"),
    ("inline xhr", '<script>var x = new XMLHttpRequest(); x.open("GET", "/api")</script>'),
    ("inline sendBeacon", '<script>navigator.sendBeacon("/log", data)</script>'),
    ("inline eventsource", '<script>new EventSource("/stream")</script>'),
    ("inline websocket", '<script>new WebSocket("wss://x/y")</script>'),
    ("inline dynamic import", '<script>import("https://x/m.js")</script>'),
    ("inline importscripts", '<script>importScripts("https://x/w.js")</script>'),
]

ALLOWED = [
    ("plain page", "<html><body style='font-family:sans-serif'><h1>Calculator</h1><button>Add</button></body></html>"),
    ("relative image", '<img src="images/a.png">'),
    ("root-relative image", '<img src="/images/a.png">'),
    ("query image", '<img src="a.png?w=1">'),
    ("empty src", '<img src="">'),
    ("data image", '<img src="data:image/png;base64,AAAA">'),
    ("relative link stylesheet", '<link rel="stylesheet" href="styles/a.css">'),
    ("data link stylesheet", '<link rel="stylesheet" href="data:text/css;base64,YQ==">'),
    ("anchor to another site", '<a href="https://example.com">link</a>'),
    ("mailto anchor", '<a href="mailto:hi@example.com">mail</a>'),
    ("inline script without network", '<script>document.getElementById("t").textContent = "hi"</script>'),
    ("relative script", '<script src="app.js"></script>'),
    ("relative video source", '<video><source src="clips/a.mp4" type="video/mp4"></video>'),
    ("css fragment url", '<style>.a{background:url(#grad)}</style>'),
    ("css data url", '<style>.a{background:url(data:image/svg+xml;base64,AA)}</style>'),
    ("relative css import", '<style>@import url("styles/a.css");</style>'),
]


@pytest.mark.parametrize("what,html", REFUSED, ids=[what for what, _ in REFUSED])
def test_a_mockup_that_fetches_from_elsewhere_is_refused(what, html):
    with pytest.raises(GateError) as e:
        design.check_html(html)
    assert e.value.code == "EXTERNAL_RESOURCE"


@pytest.mark.parametrize("what,html", ALLOWED, ids=[what for what, _ in ALLOWED])
def test_a_self_contained_mockup_passes(what, html):
    design.check_html(html)