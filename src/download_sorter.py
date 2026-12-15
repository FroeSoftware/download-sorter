#!/usr/bin/env python3
"""Download Sorter — a small, native Ubuntu app that tidies your Downloads folder.

Scan a folder, preview exactly where every file will go, and organize with
one click. Folders that need creating trigger a queued warning first
(Proceed / Cancel / Set Path). Every sort can be undone.

The core logic in this module (rules, scanning, planning, the creation
queue, executing a sort, undo) needs no display and is covered by the
unit tests in tests/. The GTK4 interface is defined at the bottom and is
only built when GTK is available.
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

VERSION = "1.0.0"
APP_NAME = "Download Sorter"
APP_ID = "io.github.froesoftware.DownloadSorter"
SITE_URL = "https://froesoftware.github.io/froe.github.io/"
GITHUB_URL = "https://github.com/FroeSoftware"

# ---------------------------------------------------------------------------
# Optional GTK / GLib. The core must import cleanly without them (tests).
# ---------------------------------------------------------------------------

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk, Gio, GLib, Gtk

    HAVE_GTK = True
except Exception:  # pragma: no cover - exercised on machines without GTK
    gi = None
    Gdk = Gio = GLib = Gtk = None
    HAVE_GTK = False
    try:
        import gi as _gi

        from gi.repository import GLib as _GLib

        GLib = _GLib
    except Exception:
        GLib = None


# ---------------------------------------------------------------------------
# Special (system) folders.
#
# Ubuntu localizes and lets users rename Pictures, Music, Downloads, ...
# so destinations are stored as tokens ("@pictures") and resolved at
# runtime through the system's own directory config. English folder names
# are only a last-resort fallback when nothing is configured.
# ---------------------------------------------------------------------------

TOKEN_NAMES = ("pictures", "documents", "music", "videos", "downloads")

_FALLBACK_NAMES = {
    "pictures": "Pictures",
    "documents": "Documents",
    "music": "Music",
    "videos": "Videos",
    "downloads": "Downloads",
}

_XDG_KEYS = {
    "pictures": "XDG_PICTURES_DIR",
    "documents": "XDG_DOCUMENTS_DIR",
    "music": "XDG_MUSIC_DIR",
    "videos": "XDG_VIDEOS_DIR",
    "downloads": "XDG_DOWNLOAD_DIR",
}


def _glib_special_dir(token):
    """Ask GLib for a system folder; return None when unavailable."""
    if GLib is None:
        return None
    mapping = {
        "pictures": GLib.UserDirectory.DIRECTORY_PICTURES,
        "documents": GLib.UserDirectory.DIRECTORY_DOCUMENTS,
        "music": GLib.UserDirectory.DIRECTORY_MUSIC,
        "videos": GLib.UserDirectory.DIRECTORY_VIDEOS,
        "downloads": GLib.UserDirectory.DIRECTORY_DOWNLOAD,
    }
    try:
        value = GLib.get_user_special_dir(mapping[token])
    except Exception:
        return None
    return Path(value) if value else None


def parse_user_dirs(user_dirs_file):
    """Parse ~/.config/user-dirs.dirs into a token -> Path dict.

    Used as a fallback when GLib is unavailable, and directly testable.
    """
    result = {}
    try:
        lines = Path(user_dirs_file).read_text(encoding="utf-8").splitlines()
    except OSError:
        return result
    home = Path.home()
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw = line.partition("=")
        raw = raw.strip().strip('"')
        for token, xdg_key in _XDG_KEYS.items():
            if key.strip() == xdg_key:
                result[token] = Path(raw.replace("$HOME", str(home))).expanduser()
    return result


def get_special_dirs(user_dirs_file=None):
    """Resolve every system folder token to a real Path.

    Order: GLib (reads the system directory config), then a direct parse
    of user-dirs.dirs, then ~/Pictures-style fallbacks.
    """
    if user_dirs_file is None:
        config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        user_dirs_file = config_home / "user-dirs.dirs"
    parsed = parse_user_dirs(user_dirs_file)
    dirs = {}
    for token in TOKEN_NAMES:
        dirs[token] = (
            _glib_special_dir(token)
            or parsed.get(token)
            or (Path.home() / _FALLBACK_NAMES[token])
        )
    return dirs


def resolve_destination(destination, special_dirs):
    """Turn a stored destination (token or absolute path) into a Path."""
    text = str(destination)
    if text.startswith("@"):
        token, _, rest = text[1:].partition("/")
        base = special_dirs.get(token) or (Path.home() / _FALLBACK_NAMES.get(token, token))
        return Path(base) / rest if rest else Path(base)
    return Path(text).expanduser()


def path_to_token(path, special_dirs):
    """Store a picked folder relocatably when it matches a system folder.

    A folder equal to a system folder becomes "@pictures" etc.; a direct
    subfolder of Downloads becomes "@downloads/Archives". Anything else
    is stored as an absolute path.
    """
    path = Path(path)
    for token in TOKEN_NAMES:
        base = special_dirs.get(token)
        if base is not None and path == Path(base):
            return "@" + token
    downloads = special_dirs.get("downloads")
    if downloads is not None and path.parent == Path(downloads):
        return "@downloads/" + path.name
    return str(path)


def config_dir():
    if GLib is not None:
        return Path(GLib.get_user_config_dir()) / "download-sorter"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "download-sorter"


def data_dir():
    if GLib is not None:
        return Path(GLib.get_user_data_dir()) / "download-sorter"
    return (
        Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
        / "download-sorter"
    )


def default_rules_path():
    return config_dir() / "rules.json"


def default_manifest_path():
    return data_dir() / "last-sort.json"


# ---------------------------------------------------------------------------
# Rules and settings
# ---------------------------------------------------------------------------

COMPOUND_EXTENSIONS = (".tar.gz", ".tar.bz2", ".tar.xz")


def file_extension(filename):
    """Lowercase extension, keeping compound ones like .tar.gz together."""
    lower = filename.lower()
    for compound in COMPOUND_EXTENSIONS:
        if lower.endswith(compound):
            return compound
    return Path(lower).suffix


def normalize_extension(text):
    text = text.strip().lower()
    if not text:
        return ""
    return text if text.startswith(".") else "." + text


@dataclass
class Rule:
    name: str
    extensions: list
    destination: str  # token ("@pictures", "@downloads/Archives") or abs path
    enabled: bool = True

    def matches(self, filename):
        return self.enabled and file_extension(filename) in self.extensions

    def to_dict(self):
        return {
            "name": self.name,
            "extensions": list(self.extensions),
            "destination": self.destination,
            "enabled": self.enabled,
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            name=str(data.get("name", "Rule")),
            extensions=[normalize_extension(e) for e in data.get("extensions", []) if e],
            destination=str(data.get("destination", "@downloads")),
            enabled=bool(data.get("enabled", True)),
        )


@dataclass
class Settings:
    rules: list = field(default_factory=list)
    collision: str = "skip"  # "skip" or "rename"
    warn_before_creating: bool = True
    auto_watch: bool = False
    window_width: int = 880
    window_height: int = 620

    def to_dict(self):
        return {
            "version": 1,
            "rules": [r.to_dict() for r in self.rules],
            "collision": self.collision,
            "warn_before_creating": self.warn_before_creating,
            "auto_watch": self.auto_watch,
            "window_width": self.window_width,
            "window_height": self.window_height,
        }

    @classmethod
    def from_dict(cls, data):
        settings = cls(
            rules=[Rule.from_dict(r) for r in data.get("rules", [])],
            collision=data.get("collision", "skip")
            if data.get("collision") in ("skip", "rename")
            else "skip",
            warn_before_creating=bool(data.get("warn_before_creating", True)),
            auto_watch=bool(data.get("auto_watch", False)),
            window_width=int(data.get("window_width", 880) or 880),
            window_height=int(data.get("window_height", 620) or 620),
        )
        return settings

    def rule_named(self, name):
        for rule in self.rules:
            if rule.name == name:
                return rule
        return None


def default_settings():
    return Settings(
        rules=[
            Rule("Images", [".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"], "@pictures"),
            Rule("Documents", [".pdf", ".docx", ".odt", ".txt", ".md"], "@documents"),
            Rule("Music", [".mp3", ".flac", ".ogg", ".wav"], "@music"),
            Rule("Videos", [".mp4", ".mkv", ".webm", ".mov"], "@videos"),
            Rule("Archives", [".zip", ".tar.gz", ".7z", ".rar"], "@downloads/Archives"),
            Rule("Installers", [".deb", ".iso", ".appimage"], "@downloads/Installers"),
        ]
    )


def load_settings(path=None):
    path = Path(path) if path else default_rules_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        settings = Settings.from_dict(data)
        if not settings.rules:
            settings.rules = default_settings().rules
        return settings
    except (OSError, ValueError, TypeError):
        return default_settings()


def save_settings(settings, path=None):
    path = Path(path) if path else default_rules_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings.to_dict(), indent=2) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Scanning and planning (no moves happen here)
# ---------------------------------------------------------------------------


@dataclass
class PlanItem:
    source: Path
    rule_name: str
    destination_dir: Path
    destination_stored: str
    size: int

    @property
    def will_create(self):
        return not self.destination_dir.is_dir()

    @property
    def target(self):
        return self.destination_dir / self.source.name


@dataclass
class Plan:
    source_dir: Path
    items: list = field(default_factory=list)
    ignored: list = field(default_factory=list)  # (path, reason) not sorted

    def __len__(self):
        return len(self.items)


def scan(source_dir, settings, special_dirs):
    """Build a sort plan for the top level of source_dir. Moves nothing.

    Skips directories, hidden files, files with no matching enabled rule,
    and files already sitting in their destination folder.
    """
    source_dir = Path(source_dir)
    plan = Plan(source_dir=source_dir)
    if not source_dir.is_dir():
        return plan
    rule_order = {rule.name: i for i, rule in enumerate(settings.rules)}
    for entry in sorted(source_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith("."):
            plan.ignored.append((entry, "hidden file"))
            continue
        if not entry.is_file():
            plan.ignored.append((entry, "not a regular file"))
            continue
        matched = None
        for rule in settings.rules:
            if rule.matches(entry.name):
                matched = rule
                break
        if matched is None:
            plan.ignored.append((entry, "no matching rule"))
            continue
        destination = resolve_destination(matched.destination, special_dirs)
        if destination == source_dir:
            plan.ignored.append((entry, "already in its destination folder"))
            continue
        try:
            size = entry.stat().st_size
        except OSError:
            size = 0
        plan.items.append(
            PlanItem(
                source=entry,
                rule_name=matched.name,
                destination_dir=destination,
                destination_stored=matched.destination,
                size=size,
            )
        )
    plan.items.sort(key=lambda item: (rule_order.get(item.rule_name, 999), item.source.name.lower()))
    return plan


@dataclass
class Group:
    """All planned files heading to one destination folder."""

    destination_dir: Path
    destination_stored: str
    rule_names: list
    items: list

    @property
    def needs_creation(self):
        return not self.destination_dir.is_dir()

    @property
    def key(self):
        return str(self.destination_dir)


def group_plan(plan):
    """Group plan items by destination, in preview (plan) order."""
    groups = []
    by_key = {}
    for item in plan.items:
        key = str(item.destination_dir)
        if key not in by_key:
            group = Group(
                destination_dir=item.destination_dir,
                destination_stored=item.destination_stored,
                rule_names=[],
                items=[],
            )
            by_key[key] = group
            groups.append(group)
        group = by_key[key]
        group.items.append(item)
        if item.rule_name not in group.rule_names:
            group.rule_names.append(item.rule_name)
    return groups


def build_creation_queue(plan):
    """One entry per missing destination folder, deduped, preview order.

    This is the warning queue: warnings trigger only for folders that
    need creating, never per file.
    """
    return [group for group in group_plan(plan) if group.needs_creation]


def human_size(num_bytes):
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


# ---------------------------------------------------------------------------
# Executing a sort
# ---------------------------------------------------------------------------


@dataclass
class SortResult:
    moved: list = field(default_factory=list)  # (source, target)
    skipped: list = field(default_factory=list)  # (source, reason)
    failed: list = field(default_factory=list)  # (source, reason)
    created_folders: list = field(default_factory=list)

    def summary(self):
        return (
            f"Moved {len(self.moved)}, skipped {len(self.skipped)}, "
            f"failed {len(self.failed)}."
        )


def unique_target(target):
    """Return a non-existing target like 'name (1).ext' (never overwrite)."""
    target = Path(target)
    if not target.exists():
        return target
    ext = file_extension(target.name)
    stem = target.name[: -len(ext)] if ext else target.name
    counter = 1
    while True:
        candidate = target.with_name(f"{stem} ({counter}){ext}")
        if not candidate.exists():
            return candidate
        counter += 1


def move_group_items(items, destination_dir, settings, result):
    """Move one group's files into an existing destination folder."""
    for item in items:
        target = Path(destination_dir) / item.source.name
        if target.exists():
            if settings.collision == "rename":
                target = unique_target(target)
            else:
                result.skipped.append((item.source, "a file with this name already exists there"))
                continue
        try:
            shutil.move(str(item.source), str(target))
            result.moved.append((item.source, target))
        except OSError as exc:
            result.failed.append((item.source, f"could not move: {exc.strerror or exc}"))


def ensure_folder(destination_dir, result):
    """Create a destination folder. Returns True when it is usable.

    A blocked creation (a regular file with that name, permission error)
    returns False and records nothing fatal: callers skip that group.
    """
    destination_dir = Path(destination_dir)
    if destination_dir.is_dir():
        return True
    try:
        destination_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    if destination_dir.is_dir():
        result.created_folders.append(destination_dir)
        return True
    return False


def _load_manifest_stack(manifest_path):
    """Return the list of recorded sorts (oldest first); [] when none.

    Understands both the current stacked format and the original
    single-sort format, so old manifests keep working.
    """
    try:
        payload = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(payload.get("sorts"), list):
        return [s for s in payload["sorts"] if isinstance(s, dict)]
    if payload.get("moves"):
        return [payload]
    return []


def write_manifest(result, manifest_path):
    """Append a sort to the undo stack (for a sort that moved a file).

    Undo Last steps back through the stack one sort at a time, so
    several sorts in a row can each be undone in reverse order.
    """
    if not result.moved:
        return None
    manifest_path = Path(manifest_path)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    sorts = _load_manifest_stack(manifest_path)
    sorts.append(
        {
            "app_version": VERSION,
            "moves": [
                {"from": str(source), "to": str(target)}
                for source, target in result.moved
            ],
            "created_folders": [str(p) for p in result.created_folders],
        }
    )
    payload = {"version": 2, "sorts": sorts}
    manifest_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return manifest_path


def run_sort(plan, settings, decide=None, manifest_path=None, on_set_path=None):
    """Execute a plan, asking `decide` about each folder creation.

    decide(group, index, total) must return one of:
      ("proceed", None)
      ("cancel", None)
      ("set_path", new_destination_dir, stored_destination_string)

    It is only called when a destination folder needs creating and
    settings.warn_before_creating is on. A set_path to a folder that
    also needs creating loops back through decide for the new path.
    on_set_path(rule_name, stored_destination) persists the new rule.
    """
    result = SortResult()
    groups = group_plan(plan)
    creation_groups = [g for g in groups if g.needs_creation]
    total_warnings = len(creation_groups)
    warning_index = 0

    for group in groups:
        destination = group.destination_dir
        stored = group.destination_stored

        if group.needs_creation:
            warning_index += 1
            index = warning_index
            total = total_warnings
            attempts = 0
            skipped_group = False
            while not Path(destination).is_dir():
                attempts += 1
                if attempts > 10:
                    skipped_group = True
                    break
                if settings.warn_before_creating and decide is not None:
                    decision = decide(group, index, total, destination)
                else:
                    decision = ("proceed", None)
                action = decision[0]
                if action == "cancel":
                    for item in group.items:
                        result.skipped.append(
                            (item.source, "folder creation cancelled")
                        )
                    skipped_group = True
                    break
                if action == "set_path":
                    destination = Path(decision[1])
                    stored = decision[2] if len(decision) > 2 else str(destination)
                    for rule_name in group.rule_names:
                        rule = settings.rule_named(rule_name)
                        if rule is not None:
                            rule.destination = stored
                        if on_set_path is not None:
                            on_set_path(rule_name, stored)
                    continue  # re-check: the new path may need its own warning
                # proceed
                if not ensure_folder(destination, result):
                    for item in group.items:
                        result.failed.append(
                            (item.source, "could not create the destination folder")
                        )
                    skipped_group = True
                break
            if skipped_group:
                continue

        move_group_items(group.items, destination, settings, result)

    if manifest_path is not None:
        write_manifest(result, manifest_path)
    return result


# ---------------------------------------------------------------------------
# Undo
# ---------------------------------------------------------------------------


@dataclass
class UndoResult:
    restored: list = field(default_factory=list)  # (moved_file, original)
    skipped: list = field(default_factory=list)  # (path, reason)
    removed_folders: list = field(default_factory=list)

    def summary(self):
        return f"Restored {len(self.restored)}, skipped {len(self.skipped)}."


def undo_last(manifest_path):
    """Reverse the last sort recorded in the manifest.

    Never overwrites: if the original spot is occupied again, that file
    is skipped and stays in the manifest for a later retry. Folders the
    sort created are removed when empty. A fully successful undo
    consumes (deletes) the manifest.
    """
    result = UndoResult()
    manifest_path = Path(manifest_path)
    sorts = _load_manifest_stack(manifest_path)
    if not sorts:
        return result
    payload = sorts[-1]
    remaining = []
    for move in reversed(payload.get("moves", [])):
        original = Path(move["from"])
        current = Path(move["to"])
        if not current.exists():
            result.skipped.append((current, "file no longer exists"))
            continue
        if original.exists():
            result.skipped.append((current, "original location is occupied"))
            remaining.append(move)
            continue
        try:
            original.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(current), str(original))
            result.restored.append((current, original))
        except OSError as exc:
            result.skipped.append((current, f"could not restore: {exc.strerror or exc}"))
            remaining.append(move)
    for folder in payload.get("created_folders", []):
        folder = Path(folder)
        try:
            folder.rmdir()
            result.removed_folders.append(folder)
        except OSError:
            pass  # not empty or already gone: leave it
    if remaining:
        # This sort is only partly undone: keep it on top of the stack
        # with just the moves that are still waiting.
        payload["moves"] = list(reversed(remaining))
        sorts[-1] = payload
    else:
        sorts.pop()
    if sorts:
        manifest_path.write_text(
            json.dumps({"version": 2, "sorts": sorts}, indent=2) + "\n",
            encoding="utf-8",
        )
    else:
        try:
            manifest_path.unlink()
        except OSError:
            pass
    return result


# ---------------------------------------------------------------------------
# GTK4 interface (only defined when GTK is available)
# ---------------------------------------------------------------------------


def display_path(path):
    """Show a path with ~ for the home folder, like Ubuntu file dialogs."""
    path = Path(path)
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


if HAVE_GTK:

    def make_dialog_header(title):
        """Draggable titlebar for secondary windows.

        Every secondary window gets its own HeaderBar so it is a real,
        movable top-level window. Combined with transient-for + modal,
        Ubuntu's compositor centers it over its parent window.
        """
        header = Gtk.HeaderBar()
        header.set_show_title_buttons(True)
        title_label = Gtk.Label(label=title)
        title_label.add_css_class("title")
        header.set_title_widget(title_label)
        return header

    class WarningWindow(Gtk.Window):
        """One queued folder-creation warning: Proceed / Cancel / Set Path."""

        def __init__(self, parent, counter_text, destination, waiting_names, next_text, on_decision):
            super().__init__(title="Create a new folder?")
            self.set_titlebar(make_dialog_header("Create a new folder?"))
            self.set_transient_for(parent)
            self.set_modal(True)
            self.set_destroy_with_parent(True)
            self.set_resizable(False)
            self._on_decision = on_decision
            self._decided = False

            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            box.set_margin_top(16)
            box.set_margin_bottom(16)
            box.set_margin_start(16)
            box.set_margin_end(16)
            self.set_child(box)

            counter = Gtk.Label(label=counter_text)
            counter.add_css_class("dim-label")
            counter.set_halign(Gtk.Align.START)
            box.append(counter)

            body_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            icon = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
            icon.set_icon_size(Gtk.IconSize.LARGE)
            icon.set_valign(Gtk.Align.START)
            body_row.append(icon)
            body = Gtk.Label(
                label=(
                    f"The sorter is about to create {display_path(destination)} "
                    "because it does not exist yet."
                )
            )
            body.set_wrap(True)
            body.set_halign(Gtk.Align.START)
            body.set_xalign(0)
            body.set_hexpand(True)
            body_row.append(body)
            box.append(body_row)

            waiting = waiting_names[0]
            if len(waiting_names) > 1:
                waiting += f" and {len(waiting_names) - 1} more file(s)"
            detail = Gtk.Label(label=f"Waiting: {waiting}\n{next_text}")
            detail.set_wrap(True)
            detail.set_halign(Gtk.Align.START)
            detail.set_xalign(0)
            detail.add_css_class("dim-label")
            box.append(detail)

            buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            buttons.set_halign(Gtk.Align.END)
            proceed = Gtk.Button(label="Proceed")
            proceed.add_css_class("suggested-action")
            proceed.connect("clicked", lambda *_: self._decide("proceed"))
            cancel = Gtk.Button(label="Cancel")
            cancel.connect("clicked", lambda *_: self._decide("cancel"))
            set_path = Gtk.Button(label="Set Path")
            set_path.connect("clicked", lambda *_: self._decide("set_path"))
            buttons.append(set_path)
            buttons.append(cancel)
            buttons.append(proceed)
            box.append(buttons)
            # Kept as attributes so the scripted tour can press them.
            self.proceed_button = proceed
            self.cancel_button = cancel
            self.set_path_button = set_path

            self.connect("close-request", self._on_close_request)

        def _decide(self, action):
            if self._decided:
                return
            self._decided = True
            self.destroy()
            self._on_decision(action)

        def _on_close_request(self, *_args):
            # Closing the warning counts as Cancel for this folder only.
            self._decide("cancel")
            return True

    class RulesWindow(Gtk.Window):
        """Permanent settings: rules, collision behavior, toggles."""

        def __init__(self, parent, settings, special_dirs, on_saved):
            super().__init__(title="Rules")
            self.set_titlebar(make_dialog_header("Rules"))
            self.set_transient_for(parent)
            self.set_modal(True)
            self.set_destroy_with_parent(True)
            self.set_default_size(760, 520)
            self.set_resizable(True)
            self.settings = settings
            self.special_dirs = special_dirs
            self.on_saved = on_saved

            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            box.set_margin_top(12)
            box.set_margin_bottom(12)
            box.set_margin_start(12)
            box.set_margin_end(12)
            self.set_child(box)

            intro = Gtk.Label(
                label="Where each file type goes. Changes save automatically."
            )
            intro.add_css_class("dim-label")
            intro.set_halign(Gtk.Align.START)
            box.append(intro)

            self.store = Gtk.ListStore(str, str, str, bool)
            self.tree = Gtk.TreeView(model=self.store)
            self.tree.set_vexpand(True)
            for title, column in (("Type", 0), ("Extensions", 1), ("Destination", 2)):
                renderer = Gtk.CellRendererText()
                self.tree.append_column(
                    Gtk.TreeViewColumn(title, renderer, text=column)
                )
            toggle = Gtk.CellRendererToggle()
            toggle.connect("toggled", self._on_toggle)
            self.tree.append_column(Gtk.TreeViewColumn("On", toggle, active=3))
            scrolled = Gtk.ScrolledWindow()
            scrolled.set_child(self.tree)
            scrolled.set_vexpand(True)
            box.append(scrolled)

            rule_buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            edit = Gtk.Button(label="Edit Destination")
            edit.connect("clicked", self._on_edit_destination)
            add = Gtk.Button(label="Add Rule")
            add.connect("clicked", self._on_add_rule)
            reset = Gtk.Button(label="Reset Defaults")
            reset.connect("clicked", self._on_reset)
            rule_buttons.append(edit)
            rule_buttons.append(add)
            rule_buttons.append(reset)
            box.append(rule_buttons)
            self.edit_button = edit
            self.add_button = add
            self.reset_button = reset

            grid = Gtk.Grid(column_spacing=12, row_spacing=8)
            grid.attach(Gtk.Label(label="If a file name already exists:"), 0, 0, 1, 1)
            self.collision_combo = Gtk.ComboBoxText()
            self.collision_combo.append("skip", "Skip it (never overwrite)")
            self.collision_combo.append("rename", "Auto-rename to name (1).ext")
            self.collision_combo.set_active_id(settings.collision)
            self.collision_combo.connect("changed", self._on_collision_changed)
            grid.attach(self.collision_combo, 1, 0, 1, 1)

            grid.attach(Gtk.Label(label="Warn before creating folders:"), 0, 1, 1, 1)
            self.warn_switch = Gtk.Switch()
            self.warn_switch.set_active(settings.warn_before_creating)
            self.warn_switch.set_halign(Gtk.Align.START)
            self.warn_switch.connect("notify::active", self._on_warn_toggled)
            grid.attach(self.warn_switch, 1, 1, 1, 1)

            grid.attach(Gtk.Label(label="Auto-watch the source folder:"), 0, 2, 1, 1)
            self.watch_switch = Gtk.Switch()
            self.watch_switch.set_active(settings.auto_watch)
            self.watch_switch.set_halign(Gtk.Align.START)
            self.watch_switch.connect("notify::active", self._on_watch_toggled)
            grid.attach(self.watch_switch, 1, 2, 1, 1)
            box.append(grid)

            close = Gtk.Button(label="Close")
            close.set_halign(Gtk.Align.END)
            close.connect("clicked", lambda *_: self.destroy())
            box.append(close)
            self.close_button = close

            self._refresh()

        def _refresh(self):
            self.store.clear()
            for rule in self.settings.rules:
                destination = resolve_destination(rule.destination, self.special_dirs)
                self.store.append(
                    [
                        rule.name,
                        " ".join(rule.extensions),
                        display_path(destination),
                        rule.enabled,
                    ]
                )

        def _save(self):
            self.on_saved()
            self._refresh()

        def _selected_rule(self):
            model, tree_iter = self.tree.get_selection().get_selected()
            if tree_iter is None:
                return None
            index = model.get_path(tree_iter).get_indices()[0]
            return self.settings.rules[index]

        def _on_toggle(self, _renderer, path):
            index = int(path)
            rule = self.settings.rules[index]
            rule.enabled = not rule.enabled
            self._save()

        def select_rule_by_name(self, name):
            """Select a rule row by name (used by the scripted tour)."""
            for index, rule in enumerate(self.settings.rules):
                if rule.name == name:
                    self.tree.get_selection().select_path(
                        Gtk.TreePath.new_from_indices([index])
                    )
                    return True
            return False

        def _pick_folder(self, title, callback):
            if getattr(self, "tour_mode", False):
                tour_pick_folder(self, title, callback)
                return
            dialog = Gtk.FileDialog(title=title, modal=True)

            def done(dlg, result):
                try:
                    chosen = dlg.select_folder_finish(result)
                except Exception:
                    return
                if chosen is not None and chosen.get_path():
                    callback(Path(chosen.get_path()))

            dialog.select_folder(self, None, done)

        def _on_edit_destination(self, *_args):
            rule = self._selected_rule()
            if rule is None:
                return

            def chosen(path):
                rule.destination = path_to_token(path, self.special_dirs)
                self._save()

            self._pick_folder(f"Destination for {rule.name}", chosen)

        def _on_add_rule(self, *_args):
            dialog = Gtk.Window(title="Add Rule")
            dialog.set_titlebar(make_dialog_header("Add Rule"))
            dialog.set_transient_for(self)
            dialog.set_modal(True)
            dialog.set_destroy_with_parent(True)
            dialog.set_resizable(False)
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            box.set_margin_top(14)
            box.set_margin_bottom(14)
            box.set_margin_start(14)
            box.set_margin_end(14)
            dialog.set_child(box)

            name_entry = Gtk.Entry(placeholder_text="Name, e.g. Ebooks")
            ext_entry = Gtk.Entry(placeholder_text="Extensions, e.g. .epub .mobi")
            dest_entry = Gtk.Entry(placeholder_text="Destination folder")
            for label_text, entry in (
                ("Name", name_entry),
                ("Extensions", ext_entry),
                ("Destination", dest_entry),
            ):
                box.append(Gtk.Label(label=label_text, halign=Gtk.Align.START))
                box.append(entry)

            browse = Gtk.Button(label="Browse for destination")
            browse.connect(
                "clicked",
                lambda *_: self._pick_folder(
                    "Destination folder",
                    lambda p: dest_entry.set_text(str(p)),
                ),
            )
            box.append(browse)

            buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            buttons.set_halign(Gtk.Align.END)
            cancel = Gtk.Button(label="Cancel")
            cancel.connect("clicked", lambda *_: dialog.destroy())
            add = Gtk.Button(label="Add")
            add.add_css_class("suggested-action")

            def do_add(*_a):
                name = name_entry.get_text().strip()
                extensions = [
                    normalize_extension(part)
                    for part in ext_entry.get_text().replace(",", " ").split()
                ]
                extensions = [e for e in extensions if e]
                destination = dest_entry.get_text().strip()
                if not name or not extensions or not destination:
                    return
                self.settings.rules.append(
                    Rule(
                        name,
                        extensions,
                        path_to_token(Path(destination), self.special_dirs),
                    )
                )
                self._save()
                dialog.destroy()

            add.connect("clicked", do_add)
            buttons.append(cancel)
            buttons.append(add)
            box.append(buttons)
            dialog.present()

        def _on_reset(self, *_args):
            fresh = default_settings()
            self.settings.rules = fresh.rules
            self.settings.collision = fresh.collision
            self.settings.warn_before_creating = fresh.warn_before_creating
            self.settings.auto_watch = fresh.auto_watch
            self.collision_combo.set_active_id(self.settings.collision)
            self.warn_switch.set_active(self.settings.warn_before_creating)
            self.watch_switch.set_active(self.settings.auto_watch)
            self._save()

        def _on_collision_changed(self, combo):
            self.settings.collision = combo.get_active_id() or "skip"
            self.on_saved()

        def _on_warn_toggled(self, switch, _pspec):
            self.settings.warn_before_creating = switch.get_active()
            self.on_saved()

        def _on_watch_toggled(self, switch, _pspec):
            self.settings.auto_watch = switch.get_active()
            self.on_saved()

    class MainWindow(Gtk.ApplicationWindow):
        def __init__(self, app, settings, special_dirs, rules_path, manifest_path):
            super().__init__(application=app, title=APP_NAME)
            self.settings = settings
            self.special_dirs = special_dirs
            self.rules_path = Path(rules_path)
            self.manifest_path = Path(manifest_path)
            self.plan = None
            self._sorting = False
            self._monitor = None
            self._debounce_id = None
            self._work = []
            self._result = None
            self._warnings_done = 0
            self._warnings_total = 0
            self._current_dialog = None

            self.set_default_size(settings.window_width, settings.window_height)

            header = Gtk.HeaderBar()
            header.set_show_title_buttons(True)
            about = Gtk.Button(label="About")
            about.connect("clicked", self._on_about)
            header.pack_end(about)
            self.about_button = about
            self.set_titlebar(header)

            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            root.set_margin_top(12)
            root.set_margin_bottom(8)
            root.set_margin_start(12)
            root.set_margin_end(12)
            self.set_child(root)

            source_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            source_row.append(Gtk.Label(label="Folder:"))
            self.source_entry = Gtk.Entry()
            self.source_entry.set_text(display_path(special_dirs["downloads"]))
            self.source_entry.set_hexpand(True)
            source_row.append(self.source_entry)
            browse = Gtk.Button(label="Browse")
            browse.connect("clicked", self._on_browse)
            source_row.append(browse)
            self.browse_button = browse
            root.append(source_row)

            action_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            scan_button = Gtk.Button(label="Scan")
            scan_button.connect("clicked", lambda *_: self.do_scan())
            action_row.append(scan_button)
            self.scan_button = scan_button
            self.organize_button = Gtk.Button(label="Organize Now")
            self.organize_button.add_css_class("suggested-action")
            self.organize_button.connect("clicked", lambda *_: self.do_organize())
            action_row.append(self.organize_button)
            undo_button = Gtk.Button(label="Undo Last")
            undo_button.connect("clicked", lambda *_: self.do_undo())
            action_row.append(undo_button)
            self.undo_button = undo_button
            rules_button = Gtk.Button(label="Rules")
            rules_button.connect("clicked", self._on_rules)
            action_row.append(rules_button)
            self.rules_button = rules_button
            spacer = Gtk.Box()
            spacer.set_hexpand(True)
            action_row.append(spacer)
            action_row.append(Gtk.Label(label="Auto-watch"))
            self.watch_switch = Gtk.Switch()
            self.watch_switch.set_active(settings.auto_watch)
            self.watch_switch.connect("notify::active", self._on_watch_toggled)
            action_row.append(self.watch_switch)
            root.append(action_row)

            self.store = Gtk.ListStore(str, str, str, str, str)
            tree = Gtk.TreeView(model=self.store)
            for title, column in (
                ("File", 0),
                ("Type", 1),
                ("Move to", 2),
                ("Size", 3),
                ("Status", 4),
            ):
                tree.append_column(
                    Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=column)
                )
            preview_scroll = Gtk.ScrolledWindow()
            preview_scroll.set_child(tree)
            preview_scroll.set_vexpand(True)
            root.append(preview_scroll)

            self.status_label = Gtk.Label(label="Press Scan to preview what will move.")
            self.status_label.add_css_class("dim-label")
            self.status_label.set_halign(Gtk.Align.START)
            self.status_label.set_wrap(True)
            root.append(self.status_label)

            self.results_view = Gtk.TextView()
            self.results_view.set_editable(False)
            self.results_view.set_cursor_visible(False)
            results_scroll = Gtk.ScrolledWindow()
            results_scroll.set_child(self.results_view)
            results_scroll.set_min_content_height(96)
            root.append(results_scroll)

            footer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            footer.set_halign(Gtk.Align.CENTER)
            version_label = Gtk.Label()
            version_label.set_markup(f"<small>froe v{VERSION}</small>")
            version_label.add_css_class("dim-label")
            footer.append(version_label)
            for url in (SITE_URL, GITHUB_URL):
                link = Gtk.LinkButton(uri=url, label=url)
                link.add_css_class("flat")
                link.set_halign(Gtk.Align.CENTER)
                footer.append(link)
            root.append(footer)

            self.connect("close-request", self._on_close_request)
            self._setup_monitor()

        # -- helpers -------------------------------------------------------

        def _save_settings(self):
            save_settings(self.settings, self.rules_path)
            self.watch_switch.set_active(self.settings.auto_watch)
            self._setup_monitor()

        def _set_results(self, lines):
            buffer = self.results_view.get_buffer()
            buffer.set_text("\n".join(lines))

        def _pick_folder(self, title, callback, on_cancel=None):
            if getattr(self, "tour_mode", False):
                tour_pick_folder(self, title, callback, on_cancel)
                return
            dialog = Gtk.FileDialog(title=title, modal=True)

            def done(dlg, result):
                try:
                    chosen = dlg.select_folder_finish(result)
                except Exception:
                    if on_cancel is not None:
                        on_cancel()
                    return
                if chosen is not None and chosen.get_path():
                    callback(Path(chosen.get_path()))
                elif on_cancel is not None:
                    on_cancel()

            dialog.select_folder(self, None, done)

        # -- scan / preview ------------------------------------------------

        def do_scan(self):
            source = Path(self.source_entry.get_text()).expanduser()
            self.plan = scan(source, self.settings, self.special_dirs)
            self.store.clear()
            for item in self.plan.items:
                self.store.append(
                    [
                        item.source.name,
                        item.rule_name,
                        display_path(item.destination_dir),
                        human_size(item.size),
                        "will create" if item.will_create else "ready",
                    ]
                )
            queue = build_creation_queue(self.plan)
            if len(self.plan) == 0:
                self.status_label.set_text(
                    "Nothing to sort here. Files with no matching rule stay put."
                )
            else:
                total = sum(item.size for item in self.plan.items)
                self.status_label.set_text(
                    f"{len(self.plan)} file(s) to sort, {human_size(total)}. "
                    f"{len(queue)} folder(s) will need creating."
                )
            return self.plan

        # -- organize (async warning-queue driver) --------------------------

        def do_organize(self):
            if self._sorting:
                return
            current_source = Path(self.source_entry.get_text()).expanduser()
            if self.plan is None or self.plan.source_dir != current_source:
                self.do_scan()
            if self.plan is None or len(self.plan) == 0:
                self.status_label.set_text("Nothing to organize. Scan first.")
                return
            self._sorting = True
            self.organize_button.set_sensitive(False)
            self._result = SortResult()
            self._work = [
                {
                    "group": group,
                    "dest": group.destination_dir,
                    "stored": group.destination_stored,
                }
                for group in group_plan(self.plan)
            ]
            self._warnings_total = sum(
                1 for item in self._work if not Path(item["dest"]).is_dir()
            )
            self._warnings_done = 0
            self._process_next()

        def _next_warning_text(self):
            for item in self._work[1:]:
                if not Path(item["dest"]).is_dir():
                    first = item["group"].items[0].source.name
                    return (
                        f"Next in queue: {first} → "
                        f"{display_path(item['dest'])} (will create)"
                    )
            return "This is the last warning in the queue."

        def _process_next(self):
            while self._work:
                item = self._work[0]
                group = item["group"]
                destination = Path(item["dest"])
                if destination.is_dir():
                    move_group_items(group.items, destination, self.settings, self._result)
                    self._work.pop(0)
                    continue
                if not self.settings.warn_before_creating:
                    self._finish_creation(item, proceed=True)
                    continue
                counter = (
                    f"Warning {self._warnings_done + 1} of {self._warnings_total}"
                )
                dialog = WarningWindow(
                    self,
                    counter,
                    destination,
                    [entry.source.name for entry in group.items],
                    self._next_warning_text(),
                    lambda action, it=item: self._on_warning_decision(it, action),
                )
                self._current_dialog = dialog
                dialog.present()
                return
            self._finish_sort()

        def _finish_creation(self, item, proceed):
            group = item["group"]
            destination = Path(item["dest"])
            if proceed and ensure_folder(destination, self._result):
                move_group_items(group.items, destination, self.settings, self._result)
            elif proceed:
                for entry in group.items:
                    self._result.failed.append(
                        (entry.source, "could not create the destination folder")
                    )
            else:
                for entry in group.items:
                    self._result.skipped.append(
                        (entry.source, "folder creation cancelled")
                    )
            if self._work and self._work[0] is item:
                self._work.pop(0)

        def _on_warning_decision(self, item, action):
            self._current_dialog = None
            if action == "proceed":
                self._warnings_done += 1
                self._finish_creation(item, proceed=True)
                self._process_next()
            elif action == "cancel":
                self._warnings_done += 1
                self._finish_creation(item, proceed=False)
                self._process_next()
            elif action == "set_path":
                group = item["group"]

                def chosen(path):
                    stored = path_to_token(path, self.special_dirs)
                    for rule_name in group.rule_names:
                        rule = self.settings.rule_named(rule_name)
                        if rule is not None:
                            rule.destination = stored
                    save_settings(self.settings, self.rules_path)
                    item["dest"] = Path(path)
                    item["stored"] = stored
                    self._warnings_done += 1
                    if Path(path).is_dir():
                        move_group_items(
                            group.items, Path(path), self.settings, self._result
                        )
                        if self._work and self._work[0] is item:
                            self._work.pop(0)
                    else:
                        # The new path needs its own warning: re-queue it.
                        self._warnings_total += 1
                    self._process_next()

                def cancelled():
                    self._process_next()  # same warning, queue position intact

                self._pick_folder(
                    "Send these files to a custom folder", chosen, cancelled
                )

        def _finish_sort(self):
            result = self._result
            write_manifest(result, self.manifest_path)
            lines = []
            for source, target in result.moved:
                lines.append(f"Moved: {source.name} → {display_path(target)}")
            for source, reason in result.skipped:
                lines.append(f"Skipped: {source.name} ({reason})")
            for source, reason in result.failed:
                lines.append(f"Failed: {source.name} ({reason})")
            self._set_results(lines or ["Nothing moved."])
            self.status_label.set_text("Done. " + result.summary())
            self._sorting = False
            self.organize_button.set_sensitive(True)
            self.do_scan()

        # -- undo -----------------------------------------------------------

        def do_undo(self):
            if self._sorting:
                return
            if not self.manifest_path.exists():
                self.status_label.set_text("Nothing to undo yet.")
                return
            result = undo_last(self.manifest_path)
            lines = [
                f"Restored: {original.name} → {display_path(original)}"
                for _current, original in result.restored
            ]
            lines += [
                f"Skipped: {path.name} ({reason})" for path, reason in result.skipped
            ]
            self._set_results(lines or ["Nothing was restored."])
            self.status_label.set_text("Undo finished. " + result.summary())
            self.do_scan()

        # -- auto-watch -------------------------------------------------------

        def _on_watch_toggled(self, switch, _pspec):
            self.settings.auto_watch = switch.get_active()
            save_settings(self.settings, self.rules_path)
            self._setup_monitor()

        def _setup_monitor(self):
            if self._monitor is not None:
                self._monitor.cancel()
                self._monitor = None
            if not self.settings.auto_watch:
                return
            source = Path(self.source_entry.get_text()).expanduser()
            if not source.is_dir():
                return
            gfile = Gio.File.new_for_path(str(source))
            try:
                self._monitor = gfile.monitor_directory(Gio.FileMonitorFlags.NONE, None)
            except Exception:
                self._monitor = None
                return
            self._monitor.connect("changed", self._on_folder_changed)

        def _on_folder_changed(self, *_args):
            if self._sorting:
                return
            if self._debounce_id is not None:
                GLib.source_remove(self._debounce_id)
            self._debounce_id = GLib.timeout_add(1500, self._on_watch_trigger)

        def _on_watch_trigger(self):
            self._debounce_id = None
            if self._sorting:
                return False
            self.do_scan()
            if self.plan is not None and len(self.plan) > 0:
                # No creation needed: sorts silently. Creation needed:
                # do_organize shows the warning queue, never silent.
                self.do_organize()
            return False

        # -- misc UI ----------------------------------------------------------

        def _on_browse(self, *_args):
            def chosen(path):
                self.source_entry.set_text(display_path(path))
                self._setup_monitor()
                self.do_scan()

            self._pick_folder("Choose the folder to sort", chosen)

        def _on_rules(self, *_args):
            window = RulesWindow(
                self, self.settings, self.special_dirs, self._save_settings
            )
            window.tour_mode = getattr(self, "tour_mode", False)
            self._rules_window = window
            window.present()

        def _on_about(self, *_args):
            about = Gtk.AboutDialog()
            about.set_transient_for(self)
            about.set_modal(True)
            about.set_destroy_with_parent(True)
            about.set_program_name(APP_NAME)
            about.set_version(VERSION)
            about.set_comments(
                "Tidies your Downloads folder into Ubuntu's own folders, "
                "with a preview, folder-creation warnings, and undo."
            )
            about.set_website(SITE_URL)
            about.set_website_label("froesoftware.github.io")
            about.set_license_type(Gtk.License.MIT_X11)
            about.set_authors(["froe"])
            about.set_copyright("Copyright © 2026 froe")
            # Load the icon file directly when we can find it (installed
            # or running from source), so About never shows a generic
            # placeholder on systems without an icon cache entry yet.
            logo = None
            for candidate in (
                Path(__file__).resolve().parent.parent
                / "data"
                / "download-sorter.svg",
                Path("/usr/share/icons/hicolor/scalable/apps/download-sorter.svg"),
            ):
                if candidate.is_file():
                    try:
                        logo = Gdk.Texture.new_from_filename(str(candidate))
                        break
                    except Exception:
                        logo = None
            if logo is not None:
                about.set_logo(logo)
            else:
                about.set_logo_icon_name("download-sorter")
            self._about_dialog = about
            about.present()

        def _on_close_request(self, *_args):
            self.settings.window_width = self.get_width() or self.settings.window_width
            self.settings.window_height = self.get_height() or self.settings.window_height
            save_settings(self.settings, self.rules_path)
            return False

    def tour_pick_folder(parent, title, callback, on_cancel=None):
        """Folder picker used only by the scripted tour (--tour-demo).

        Presents a real GTK folder chooser so the tour video shows a
        picker opening; the tour controller answers it with the target
        stored on the parent window as ``_tour_pick_target``.
        """
        dialog = Gtk.FileChooserDialog(
            title=title,
            transient_for=parent,
            modal=True,
            action=Gtk.FileChooserAction.SELECT_FOLDER,
        )
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dialog.add_button("Select", Gtk.ResponseType.OK)
        dialog.set_destroy_with_parent(True)
        dialog.set_default_size(780, 520)
        target = getattr(parent, "_tour_pick_target", None)
        start = None
        if target is not None:
            start = Path(target).parent
        elif getattr(parent, "special_dirs", None):
            start = parent.special_dirs.get("downloads")
        if start is not None and Path(start).is_dir():
            try:
                dialog.set_current_folder(Gio.File.new_for_path(str(start)))
            except Exception:
                pass
        parent._tour_picker = dialog

        def on_response(dlg, response):
            parent._tour_picker = None
            chosen = None
            if response == Gtk.ResponseType.OK:
                if target is not None:
                    chosen = Path(target)
                else:
                    gfile = dlg.get_file()
                    if gfile is not None and gfile.get_path():
                        chosen = Path(gfile.get_path())
            dlg.destroy()
            if chosen is not None:
                callback(chosen)
            elif on_cancel is not None:
                on_cancel()

        dialog.connect("response", on_response)
        dialog.present()

    class TourController:
        """Drives the real app through the feature tour (--tour-demo).

        Prints "TOUR_STEP n" markers so the recording can sync
        narration and captions to what is on screen. Step durations
        come from a JSON timing file (env DOWNLOAD_SORTER_TOUR_TIMING)
        so narration segments line up with the visuals.
        """

        def __init__(self, app, window):
            self.app = app
            self.window = window
            self.durations = self._load_durations()
            self._queue = []
            self._retries = 0
            self._build_queue()

        @staticmethod
        def _load_durations():
            defaults = [11.0, 9.0, 8.5, 8.5, 11.5, 12.0, 10.0, 9.5, 11.0, 9.5]
            path = os.environ.get("DOWNLOAD_SORTER_TOUR_TIMING")
            if path:
                try:
                    data = json.loads(Path(path).read_text(encoding="utf-8"))
                    values = [float(v) for v in data.get("durations", [])]
                    if len(values) == 10:
                        return values
                except (OSError, ValueError, TypeError):
                    pass
            return defaults

        def _mark(self, step):
            print(f"TOUR_STEP {step}", flush=True)

        def _add(self, delay_ms, fn, condition=None):
            self._queue.append([int(delay_ms), fn, condition])

        def _click(self, widget):
            widget.emit("clicked")

        def _build_queue(self):
            w = self.window
            d = [max(4.0, v) * 1000 for v in self.durations]
            downloads = w.special_dirs["downloads"]
            pictures = w.special_dirs["pictures"]
            installers = downloads / "Installers"

            def dialog_open():
                return getattr(w, "_current_dialog", None) is not None

            def sort_done():
                return not w._sorting

            # 1 — launch
            self._add(0, lambda: self._mark(1))
            self._add(d[0], lambda: None)
            # 2 — scan
            self._add(0, lambda: self._mark(2))
            self._add(600, lambda: self._click(w.scan_button))
            self._add(d[1] - 600, lambda: None)
            # 3 — organize, warning 1: Proceed
            self._add(0, lambda: self._mark(3))
            self._add(400, lambda: self._click(w.organize_button))
            self._add(2800, lambda: self._click(w._current_dialog.proceed_button), dialog_open)
            self._add(max(d[2] - 3200, 1500), lambda: None)
            # 4 — warning 2: Cancel
            self._add(0, lambda: self._mark(4), dialog_open)
            self._add(2800, lambda: self._click(w._current_dialog.cancel_button), dialog_open)
            self._add(max(d[3] - 2800, 1500), lambda: None, sort_done)
            # 5 — rules
            self._add(0, lambda: self._mark(5))
            self._add(400, lambda: self._click(w.rules_button))
            self._add(
                1400,
                lambda: w._rules_window.select_rule_by_name("Installers"),
                lambda: getattr(w, "_rules_window", None) is not None,
            )
            self._add(
                1400,
                lambda: w._rules_window.collision_combo.set_active_id("rename"),
            )
            self._add(
                1600,
                lambda: (
                    setattr(w._rules_window, "_tour_pick_target", installers),
                    self._click(w._rules_window.edit_button),
                ),
            )
            self._add(
                2400,
                lambda: w._rules_window._tour_picker.response(Gtk.ResponseType.OK),
                lambda: getattr(w._rules_window, "_tour_picker", None) is not None,
            )
            self._add(1600, lambda: self._click(w._rules_window.close_button))
            self._add(max(d[4] - 8800, 1500), lambda: None)
            # 6 — organize again: Set Path, then Proceed on the re-warning
            self._add(0, lambda: self._mark(6))
            self._add(400, lambda: self._click(w.organize_button))
            self._add(
                2600,
                lambda: (
                    setattr(w, "_tour_pick_target", installers),
                    self._click(w._current_dialog.set_path_button),
                ),
                dialog_open,
            )
            self._add(
                2600,
                lambda: w._tour_picker.response(Gtk.ResponseType.OK),
                lambda: getattr(w, "_tour_picker", None) is not None,
            )
            self._add(
                2800,
                lambda: self._click(w._current_dialog.proceed_button),
                dialog_open,
            )
            self._add(max(d[5] - 8400, 1500), lambda: None, sort_done)
            # 7 — collision: a second screenshot.png, auto-renamed
            self._add(0, lambda: self._mark(7))
            self._add(400, lambda: self._drop_file(downloads / "screenshot.png", 1_900_000))
            self._add(800, lambda: self._click(w.scan_button))
            self._add(1600, lambda: self._click(w.organize_button))
            self._add(max(d[6] - 2800, 1500), lambda: None, sort_done)
            # 8 — auto-watch
            self._add(0, lambda: self._mark(8))
            self._add(500, lambda: w.watch_switch.set_active(True))
            self._add(1700, lambda: self._drop_file(downloads / "photo2.jpg", 1_400_000))
            self._add(
                max(d[7] - 2200, 2500),
                lambda: None,
                lambda: (pictures / "photo2.jpg").exists() and sort_done(),
            )
            # 9 — undo, stepping back through every sort
            self._add(0, lambda: self._mark(9))
            self._add(400, lambda: w.watch_switch.set_active(False))
            for _ in range(4):
                self._add(1200, lambda: self._click(w.undo_button))
                self._add(1600, lambda: None)
            self._add(max(d[8] - 11600, 1500), lambda: None)
            # 10 — about, then end on the main window
            self._add(0, lambda: self._mark(10))
            self._add(600, lambda: self._click(w.about_button))
            self._add(max(d[9] - 2600, 3000), lambda: w._about_dialog.destroy())
            self._add(1400, lambda: (print("TOUR DONE", flush=True), self.app.quit()))

        @staticmethod
        def _drop_file(path, size):
            with open(path, "wb") as handle:
                handle.write(b"Download Sorter tour demo file\n")
                handle.truncate(size)

        def start(self):
            self._next()
            return False

        def _next(self):
            if not self._queue:
                return
            delay, fn, condition = self._queue[0]
            GLib.timeout_add(max(int(delay), 0), self._run_current)
            return False

        def _run_current(self):
            if not self._queue:
                return False
            _delay, fn, condition = self._queue[0]
            if condition is not None and not condition():
                self._retries += 1
                if self._retries <= 80:
                    GLib.timeout_add(300, self._run_current)
                    return False
                print("TOUR WARN: condition never met, continuing", flush=True)
            self._retries = 0
            self._queue.pop(0)
            try:
                fn()
            except Exception as exc:
                print(f"TOUR WARN: step failed: {exc}", flush=True)
            self._next()
            return False

    class DownloadSorterApp(Gtk.Application):
        def __init__(
            self,
            smoke_test=False,
            capture_path=None,
            capture_warning_path=None,
            capture_rules_path=None,
            tour_demo=False,
        ):
            super().__init__(application_id=APP_ID)
            self.smoke_test = smoke_test
            self.capture_path = capture_path
            self.capture_warning_path = capture_warning_path
            self.capture_rules_path = capture_rules_path
            self.tour_demo = tour_demo
            self._demo_dir = None

        def do_activate(self):
            settings = Gtk.Settings.get_default()
            if settings is not None:
                settings.set_property(
                    "gtk-decoration-layout", ":minimize,maximize,close"
                )
            app_settings = load_settings()
            special_dirs = get_special_dirs()
            window = MainWindow(
                self,
                app_settings,
                special_dirs,
                default_rules_path(),
                default_manifest_path(),
            )
            window.present()
            if self.tour_demo:
                window.tour_mode = True
                window.set_default_size(1260, 780)
                window.maximize()
                self._prepare_tour(window)
                controller = TourController(self, window)
                GLib.timeout_add(900, controller.start)
            elif (
                self.smoke_test
                or self.capture_path
                or self.capture_warning_path
                or self.capture_rules_path
            ):
                self._prepare_demo(window)
            else:
                window.do_scan()

        def _prepare_tour(self, window):
            """Fresh demo state for the tour video: six files waiting."""
            for token in ("pictures", "documents", "music", "videos"):
                window.special_dirs[token].mkdir(parents=True, exist_ok=True)
            downloads = window.special_dirs["downloads"]
            downloads.mkdir(parents=True, exist_ok=True)
            self._demo_dir = downloads
            for name, size in (
                ("screenshot.png", 2_200_000),
                ("resume.pdf", 340_000),
                ("song.mp3", 8_400_000),
                ("clip.mp4", 42_000_000),
                ("backup.zip", 45_000_000),
                ("app.deb", 15_000_000),
            ):
                with open(downloads / name, "wb") as handle:
                    handle.write(b"Download Sorter tour demo file\n")
                    handle.truncate(size)
            window.source_entry.set_text(display_path(downloads))
            window.store.clear()
            window.plan = None
            window._set_results([])
            window.status_label.set_text("Press Scan to preview what will move.")

        def _prepare_demo(self, window):
            if self.capture_path or self.capture_warning_path or self.capture_rules_path:
                # Screenshot mode: use the real Downloads folder and make
                # sure the system folders exist, so only Archives and
                # Installers show as "will create" — the normal first run.
                for token in ("pictures", "documents", "music", "videos"):
                    window.special_dirs[token].mkdir(parents=True, exist_ok=True)
                demo = window.special_dirs["downloads"]
                demo.mkdir(parents=True, exist_ok=True)
            else:
                demo = Path(tempfile.mkdtemp(prefix="download-sorter-demo-"))
            self._demo_dir = demo
            for name, size in (
                ("screenshot.png", 2_200_000),
                ("resume.pdf", 340_000),
                ("song.mp3", 8_400_000),
                ("backup.zip", 45_000_000),
                ("app.deb", 15_000_000),
            ):
                with open(demo / name, "wb") as handle:
                    handle.truncate(size)
            window.source_entry.set_text(display_path(demo))
            window.do_scan()
            if self.capture_path:
                GLib.timeout_add(700, self._capture, window, self.capture_path, False)
            elif self.capture_rules_path:
                GLib.timeout_add(500, self._capture_rules, window)
            elif self.capture_warning_path:
                GLib.timeout_add(500, self._capture_warning, window)
            else:
                GLib.timeout_add(400, self._smoke_finish, window)

        def _smoke_finish(self, window):
            ok = window.plan is not None and len(window.plan) >= 4
            print("SMOKE OK" if ok else "SMOKE FAILED: empty plan", flush=True)
            self.quit()
            return False

        def _snapshot_widget(self, widget, path):
            import cairo

            gi.require_foreign("cairo")

            width = widget.get_width()
            height = widget.get_height()
            paintable = Gtk.WidgetPaintable.new(widget)
            snapshot = Gtk.Snapshot.new()
            paintable.snapshot(snapshot, width, height)
            node = snapshot.to_node()
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
            context = cairo.Context(surface)
            node.draw(context)
            surface.write_to_png(str(path))

        def _capture(self, window, path, then_warning):
            try:
                self._snapshot_widget(window, path)
                print(f"CAPTURE OK {path}", flush=True)
            except Exception as exc:
                print(f"CAPTURE FAILED: {exc}", flush=True)
            if then_warning:
                GLib.timeout_add(400, self._capture_warning, window)
            else:
                self.quit()
            return False

        def _capture_rules(self, window):
            rules = RulesWindow(
                window, window.settings, window.special_dirs, window._save_settings
            )
            rules.present()
            GLib.timeout_add(700, self._capture_rules_done, rules)
            return False

        def _capture_rules_done(self, rules):
            try:
                self._snapshot_widget(rules, self.capture_rules_path)
                print(f"CAPTURE OK {self.capture_rules_path}", flush=True)
            except Exception as exc:
                print(f"CAPTURE FAILED: {exc}", flush=True)
            self.quit()
            return False

        def _capture_warning(self, window):
            window.do_organize()
            GLib.timeout_add(700, self._capture_dialog, window)
            return False

        def _capture_dialog(self, window):
            dialog = window._current_dialog
            try:
                if dialog is None:
                    raise RuntimeError("warning dialog did not appear")
                self._snapshot_widget(dialog, self.capture_warning_path)
                print(f"CAPTURE OK {self.capture_warning_path}", flush=True)
            except Exception as exc:
                print(f"CAPTURE FAILED: {exc}", flush=True)
            self.quit()
            return False


def main(argv=None):
    parser = argparse.ArgumentParser(prog="download-sorter", description=APP_NAME)
    parser.add_argument("--version", action="store_true", help="print version and exit")
    parser.add_argument("--smoke-test", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--capture-screenshot", metavar="PATH", help=argparse.SUPPRESS)
    parser.add_argument("--capture-warning", metavar="PATH", help=argparse.SUPPRESS)
    parser.add_argument("--capture-rules", metavar="PATH", help=argparse.SUPPRESS)
    parser.add_argument("--tour-demo", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.version:
        print(f"{APP_NAME} {VERSION}")
        return 0
    if not HAVE_GTK:
        print(
            "Download Sorter needs GTK4 (python3-gi and gir1.2-gtk-4.0).",
            file=sys.stderr,
        )
        return 2
    app = DownloadSorterApp(
        smoke_test=args.smoke_test,
        capture_path=args.capture_screenshot,
        capture_warning_path=args.capture_warning,
        capture_rules_path=args.capture_rules,
        tour_demo=args.tour_demo,
    )
    return app.run([sys.argv[0]])


if __name__ == "__main__":
    raise SystemExit(main())
