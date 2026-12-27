"""The fingerprint of the Discovery documents names the sections that changed since they were read."""

from moshpit.flow import discovery


def write(repo, doc, sections):
    path = discovery.ddir(repo) / f"{doc}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(f"## {discovery.DOCS[doc][k][0]}\n\n{text}\n" for k, text in sections.items()))


def test_changed_sections_are_named_all_or_only_the_ones_asked_for(tmp_path):
    write(tmp_path, "brief", {"goal": "One search.", "scope": "Wiki."})
    seen = discovery.fingerprint(tmp_path)
    assert discovery.changed_since(tmp_path, seen) == []
    assert {len(h) for h in seen.values()} == {64}  # the whole digest: a short one can be matched on purpose

    write(tmp_path, "brief", {"goal": "Two searches.", "scope": "Wiki and mail."})

    assert discovery.changed_since(tmp_path, seen) == ["Goal", "Scope"]
    assert discovery.changed_since(tmp_path, seen, keys=["scope", "users"]) == ["Scope"]
    assert discovery.changed_since(tmp_path, seen, keys=[]) == []
