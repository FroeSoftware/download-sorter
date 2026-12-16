# Download Sorter

**Tidy your Downloads folder into Ubuntu's own folders — with a preview, warnings before anything is created, and undo.**

Download Sorter scans your Downloads folder, shows you exactly where every file will go, and sorts them with one click: pictures to Pictures, documents to Documents, music to Music, videos to Videos, archives and installers into tidy subfolders. Nothing moves until you say so, and every sort can be undone.

![Download Sorter main window](docs/screenshots/main-window.png)

**Watch the tour:** [Download Sorter tour video](docs/tour/download-sorter-tour.mp4) — a narrated walkthrough of scanning, the folder-creation warnings, Rules, auto-rename, auto-watch, and undo, recorded from the real app.

## Install

Requires Ubuntu 24.04 or newer.

1. Download `download-sorter_1.0.0_all.deb` from the [Releases](https://github.com/FroeSoftware/download-sorter/releases) page.
2. Install it (apt pulls in the GTK4 dependencies for you):

```sh
sudo apt install ./download-sorter_1.0.0_all.deb
```

> Seeing `Notice: Download is performed unsandboxed as root...`? That's harmless — apt normally reads packages as a restricted `_apt` user, and when the .deb sits in a folder that user can't reach (common in home folders), apt falls back to reading it as root and says so. The install still works. To avoid the notice, install from `/tmp` instead: `cp download-sorter_1.0.0_all.deb /tmp/ && sudo apt install /tmp/download-sorter_1.0.0_all.deb`

3. Launch **Download Sorter** from the app grid.

To uninstall: `sudo apt remove download-sorter` — your sorted files and settings are left untouched.

## How it works

1. **Scan** — pick a folder (your system Downloads folder by default) and press Scan. Download Sorter builds a preview table: file, type, destination, size. Scanning moves nothing.
2. **Review** — destinations that don't exist yet are marked "will create".
3. **Organize Now** — files move to their destinations. If a destination folder needs creating, a warning pops up first, one at a time — each warning is its own window, centered over the main window, and you can drag it by its titlebar:
   - **Proceed** creates the folder and moves the waiting files.
   - **Cancel** skips that folder — those files stay where they are, everything else still sorts.
   - **Set Path** lets you send those files to a custom folder instead, and remembers the choice in Rules.
4. **Undo Last** — puts everything from the last sort back where it was, and removes folders the sort created if they're empty again. Click it again to step back through earlier sorts, one at a time.

![Folder creation warning](docs/screenshots/warning-popup.png)

## Default rules

| Type | Extensions | Goes to |
|---|---|---|
| Images | .png .jpg .jpeg .gif .webp .svg | Pictures |
| Documents | .pdf .docx .odt .txt .md | Documents |
| Music | .mp3 .flac .ogg .wav | Music |
| Videos | .mp4 .mkv .webm .mov | Videos |
| Archives | .zip .tar.gz .7z .rar | Downloads/Archives |
| Installers | .deb .iso .AppImage | Downloads/Installers |

Pictures, Documents, Music, Videos, and Downloads are resolved through Ubuntu's own directory settings, so Download Sorter finds the right folders on localized or renamed setups — nothing is hardcoded to English names. Archives and Installers have no system folder, so they're created inside Downloads on first use, always with a warning first.

Hidden files, folders, and files with no matching rule are left alone. If a file with the same name already exists at the destination, Download Sorter never overwrites it: by default it skips the file and tells you, or you can switch Rules to auto-rename (`name (1).ext`).

## Rules and customization

The **Rules** button opens the permanent settings: change any destination, turn a rule off, add your own rule (name + extensions + folder), choose skip vs. auto-rename for name collisions, toggle the folder-creation warnings, and toggle auto-watch. Settings live in `~/.config/download-sorter/rules.json`.

![Rules screen](docs/screenshots/rules.png)

**Auto-watch** (off by default, so your first run is fully manual): when on, Download Sorter watches the source folder and sorts new files automatically. If a sort would need to create a folder, the warning still pops up — auto-watch never creates folders silently.

Download Sorter is a native Ubuntu app: plain GTK4 with the Yaru theme, so it follows your system light/dark setting and accent color automatically. Window buttons (minimize, maximize, close) sit on the right, and the window remembers its size.

## Build from source

```sh
git clone https://github.com/FroeSoftware/download-sorter.git
cd download-sorter
python3 -m unittest discover -s tests   # core tests, no display needed
./packaging/build-deb.sh                # builds download-sorter_1.0.0_all.deb + SHA256SUMS
```

Running from source needs `python3-gi` and `gir1.2-gtk-4.0`:

```sh
sudo apt install python3-gi gir1.2-gtk-4.0 librsvg2-common
python3 src/download_sorter.py
```

## About

froe v1.0.0

- Website: https://froesoftware.github.io/froe.github.io/
- GitHub: https://github.com/FroeSoftware

Download Sorter was built with [Muse](https://muse.ai), Meta's personal AI agent: froe specified, directed, and tested it; Muse wrote the code, tests, and release.

## License

MIT — see [LICENSE](LICENSE).
