"""Unit tests for Download Sorter core logic (no display required)."""

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "download_sorter.py"
spec = importlib.util.spec_from_file_location("download_sorter", SRC)
sd = importlib.util.module_from_spec(spec)
sys.modules["download_sorter"] = sd
spec.loader.exec_module(sd)


class DownloadSorterTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        # Localized system folders, as on a non-English Ubuntu install.
        self.special = {
            "pictures": self.root / "Imágenes",
            "documents": self.root / "Documentos",
            "music": self.root / "Música",
            "videos": self.root / "Vídeos",
            "downloads": self.root / "Descargas",
        }
        for path in self.special.values():
            path.mkdir(parents=True)
        self.downloads = self.special["downloads"]
        self.settings = sd.default_settings()
        self.manifest = self.root / "data" / "last-sort.json"
        self.rules_path = self.root / "config" / "rules.json"

    def tearDown(self):
        self._tmp.cleanup()

    def make_file(self, name, content=b"data", folder=None):
        path = (folder or self.downloads) / name
        path.write_bytes(content)
        return path

    def plan(self):
        return sd.scan(self.downloads, self.settings, self.special)

    # 1. Scan + plan mapping, compound extensions, skips -------------------

    def test_scan_maps_extensions_including_tar_gz(self):
        self.make_file("photo.PNG")
        self.make_file("backup.tar.gz")
        self.make_file("song.flac")
        self.make_file("clip.webm")
        self.make_file("notes.md")
        self.make_file("app.AppImage")
        plan = self.plan()
        by_name = {item.source.name: item for item in plan.items}
        self.assertEqual(by_name["photo.PNG"].destination_dir, self.special["pictures"])
        self.assertEqual(
            by_name["backup.tar.gz"].destination_dir, self.downloads / "Archives"
        )
        self.assertEqual(by_name["song.flac"].destination_dir, self.special["music"])
        self.assertEqual(by_name["clip.webm"].destination_dir, self.special["videos"])
        self.assertEqual(by_name["notes.md"].destination_dir, self.special["documents"])
        self.assertEqual(
            by_name["app.AppImage"].destination_dir, self.downloads / "Installers"
        )

    def test_scan_skips_dirs_hidden_and_unknown(self):
        (self.downloads / "a-folder").mkdir()
        (self.downloads / "a-folder" / "nested.png").write_bytes(b"x")
        self.make_file(".hidden.png")
        self.make_file("mystery.xyz")
        self.make_file("real.jpg")
        plan = self.plan()
        self.assertEqual([item.source.name for item in plan.items], ["real.jpg"])

    # 2. Queue dedup --------------------------------------------------------

    def test_queue_dedup_one_warning_per_missing_folder(self):
        self.make_file("one.zip")
        self.make_file("two.zip")
        self.make_file("three.7z")
        self.make_file("photo.png")  # Pictures exists: no warning
        queue = sd.build_creation_queue(self.plan())
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0].destination_dir, self.downloads / "Archives")
        self.assertEqual(len(queue[0].items), 3)

    def test_no_warnings_when_all_destinations_exist(self):
        (self.downloads / "Archives").mkdir()
        self.make_file("one.zip")
        self.make_file("photo.png")
        self.assertEqual(sd.build_creation_queue(self.plan()), [])

    # 3-5. Decisions --------------------------------------------------------

    def test_proceed_creates_folder_and_moves(self):
        self.make_file("one.zip")
        seen = []

        def decide(group, index, total, destination):
            seen.append((index, total, destination))
            return ("proceed", None)

        result = sd.run_sort(self.plan(), self.settings, decide, self.manifest)
        self.assertEqual(len(seen), 1)
        self.assertTrue((self.downloads / "Archives" / "one.zip").exists())
        self.assertEqual(len(result.moved), 1)
        self.assertEqual(result.created_folders, [self.downloads / "Archives"])

    def test_cancel_leaves_files_and_creates_nothing(self):
        self.make_file("one.zip")
        self.make_file("photo.png")

        def decide(group, index, total, destination):
            return ("cancel", None)

        result = sd.run_sort(self.plan(), self.settings, decide, self.manifest)
        self.assertFalse((self.downloads / "Archives").exists())
        self.assertTrue((self.downloads / "one.zip").exists())
        self.assertEqual(len(result.skipped), 1)
        # The rest of the sort still happened.
        self.assertTrue((self.special["pictures"] / "photo.png").exists())

    def test_set_path_moves_to_custom_dir_and_persists_rule(self):
        custom = self.root / "My Zips"
        custom.mkdir()
        self.make_file("one.zip")

        def decide(group, index, total, destination):
            return ("set_path", custom, str(custom))

        def on_set_path(rule_name, stored):
            sd.save_settings(self.settings, self.rules_path)

        result = sd.run_sort(
            self.plan(), self.settings, decide, self.manifest, on_set_path
        )
        self.assertTrue((custom / "one.zip").exists())
        self.assertEqual(len(result.moved), 1)
        loaded = sd.load_settings(self.rules_path)
        self.assertEqual(loaded.rule_named("Archives").destination, str(custom))

    def test_set_path_to_missing_folder_warns_again(self):
        custom = self.root / "brand-new"
        self.make_file("one.zip")
        calls = []

        def decide(group, index, total, destination):
            calls.append(Path(destination))
            if len(calls) == 1:
                return ("set_path", custom, str(custom))
            return ("proceed", None)

        result = sd.run_sort(self.plan(), self.settings, decide, self.manifest)
        self.assertEqual(calls, [self.downloads / "Archives", custom])
        self.assertTrue((custom / "one.zip").exists())
        self.assertEqual(len(result.moved), 1)

    def test_warn_off_creates_silently_without_asking(self):
        self.settings.warn_before_creating = False
        self.make_file("one.zip")

        def decide(group, index, total, destination):
            raise AssertionError("decide must not be called when warnings are off")

        result = sd.run_sort(self.plan(), self.settings, decide, self.manifest)
        self.assertTrue((self.downloads / "Archives" / "one.zip").exists())
        self.assertEqual(len(result.moved), 1)

    # 6. Blocked creation ----------------------------------------------------

    def test_blocked_creation_skips_cleanly_and_rest_sorts(self):
        self.make_file("Archives", content=b"I am a file, not a folder")
        self.make_file("one.zip")
        self.make_file("photo.png")

        def decide(group, index, total, destination):
            return ("proceed", None)

        result = sd.run_sort(self.plan(), self.settings, decide, self.manifest)
        self.assertTrue((self.downloads / "one.zip").exists())
        self.assertEqual(len(result.failed), 1)
        self.assertTrue((self.special["pictures"] / "photo.png").exists())

    # 7. Collisions ------------------------------------------------------------

    def test_collision_default_skip_never_overwrites(self):
        existing = self.make_file("photo.png", b"original", self.special["pictures"])
        self.make_file("photo.png", b"incoming")
        result = sd.run_sort(self.plan(), self.settings, None, self.manifest)
        self.assertEqual(existing.read_bytes(), b"original")
        self.assertTrue((self.downloads / "photo.png").exists())
        self.assertEqual(len(result.skipped), 1)

    def test_collision_rename_produces_numbered_name(self):
        self.settings.collision = "rename"
        self.make_file("photo.png", b"original", self.special["pictures"])
        self.make_file("photo.png", b"incoming")
        result = sd.run_sort(self.plan(), self.settings, None, self.manifest)
        renamed = self.special["pictures"] / "photo (1).png"
        self.assertTrue(renamed.exists())
        self.assertEqual(renamed.read_bytes(), b"incoming")
        self.assertEqual(len(result.moved), 1)

    def test_rename_keeps_compound_extension(self):
        archives = self.downloads / "Archives"
        archives.mkdir()
        self.make_file("backup.tar.gz", b"original", archives)
        self.make_file("backup.tar.gz", b"incoming")
        self.settings.collision = "rename"
        sd.run_sort(self.plan(), self.settings, None, self.manifest)
        self.assertTrue((archives / "backup (1).tar.gz").exists())

    # 8. Undo --------------------------------------------------------------------

    def test_undo_restores_files_removes_created_folders_and_consumes_manifest(self):
        self.make_file("one.zip")
        self.make_file("photo.png")
        sd.run_sort(
            self.plan(),
            self.settings,
            lambda *a: ("proceed", None),
            self.manifest,
        )
        self.assertTrue(self.manifest.exists())
        result = sd.undo_last(self.manifest)
        self.assertTrue((self.downloads / "one.zip").exists())
        self.assertTrue((self.downloads / "photo.png").exists())
        self.assertFalse((self.downloads / "Archives").exists())
        self.assertEqual(len(result.restored), 2)
        self.assertFalse(self.manifest.exists())

    def test_undo_steps_back_through_stacked_sorts(self):
        # Sort 1: a zip (creates Archives). Sort 2: a photo.
        self.make_file("one.zip")
        sd.run_sort(self.plan(), self.settings, None, self.manifest)
        self.make_file("photo.png")
        sd.run_sort(self.plan(), self.settings, None, self.manifest)
        self.assertTrue((self.special["pictures"] / "photo.png").exists())
        self.assertTrue((self.downloads / "Archives" / "one.zip").exists())
        # First Undo reverses only sort 2.
        sd.undo_last(self.manifest)
        self.assertTrue((self.downloads / "photo.png").exists())
        self.assertTrue((self.downloads / "Archives" / "one.zip").exists())
        self.assertTrue(self.manifest.exists())
        # Second Undo reverses sort 1 and removes the created folder.
        sd.undo_last(self.manifest)
        self.assertTrue((self.downloads / "one.zip").exists())
        self.assertFalse((self.downloads / "Archives").exists())
        self.assertFalse(self.manifest.exists())

    def test_undo_with_no_manifest_is_a_no_op(self):
        result = sd.undo_last(self.manifest)
        self.assertEqual(result.restored, [])

    # 9. Token resolution ---------------------------------------------------------

    def test_token_resolution_uses_localized_special_dirs(self):
        resolved = sd.resolve_destination("@pictures", self.special)
        self.assertEqual(resolved, self.root / "Imágenes")
        resolved = sd.resolve_destination("@downloads/Archives", self.special)
        self.assertEqual(resolved, self.root / "Descargas" / "Archives")

    def test_path_to_token_round_trips_system_folders(self):
        self.assertEqual(
            sd.path_to_token(self.special["music"], self.special), "@music"
        )
        self.assertEqual(
            sd.path_to_token(self.downloads / "Archives", self.special),
            "@downloads/Archives",
        )
        custom = self.root / "Elsewhere"
        self.assertEqual(sd.path_to_token(custom, self.special), str(custom))

    def test_parse_user_dirs_reads_localized_names(self):
        user_dirs = self.root / "user-dirs.dirs"
        user_dirs.write_text(
            'XDG_PICTURES_DIR="$HOME/Imágenes"\n'
            'XDG_DOWNLOAD_DIR="$HOME/Descargas"\n',
            encoding="utf-8",
        )
        parsed = sd.parse_user_dirs(user_dirs)
        self.assertEqual(parsed["pictures"], Path.home() / "Imágenes")
        self.assertEqual(parsed["downloads"], Path.home() / "Descargas")

    # 10. Rules round-trip ----------------------------------------------------------

    def test_rules_save_load_round_trip(self):
        self.settings.collision = "rename"
        self.settings.warn_before_creating = False
        self.settings.auto_watch = True
        self.settings.rules.append(sd.Rule("Ebooks", [".epub"], "@documents"))
        sd.save_settings(self.settings, self.rules_path)
        loaded = sd.load_settings(self.rules_path)
        self.assertEqual(loaded.to_dict(), self.settings.to_dict())
        raw = json.loads(self.rules_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["rules"][0]["destination"], "@pictures")

    def test_load_missing_rules_file_gives_defaults(self):
        loaded = sd.load_settings(self.root / "nope.json")
        self.assertEqual(loaded.rule_named("Installers").destination, "@downloads/Installers")

    # Extras -------------------------------------------------------------------------

    def test_version_and_brand_constants(self):
        self.assertEqual(sd.VERSION, "1.0.0")
        self.assertEqual(sd.SITE_URL, "https://froesoftware.github.io/froe.github.io/")
        self.assertEqual(sd.GITHUB_URL, "https://github.com/FroeSoftware")

    def test_display_path_shortens_home(self):
        self.assertEqual(sd.display_path(Path.home() / "Downloads"), "~/Downloads")
        self.assertEqual(sd.display_path(Path("/opt/example")), "/opt/example")
        # The shortened form must parse back to the same folder.
        self.assertEqual(Path("~/Downloads").expanduser(), Path.home() / "Downloads")

    def test_disabled_rule_does_not_match(self):
        self.settings.rule_named("Images").enabled = False
        self.make_file("photo.png")
        self.assertEqual(len(self.plan()), 0)


if __name__ == "__main__":
    unittest.main()
