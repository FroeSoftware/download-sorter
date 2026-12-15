"""GUI dialog-window checks: centered movable secondary windows.

Run under a display (Xvfb + a window manager for geometry proof):
    xvfb-run -a python3 -m unittest tests.test_dialog_windows
Skipped automatically when no display or GTK is unavailable.
"""

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "download_sorter.py"
spec = importlib.util.spec_from_file_location("download_sorter", SRC)
ds = importlib.util.module_from_spec(spec)
sys.modules["download_sorter"] = ds
spec.loader.exec_module(ds)


@unittest.skipUnless(
    os.environ.get("DISPLAY") and ds.HAVE_GTK, "needs a display and GTK4"
)
class DialogWindowTest(unittest.TestCase):
    def test_secondary_windows_have_titlebars_and_are_transient_modal(self):
        Gtk = ds.Gtk
        results = {}

        def check(app):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                special = {
                    "downloads": root / "Downloads",
                    "pictures": root / "Pictures",
                    "documents": root / "Documents",
                    "music": root / "Music",
                    "videos": root / "Videos",
                }
                for path in special.values():
                    path.mkdir(parents=True, exist_ok=True)
                settings = ds.default_settings()
                main = ds.MainWindow(
                    app,
                    settings,
                    special,
                    root / "rules.json",
                    root / "last-sort.json",
                )
                main.present()

                warning = ds.WarningWindow(
                    main,
                    "Warning 1 of 2",
                    special["downloads"] / "Archives",
                    ["backup.zip"],
                    "Next in queue: app.deb",
                    lambda _action: None,
                )
                rules = ds.RulesWindow(main, settings, special, lambda: None)

                for name, window in (("warning", warning), ("rules", rules)):
                    results[name] = {
                        "titlebar": window.get_titlebar() is not None,
                        "transient": window.get_transient_for() is main,
                        "modal": window.get_modal(),
                        "destroy_with_parent": window.get_destroy_with_parent(),
                    }
                results["warning_resizable"] = warning.get_resizable()
                results["rules_resizable"] = rules.get_resizable()
                warning.destroy()
                rules.destroy()
                main.destroy()
            app.quit()

        app = Gtk.Application(application_id="io.github.froesoftware.DownloadSorterTest")
        app.connect("activate", check)
        app.run([])

        for name in ("warning", "rules"):
            self.assertTrue(results[name]["titlebar"], f"{name} has no titlebar")
            self.assertTrue(results[name]["transient"], f"{name} not transient")
            self.assertTrue(results[name]["modal"], f"{name} not modal")
            self.assertTrue(
                results[name]["destroy_with_parent"],
                f"{name} does not destroy with parent",
            )
        self.assertFalse(results["warning_resizable"])
        self.assertTrue(results["rules_resizable"])
        print("GUI-DIALOG OK")


if __name__ == "__main__":
    unittest.main()
