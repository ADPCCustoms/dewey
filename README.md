# Dewey

<p align="center"><img src="icon.png" width="128" alt="App icon"></p>

Dewey is a small desktop app for organising a mixed collection of images (named after the library classification system): photos, art and AI-generated pictures. It builds an index of your images, lets you tag and search them, finds duplicates, and can sort them into folders you choose.

Dewey only changes your files when you ask it to (rename, move, delete duplicates), and each of those can be undone from **Restore points**. Importing, tagging, searching and copying never touch your originals.

## Features

- **Add folder**: index a folder and all its subfolders in the background, with a progress bar and Cancel button. Re-adding a folder only picks up new images and skips known files without reading them.
- **Watch folders**: choose folders to monitor. New images are added automatically at startup and then every minute while the app is open. Files still being downloaded are skipped until they finish.
- **Drag and drop**: drop folders or image files onto the window to add them (needs the optional `tkinterdnd2` package, see below).
- **Restore points**: before risky changes (bulk rename, move-sort, deleting duplicates, clean up, bulk tag/rating/favourite on 10+ images) the app snapshots your library and logs every file it moves, renames or deletes. **Restore points…** previews and restores to any of the newest 20, undoing later changes too. Deleted duplicates wait in the app trash (`restore/trash`), so they come back with the restore. You can also delete restore points by hand (select several with Ctrl or Shift); the files they moved stay restorable from older points, and an optional tickbox frees the trash space they use. Copy-mode sorting is not covered, and edits made to image contents outside the app are not reverted.
- **Library data**: **Library data…** saves your tags, ratings, favourites, albums, smart albums and (optionally) settings to one file and loads it back, on this or another computer. Images are matched by content (the hash Dewey already keeps), not by path, so it works across Windows, Mac and Linux. Import previews first, can merge or replace, lists images it could not find, and is undoable from Restore points. **Relocate folders** repoints the library when your pictures move to another drive or computer, converting Windows and Mac/Linux paths.
- **Export resized or converted copies**: **Export…** (or Ctrl+E, or right-click an album) writes copies of the selected images, everything showing or the whole library into a folder, as JPG, PNG or WebP, at a percentage, longest edge, exact width or height, or fit inside a box. Quality, name patterns ({name} {date} {type} {tag} {n:03} {w} {h}), presets and a preview are included. Metadata is stripped unless you keep it, see-through images are laid on a background colour for JPG, and sideways photos come out the right way up. Originals and the library are never changed.
- **Compare view**: select two images (Ctrl-click) and press **C** or **Compare 2 selected**. They open side by side at full size with a linked zoom and pan (wheel to zoom, drag to pan, the other image follows to the same spot even at a different resolution). **Blink mode** (B) flips between the two in one pane with Space, or automatically with **Auto-blink**, to make small differences obvious. Rate, favourite or trash either image from the window.
- **Smart albums**: save the current view (search words, sidebar view, type and all the detail filters) with **Save view…** or Ctrl+S. It appears in the sidebar with a ◆ and a live count and stays up to date as images change. Right-click one to see what it matches, replace it with the current view, rename, reorder or delete it.
- **Tag manager**: **Manage tags…** or Ctrl+T lists every tag with its count, so you can rename a tag, merge several into one (cat and cats) or delete tags across the whole library. Large changes get a restore point.
- **Detail filters**: the **Filters** button opens a bar to narrow what is showing by shape (landscape, portrait, square), minimum width and height, file size in MB, taken date (a year, month or full date) and format. They combine with search, the sidebar and albums.
- **Keyboard shortcuts** (F1 shows the list): arrows to move, Enter to view, 0-5 to rate, F to favourite, Delete to move to the trash (undoable), F5, Ctrl+F, Ctrl+O, Ctrl+A, Page Up / Page Down. They step aside while you type in a box.
- **Dark mode**: toggle in the top bar; your choice is remembered.
- **Thumbnail size**: slider in the bottom bar (80 to 280 px) or Ctrl + mouse wheel over the grid; remembered between sessions. The number of images per page follows it (160 at the smallest size down to 20 at the largest).
- **Thumbnail grid** with a large preview, file details and embedded prompt (when the file has one).
- **Search** by filename, prompt text or tag. Several words must all match.
- **Filter by type**: photo, ai or other.
- **Select several images**: click, Ctrl-click to add or remove one, Shift-click for a range, or **Select page**.
- **Tags**: add comma-separated tags to one image, or use **Add to all selected** / **Remove** to tag many at once.
- **Browse sidebar**: All images, Favourites, Rated 4+, Untagged, and every tag with its count. Click one to filter.
- **Albums**: hand-picked collections shown in the sidebar. They are virtual, so no files are moved or copied, and an image can be in several albums. Use **Add to album** in the side panel, **Remove from album** while an album is open, and right-click an album to rename, reorder, delete it, or copy or move its images into a real folder. Deleting an album never touches the images.
- **Favourites and ratings**: mark a favourite (gold border in the grid) and give 0 to 5 stars, for one or many selected images.
- **Rename in bulk**: patterns such as `{date}_{n:03}` using `{date}`, `{type}`, `{tag}`, `{name}` and a counter, with a preview first.
- **Full-size viewer**: double-click a thumbnail (or press **View**). Left/Right arrows browse the current search or filter. Mouse wheel zooms around the pointer, drag pans, double-click (or Z) toggles fit and 100%. **Slideshow** (S) with an adjustable delay and optional shuffle, full screen with F11. 0-5 rates, F toggles favourite, Esc closes.
- **Sort**: newest, oldest, name A-Z / Z-A, highest rated, favourites first.
- **Find duplicates**: lists exact copies, grouped into sets.
- **Find similar**: finds look-alike images (the same picture resized, re-saved at another quality, or with slightly different brightness). Pick a strictness, review each group side by side, tick the ones to keep (the largest is ticked by default) and the rest go to the app trash (undoable). It does not detect rotated, flipped or heavily cropped copies.
- **Delete duplicates**: choose which copy to keep, preview the sets, then move the extras to the app trash (undoable). Tags, favourite and rating are merged into the copy you keep.
- **Clean up missing files**: remove library entries whose files have been deleted or moved (no image files are touched).
- **Copy prompt**: copies the embedded prompt of the selected image to the clipboard.
- **Sort into folders**: copy or move the selected images, everything showing, or the whole library into a structure you pick:
  - Year / Month
  - Year only
  - Type (Photos, AI Images, Other)
  - Type, then Year / Month
  - Tag (first tag; untagged go in `Untagged`)
  - Album (a folder per album; images in none go in `No album`)

  A preview shows the folders and image counts before anything happens.
- **Mark showing as**: set the type (photo / ai / other) for every image matching the current search or filter.

## Requirements

- Python 3.9 or newer
- Pillow

```
pip install -r requirements.txt
```

Optional, for drag and drop:

```
pip install tkinterdnd2
```

The app works without it; you just use the **Add folder** button instead.

## Mac and Linux

Each release also carries **Dewey-macOS-arm64.zip** (Apple Silicon Macs) and **Dewey-linux-x86_64.tar.gz**, built automatically by `.github/workflows/build.yml`.

- **Mac:** unzip, then right-click `Dewey.app` and choose **Open** the first time (the app is not signed with an Apple developer certificate). Intel Macs can run from source.
- **Linux:** `tar xzf Dewey-linux-x86_64.tar.gz` and run `./Dewey`.
- **From source on either:** `python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt`, then `python image_library.py`. Linux needs Tk (`sudo apt install python3-tk`); the Python from python.org includes it on a Mac.
- **Where the data lives:** the Mac app uses `~/Library/Application Support/Dewey` and the Linux binary uses `~/.local/share/dewey`. On Windows, or when running from source, it is next to the program. A file called `portable.txt` next to the program keeps everything beside it on any system.
- **Building yourself:** `build.sh` on a Mac or Linux, `build.bat` on Windows. The macOS icon is `icon.icns`, drawn by `make_icon.py` with the others.
- **Self-test:** `python image_library.py --smoke` (or `Dewey --smoke`) opens every kind of window on a throwaway library and prints `SMOKE OK`.
- **Trash:** moving files to the system trash uses `send2trash` (installed automatically on Mac and Linux), falling back to Finder or `gio trash`.

## Run

```
python image_library.py
```

The library is saved as `library.db` next to the script (or next to the exe). On each launch it is health-checked and, if healthy, copied to `library.db.bak`. Thumbnails are cached in a `thumbs` folder next to it, which is safe to delete.

## Build an .exe (Windows)

The exe and the window use `icon.ico`. `make_icon.py` draws it (run `python make_icon.py` after editing the colours or shapes).

Double-click `build.bat`, or run:

```
pip install pyinstaller
pyinstaller --onefile --windowed --name Dewey image_library.py
```

The exe appears in the `dist` folder. To use a custom icon, put an `icon.ico` file next to `build.bat` before building.

Keep `library.db` alongside the exe. Rebuilding never touches the database.

## Publish to GitHub (Windows)

Each version ships with three small files: `version.txt` (the tag, for example `v1.3`), `release-notes.md` (what's new in this version) and `CHANGELOG.md` (the running history). Running `publish.bat` then does everything: builds the exe, adds a SmartScreen note and the exe's SHA256 checksum to the release notes, commits and pushes the code, and publishes the release. It stops early if that version already exists on GitHub.

It needs [Git](https://git-scm.com) and the [GitHub CLI](https://cli.github.com), and you must be signed in with `gh auth login`.

## Windows SmartScreen warning

The exe isn't code-signed, so Windows may show "Windows protected your PC". Click **More info**, then **Run anyway**. To check a download is the file that was published, compare its checksum with the SHA256 in the release notes:

```
Get-FileHash .\Dewey.exe -Algorithm SHA256
```

## License

MIT, see [LICENSE](LICENSE).

## How image types are detected

- **photo**: the file has an EXIF "date taken" value.
- **ai**: the file has a prompt in its metadata, an embedded "AI-generated" label, or "gemini" / "generated_image" in its filename.
- **other**: everything else.

Detection isn't perfect, since many tools strip metadata, so use **Mark showing as** to correct types in bulk.

## Notes

- `library.db` contains the paths, tags and prompts of your images, so it is excluded from Git by `.gitignore`.
- Supported formats: JPG, PNG, WebP, GIF.
