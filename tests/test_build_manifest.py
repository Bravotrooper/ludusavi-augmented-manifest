from __future__ import annotations

import io
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_manifest as bm  # noqa: E402


def primary_fixture() -> dict:
    return {
        "Alpha": {
            "files": {"<home>/Alpha/save": {"tags": ["save", "config"]}},
            "steam": {"id": 1},
        },
        "Beta": {"steam": {"id": 2}},
        "Delta": {"installDir": {"Delta": {}}},
    }


def additions_fixture() -> dict:
    return {
        "": {
            "files": {
                "<root>/<storeGameId>/pfx/drive_c/users/Public/Documents": {"tags": ["save"]},
                "<root>/<storeGameId>/pfx/drive_c/users/steamuser/Saved Games": {
                    "tags": ["save"],
                    "when": [{"os": "linux"}],
                },
            }
        },
        "Alpha": {
            "files": {
                "<root>/<storeGameId>/pfx/drive_c/users/Public/Documents": {"tags": ["save"]},
                "<root>/<storeGameId>/pfx/drive_c/users/steamuser/Saved Games": {
                    "tags": ["save"],
                    "when": [{"os": "linux"}],
                },
                # Same path the primary already owns, with deliberately different metadata.
                "<home>/Alpha/save": {"tags": ["config"]},
            }
        },
        "Beta": {
            "files": {
                "<root>/<storeGameId>/pfx/drive_c/users/Public/Documents": {"tags": ["save"]},
            }
        },
        "Gamma": {
            "files": {
                "<root>/<storeGameId>/pfx/drive_c/users/Public/Documents": {"tags": ["save"]},
            }
        },
    }


class MergeTests(unittest.TestCase):
    def test_merge_adds_paths_creates_files_and_preserves_primary_metadata(self):
        primary = primary_fixture()
        additions = additions_fixture()
        merged, stats = bm.merge_manifests(primary, additions)

        self.assertEqual(set(merged), {"Alpha", "Beta", "Delta"})
        self.assertNotIn("", merged)
        self.assertNotIn("Gamma", merged)

        alpha_files = merged["Alpha"]["files"]
        self.assertIn("<root>/<storeGameId>/pfx/drive_c/users/Public/Documents", alpha_files)
        self.assertIn("<root>/<storeGameId>/pfx/drive_c/users/steamuser/Saved Games", alpha_files)
        self.assertEqual(
            alpha_files["<home>/Alpha/save"], {"tags": ["save", "config"]}
        )  # primary metadata wins on overlap
        self.assertEqual(merged["Alpha"]["steam"], {"id": 1})

        # Beta had no files map; one is created without disturbing other fields.
        self.assertEqual(
            merged["Beta"]["files"],
            {"<root>/<storeGameId>/pfx/drive_c/users/Public/Documents": {"tags": ["save"]}},
        )
        self.assertEqual(merged["Beta"]["steam"], {"id": 2})
        self.assertEqual(merged["Delta"], {"installDir": {"Delta": {}}})

        self.assertEqual(stats.primary_titles, 3)
        self.assertEqual(stats.addition_titles, 3)
        self.assertEqual(stats.matched_titles, 2)
        self.assertEqual(stats.overlay_paths_seen, 4)
        self.assertEqual(stats.paths_added, 3)
        self.assertEqual(stats.overlapping_paths, 1)
        self.assertEqual(stats.metadata_conflicts, 1)
        self.assertEqual(stats.overlay_only_titles, ["Gamma"])
        self.assertEqual(stats.primary_without_overlay, ["Delta"])

    def test_primary_and_additions_are_not_mutated(self):
        primary = primary_fixture()
        additions = additions_fixture()
        primary_before = yaml.safe_dump(primary, sort_keys=False)
        additions_before = yaml.safe_dump(additions, sort_keys=False)

        merged, _ = bm.merge_manifests(primary, additions)
        merged["Alpha"]["files"]["<home>/Alpha/save"]["tags"].append("mutated")

        self.assertEqual(yaml.safe_dump(primary, sort_keys=False), primary_before)
        self.assertEqual(yaml.safe_dump(additions, sort_keys=False), additions_before)

    def test_merge_is_idempotent(self):
        primary = primary_fixture()
        additions = additions_fixture()
        merged, _ = bm.merge_manifests(primary, additions)
        merged_again, stats = bm.merge_manifests(merged, additions)

        self.assertEqual(merged_again, merged)
        self.assertEqual(stats.paths_added, 0)
        self.assertEqual(stats.overlapping_paths, 4)
        self.assertEqual(stats.metadata_conflicts, 1)

    def test_dump_is_valid_deterministic_and_round_trips(self):
        merged, _ = bm.merge_manifests(primary_fixture(), additions_fixture())
        first = bm.dump_manifest(merged)
        second = bm.dump_manifest(merged)
        self.assertEqual(first, second)
        self.assertTrue(first.startswith("---\n"))
        self.assertEqual(yaml.load(first, Loader=bm.YAML_LOADER), merged)

    def test_invalid_manifests_are_rejected(self):
        with self.assertRaises(bm.ManifestError):
            bm.parse_manifest_bytes(b"[]", source="test")
        with self.assertRaises(bm.ManifestError):
            bm.validate_manifest({"": {"files": {}}}, source="primary")
        with self.assertRaises(bm.ManifestError):
            bm.validate_manifest({"Game": {"files": []}}, source="test")
        with self.assertRaises(bm.ManifestError):
            bm.validate_manifest(
                {"Game": {"files": {"path": "not-a-mapping"}}}, source="test"
            )
        with self.assertRaises(bm.ManifestError):
            bm.parse_manifest_bytes(b"not: [valid", source="test")
        with self.assertRaises(bm.ManifestError):
            bm.parse_manifest_bytes(b"\xff\xfe", source="test")

    def test_additions_template_key_is_optional(self):
        primary = {"Game": {}}
        additions = {"Game": {"files": {"extra/path": {"tags": ["save"]}}}}
        merged, stats = bm.merge_manifests(primary, additions)
        self.assertEqual(merged["Game"]["files"], {"extra/path": {"tags": ["save"]}})
        self.assertNotIn("", merged)
        self.assertEqual(stats.paths_added, 1)


class DiffAndReviewTests(unittest.TestCase):
    def test_diff_identifies_added_removed_and_modified_games(self):
        previous = {
            "Alpha": {"files": {"old": {}, "kept": {"tags": ["save"]}}},
            "Removed": {"steam": {"id": 9}},
            "Modified": {"files": {"old": {}}, "steam": {"id": 5}},
        }
        current = {
            "Alpha": {"files": {"kept": {"tags": ["save"]}, "new": {"tags": ["save"]}}},
            "Added": {"steam": {"id": 8}},
            "Modified": {"files": {}, "steam": {"id": 6}, "gog": {"id": 7}},
        }
        diff = bm.diff_manifests(previous, current)
        self.assertEqual(diff.added_games, ["Added"])
        self.assertEqual(diff.removed_games, ["Removed"])
        self.assertEqual([c.title for c in diff.modified_games], ["Alpha", "Modified"])
        alpha = diff.modified_games[0]
        self.assertEqual(alpha.added_paths, ["new"])
        self.assertEqual(alpha.removed_paths, ["old"])
        modified = diff.modified_games[1]
        self.assertEqual(modified.added_paths, [])
        self.assertEqual(modified.removed_paths, ["old"])
        self.assertEqual(modified.changed_fields, ["gog", "steam"])
        self.assertTrue(diff.changed)

    def test_semantically_identical_manifests_have_no_diff(self):
        manifest = primary_fixture()
        diff = bm.diff_manifests(yaml.safe_load(yaml.safe_dump(manifest)), manifest)
        self.assertFalse(diff.changed)

    def test_pr_body_reports_changes_and_source_hashes(self):
        stats = bm.MergeStats(
            primary_titles=3,
            addition_titles=4,
            matched_titles=2,
            overlay_paths_seen=4,
            paths_added=3,
            overlapping_paths=1,
            metadata_conflicts=1,
            overlay_only_titles=["Gamma"],
            primary_without_overlay=["Delta"],
        )
        previous = {"Alpha": {"files": {"old": {}}}, "Modified": {"steam": {"id": 5}}}
        current = {
            "Alpha": {"files": {"old": {}, "new": {"tags": ["save"]}}},
            "Added": {"steam": {"id": 8}},
            "Modified": {"steam": {"id": 6}},
        }
        diff = bm.diff_manifests(previous, current)
        body = bm.render_pr_body(
            stats=stats,
            diff=diff,
            generated_at="2026-12-30 12:00 UTC",
            primary_url="https://example.test/primary.yaml",
            additions_url="https://example.test/additions.yaml",
            primary_sha256="a" * 64,
            additions_sha256="b" * 64,
            primary_bytes=100,
            additions_bytes=20,
            output_sha256="c" * 64,
        )
        self.assertIn("**3**", body)
        self.assertIn("**2**", body)
        self.assertIn("**3**", body)
        self.assertIn("Added games (1)", body)
        self.assertIn("`Added`", body)
        self.assertIn("### Modified games", body)
        self.assertIn("added `new`", body)
        self.assertIn("https://example.test/primary.yaml", body)
        self.assertIn("a" * 64, body)
        self.assertIn("Overlay-only titles skipped", body)
        self.assertIn("`Gamma`", body)

    def test_pr_body_initial_generation(self):
        stats = bm.MergeStats(primary_titles=1, addition_titles=1, matched_titles=1, paths_added=1)
        body = bm.render_pr_body(
            stats=stats,
            diff=None,
            generated_at="2026-12-30 12:00 UTC",
            primary_url="p",
            additions_url="a",
            primary_sha256="0" * 64,
            additions_sha256="1" * 64,
            primary_bytes=1,
            additions_bytes=1,
            output_sha256="2" * 64,
        )
        self.assertIn("Initial baseline generation", body)


class FetchTests(unittest.TestCase):
    def test_fetch_retries_a_transient_http_error(self):
        calls = {"count": 0}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b"manifest-data"

        def fake_urlopen(request, timeout):
            calls["count"] += 1
            if calls["count"] == 1:
                raise urllib.error.HTTPError(
                    request.full_url, 503, "unavailable", hdrs=None, fp=io.BytesIO(b"")
                )
            return FakeResponse()

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), mock.patch("time.sleep"):
            data = bm.fetch_bytes("https://example.test/manifest.yaml", attempts=3)
        self.assertEqual(data, b"manifest-data")
        self.assertEqual(calls["count"], 2)

    def test_fetch_does_not_retry_a_404(self):
        calls = {"count": 0}

        def fake_urlopen(request, timeout):
            calls["count"] += 1
            raise urllib.error.HTTPError(
                request.full_url, 404, "not found", hdrs=None, fp=io.BytesIO(b"")
            )

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), mock.patch("time.sleep"):
            with self.assertRaises(bm.ManifestError):
                bm.fetch_bytes("https://example.test/missing", attempts=4)
        self.assertEqual(calls["count"], 1)


class BuildEndpointTests(unittest.TestCase):
    def test_build_writes_manifest_and_review_body_from_fetched_bytes(self):
        primary = yaml.safe_dump(primary_fixture(), sort_keys=False).encode()
        additions = yaml.safe_dump(additions_fixture(), sort_keys=False).encode()
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            with mock.patch.object(bm, "fetch_bytes", side_effect=[primary, additions]):
                stats, diff, info = bm.build(
                    primary_url="https://example.test/p.yaml",
                    additions_url="https://example.test/a.yaml",
                    output=tmp / "manifest.yaml",
                    summary=tmp / "pr-body.md",
                    generated_at="2026-12-30 12:00 UTC",
                )
            self.assertEqual(stats.paths_added, 3)
            self.assertIsNone(diff)
            self.assertTrue((tmp / "manifest.yaml").exists())
            self.assertIn("Automated Ludusavi manifest update", (tmp / "pr-body.md").read_text())
            loaded = yaml.load((tmp / "manifest.yaml").read_text(), Loader=bm.YAML_LOADER)
            self.assertIn("Alpha", loaded)
            self.assertEqual(info["paths_added"], 3)


if __name__ == "__main__":
    unittest.main()
