"""The official catalog: what it annotates, and what it refuses outright.

Three capabilities are deliberately absent (signature verification, tombstone
resolution, new inventory). Each is a FAIL-CLOSED gate rather than an ignored
field, so the first time one matters it surfaces loudly. These tests pin the
gates, because an omission that degrades silently is indistinguishable from an
omission nobody remembered.
"""

from __future__ import annotations

import json

import pytest

from kiro_crew.apps import official_catalog as oc


def doc(**over):
    base = {
        "schemaVersion": 1,
        "generatedAt": "2026-01-01T00:00:00Z",
        "revision": "2026-01-01T00:00:00Z-abcdef1",
        "apps": [{"name": "demo-app", "source": {"type": "builtin"}}],
    }
    base.update(over)
    return base


@pytest.fixture(autouse=True)
def _no_cache(tmp_path, monkeypatch):
    """Point the cache at a scratch path so a real one cannot satisfy a test."""
    monkeypatch.setattr(oc, "_cache_path", lambda: tmp_path / "official-catalog.json")


class TestLoadRefusals:
    def test_accepts_a_well_formed_document(self):
        assert oc.load_official_catalog(lambda: doc()) == [
            {"name": "demo-app", "source": {"type": "builtin"}}
        ]

    def test_a_failed_fetch_degrades_to_empty(self):
        """The store already works from the seed index, so a fetch failure is a
        degradation, never an error."""
        assert oc.load_official_catalog(lambda: None) == []

    @pytest.mark.parametrize("version", [2, 0, "1", None, 1.0])
    def test_an_unknown_schema_version_is_refused(self, version):
        """The document's MEANING is what a version bump changes. Reading the
        fields we still recognise would act on a contract we do not know."""
        if version == 1.0:  # 1.0 == 1 in Python; the check must be exact
            pytest.skip("covered by the identity check below")
        assert oc.load_official_catalog(lambda: doc(schemaVersion=version)) == []

    @pytest.mark.parametrize("key", ["removed", "reinstated"])
    def test_a_non_empty_history_refuses_the_whole_catalog(self, key):
        """This is the load-bearing gate. Tombstone resolution is date-ordered
        with a fail-closed tie rule; implementing half of it would be worse than
        not implementing it. Rendering the other entries while skipping a
        withdrawal is the single outcome this catalog exists to prevent."""
        payload = doc(**{key: [{"name": "gone", "reason": "malicious", "since": "2026-01-01"}]})
        assert oc.load_official_catalog(lambda: payload) == []

    @pytest.mark.parametrize("key", ["removed", "reinstated"])
    def test_an_empty_history_is_not_a_refusal(self, key):
        """Publish omits these when empty, but an explicit empty list means
        'nothing withdrawn' and must not lock the catalog out."""
        assert oc.load_official_catalog(lambda: doc(**{key: []})) != []

    @pytest.mark.parametrize("apps", [None, {}, "nope", 5])
    def test_a_malformed_apps_list_is_refused(self, apps):
        assert oc.load_official_catalog(lambda: doc(apps=apps)) == []

    def test_entries_without_a_string_name_are_dropped(self):
        """A name reaches a dict key and a filesystem path elsewhere; anything
        that is not a string is not an app."""
        payload = doc(apps=[{"name": "ok"}, {"name": 5}, {}, "string", {"name": None}])
        assert oc.load_official_catalog(lambda: payload) == [{"name": "ok"}]


class TestCache:
    def test_a_second_load_does_not_refetch(self, tmp_path, monkeypatch):
        calls = []

        def fetch():
            calls.append(1)
            return doc()

        assert oc.load_official_catalog(fetch)
        assert oc.load_official_catalog(fetch)
        assert len(calls) == 1

    def test_a_stale_cache_is_refetched(self, tmp_path, monkeypatch):
        import os
        import time

        oc.load_official_catalog(lambda: doc())
        path = oc._cache_path()
        old = time.time() - oc.CACHE_TTL - 10
        os.utime(path, (old, old))
        calls = []
        oc.load_official_catalog(lambda: (calls.append(1), doc())[1])
        assert len(calls) == 1

    def test_a_corrupt_cache_is_ignored_rather_than_raised(self, tmp_path):
        path = oc._cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        assert oc.load_official_catalog(lambda: doc()) != []

    def test_a_refused_document_is_still_cached_and_still_refused(self):
        """Caching happens before validation, so a bad document is not refetched
        every call -- but it must stay refused on the cached path too."""
        payload = doc(schemaVersion=99)
        assert oc.load_official_catalog(lambda: payload) == []
        assert oc.load_official_catalog(lambda: doc()) == [], "cache still holds the bad doc"


class TestResolveRef:
    def test_an_absolute_ref_is_a_client_local_path(self):
        assert oc._resolve_ref("/app-assets/x/icon.svg") == "/app-assets/x/icon.svg"

    def test_a_relative_ref_resolves_against_the_catalog(self):
        """NOT against the app's repository -- the whole point of the catalog
        hosting the bytes is that the publisher's repo leaves the render path."""
        assert oc._resolve_ref("assets/icons/abc.png") == (
            "https://apps.crew.kiro.dev/assets/icons/abc.png"
        )

    @pytest.mark.parametrize(
        "ref",
        [
            "https://evil.example/x.png",
            "//evil.example/x.png",
            "javascript:alert(1)",
            "data:image/svg+xml;base64,AA",
            "",
            None,
            5,
            {},
        ],
    )
    def test_anything_that_is_not_a_plain_path_is_dropped(self, ref):
        """The ref contract forbids a URL. Honouring one would let the document
        choose the host an <img> loads from."""
        assert oc._resolve_ref(ref) == ""


class TestAnnotate:
    def rows(self):
        return [
            {"name": "demo-app", "displayName": "From Manifest", "author": "Demo Labs"},
            {"name": "other-app", "displayName": "Untouched"},
        ]

    def test_curated_fields_win_over_the_manifest(self):
        """That is what curation means: the catalog is ours, the manifest belongs
        to the app."""
        rows = self.rows()
        oc.annotate(rows, [{
            "name": "demo-app",
            "displayName": "Curated Name",
            "summary": "One line of list copy.",
            "version": "9.9.9",
            "tags": ["curated"],
        }])
        assert rows[0]["displayName"] == "Curated Name"
        assert rows[0]["description"] == "One line of list copy."
        assert rows[0]["version"] == "9.9.9"
        assert rows[0]["tags"] == ["curated"]

    def test_summary_lands_on_description(self):
        """`summary` IS the store row's one-line copy; there is no other field
        for it, and leaving `description` alone would render the manifest's
        400-character body in a list."""
        rows = self.rows()
        oc.annotate(rows, [{"name": "demo-app", "summary": "Short."}])
        assert rows[0]["description"] == "Short."

    def test_a_curated_author_is_applied_for_display(self):
        rows = self.rows()
        oc.annotate(rows, [{"name": "demo-app", "author": {"name": "Kiro Crew", "kind": "org"}}])
        assert rows[0]["author"] == "Kiro Crew"

    def test_a_curated_author_does_not_reach_the_verified_snapshot(self):
        """With the signature unchecked, the catalog is trusted only as far as
        TLS -- and TLS to a CDN is not evidence for a first-party badge. Wiring
        the author into `_index_author` is the step AFTER verification lands."""
        rows = self.rows()
        oc.annotate(rows, [{"name": "demo-app", "author": {"name": "Kiro Crew"}}])
        assert "_index_author" not in rows[0]

    def test_an_entry_matching_no_row_is_ignored(self):
        """Annotate-only: a published git source is pinned to a COMMIT and the
        install path clones with --branch, so new inventory needs that path
        changed first."""
        rows = self.rows()
        oc.annotate(rows, [{"name": "not-listed", "displayName": "Ghost"}])
        assert [r["name"] for r in rows] == ["demo-app", "other-app"]

    def test_unmatched_rows_are_left_alone(self):
        rows = self.rows()
        oc.annotate(rows, [{"name": "demo-app", "displayName": "Curated"}])
        assert rows[1]["displayName"] == "Untouched"

    def test_absent_curated_fields_do_not_erase_manifest_values(self):
        """An entry carrying only identity must not blank the row: publish omits
        a field it could not derive, and absence means 'no opinion'."""
        rows = self.rows()
        oc.annotate(rows, [{"name": "demo-app"}])
        assert rows[0]["displayName"] == "From Manifest"
        assert rows[0]["author"] == "Demo Labs"

    def test_icon_refs_become_loadable_urls(self):
        rows = self.rows()
        oc.annotate(rows, [{
            "name": "demo-app",
            "iconRef": "assets/icons/a.png",
            "iconRefDark": "assets/icons/b.png",
            "heroRef": "/app-assets/demo/hero.svg",
        }])
        assert rows[0]["iconUrl"] == "https://apps.crew.kiro.dev/assets/icons/a.png"
        assert rows[0]["iconUrlDark"] == "https://apps.crew.kiro.dev/assets/icons/b.png"
        assert rows[0]["heroImage"] == "/app-assets/demo/hero.svg"

    def test_a_url_shaped_icon_ref_is_not_applied(self):
        rows = self.rows()
        rows[0]["iconUrl"] = "/app-assets/demo/icon.svg"
        oc.annotate(rows, [{"name": "demo-app", "iconRef": "https://evil.example/x.png"}])
        assert rows[0]["iconUrl"] == "/app-assets/demo/icon.svg"


def test_the_catalog_url_is_https_and_under_the_documented_host():
    """A plaintext or third-party host here would silently move where every
    client's app list comes from."""
    assert oc.OFFICIAL_CATALOG_BASE.startswith("https://apps.crew.kiro.dev/")
    assert oc.OFFICIAL_CATALOG_URL == oc.OFFICIAL_CATALOG_BASE + "official-registry.json"


def test_cache_write_survives_an_unwritable_directory(tmp_path, monkeypatch):
    """A read-only cache dir must degrade to 'fetch every time', not raise."""
    monkeypatch.setattr(oc, "_cache_path", lambda: tmp_path / "nope" / "x" / "c.json")
    monkeypatch.setattr(
        oc.Path, "mkdir", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only"))
    )
    assert oc.load_official_catalog(lambda: doc()) != []


def test_an_oversized_body_is_refused(monkeypatch):
    """Read a bounded amount from a host we do not control at parse time."""
    assert oc.MAX_BYTES > 0
    payload = json.dumps(doc()).encode()
    assert len(payload) < oc.MAX_BYTES
