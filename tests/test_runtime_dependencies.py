"""What a plain install of moshpit brings, without the development group."""

from importlib.metadata import requires


def test_playwright_comes_with_moshpit():
    needed = [r for r in requires("moshpit") or [] if "extra ==" not in r]
    assert any(r.startswith("playwright") for r in needed)  # the builder's browser needs it; no browser is downloaded
