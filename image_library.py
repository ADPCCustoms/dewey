"""Dewey - organise your images: index, tag, search, sort, find duplicates, restore points.
Requires: pip install pillow
"""
import base64, gzip, hashlib, io, json, math, os, queue, random, re, shutil, sqlite3, subprocess, sys, threading, time
import tkinter as tk
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from PIL import Image, ImageOps, ImageTk
from PIL.PngImagePlugin import PngInfo

try:  # optional: enables dragging folders / images onto the window
    from tkinterdnd2 import DND_FILES, TkinterDnD
except Exception:
    DND_FILES = TkinterDnD = None

EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
IS_WIN, IS_MAC = os.name == "nt", sys.platform == "darwin"


def data_dir():
    """Where the library, thumbnails and restore points live. On Windows, and when running from source,
    that is next to the program (as always). A packaged Mac or Linux app sits somewhere that is read-only
    or replaced on update, so it keeps its data in the user's data folder instead. A file called
    portable.txt next to the program keeps everything beside it on any system. `--smoke` runs use a
    throwaway folder so they can never touch a real library."""
    if "--smoke" in sys.argv:
        import tempfile
        return Path(tempfile.mkdtemp(prefix="dewey-smoke-"))
    frozen = getattr(sys, "frozen", False)
    here = Path(sys.executable if frozen else __file__).resolve().parent
    if IS_WIN or not frozen or (here / "portable.txt").exists():
        return here
    if IS_MAC:
        d = Path.home() / "Library" / "Application Support" / "Dewey"
    else:
        d = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "dewey"
    d.mkdir(parents=True, exist_ok=True)
    return d


BASE = data_dir()
DB_PATH = BASE / "library.db"


def wheel_units(e):
    """Mouse wheel notches for an event (positive = up / away), the same on every system. Windows sends
    multiples of 120, macOS sends small whole numbers, and older Linux Tk sends Button-4 / Button-5."""
    num = getattr(e, "num", 0)
    if num == 4:
        return 1.0
    if num == 5:
        return -1.0
    d = getattr(e, "delta", 0)
    if not d:
        return 0.0
    if IS_WIN or abs(d) >= 120 or not IS_MAC:
        return d / 120.0
    return float(d)


def _run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True).returncode == 0
    except OSError:  # command not installed
        return False


def open_path(path):
    """Open a file or folder with the system's default program."""
    path = str(path)
    if IS_WIN:
        os.startfile(path)
    elif IS_MAC:
        _run(["open", path])
    else:
        _run(["xdg-open", path])


def reveal_path(path):
    """Show a file in the system file manager (selected where the system can do that)."""
    path = str(path)
    if IS_WIN:
        subprocess.run(["explorer", "/select,", os.path.normpath(path)])
    elif IS_MAC:
        _run(["open", "-R", path])
    else:
        _run(["xdg-open", str(Path(path).parent)])


_use_imagetk = [True]


def to_photo(img):
    """A Tk image from a PIL image. Pillow's own ImageTk is used where it works; some Linux builds lack its
    Tk hook ("invalid command name PyImagingPhoto"), so after the first failure every image goes through
    Tk's built-in PPM reader instead, which needs nothing from Pillow."""
    if _use_imagetk[0]:
        try:
            return ImageTk.PhotoImage(img)
        except Exception:
            _use_imagetk[0] = False
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PPM")
    try:
        return tk.PhotoImage(data=buf.getvalue(), format="PPM")
    except Exception:  # last resort: PNG as base64 text, which every Tk 8.6 reads
        png = io.BytesIO()
        img.save(png, format="PNG", compress_level=1)
        return tk.PhotoImage(data=base64.b64encode(png.getvalue()).decode("ascii"))


def flat_button(parent, text, command, bg="#2b2b2b", fg="#dddddd", hover="#4a4a4a", **kw):
    """A button that looks the same everywhere (real tk buttons ignore their colours on macOS)."""
    b = tk.Label(parent, text=text, bg=bg, fg=fg, padx=10, pady=4, cursor="hand2", **kw)
    b.bind("<Enter>", lambda e: b.config(bg=hover))
    b.bind("<Leave>", lambda e: b.config(bg=bg))
    b.bind("<Button-1>", lambda e: command())
    return b


def resource_path(name):
    """Files bundled into the exe (such as the icon) live in a temporary folder when frozen."""
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / name


THUMB, PAGE = 140, 60
PAGE_SIZES = {80: 160, 110: 100, 140: 60, 180: 40, 220: 28, 280: 20}  # images per page, by thumbnail size
SIZES = [80, 110, 140, 180, 220, 280]  # thumbnail sizes offered by the slider
WATCH_MS = 60_000  # how often watched folders are checked

SCHEMA = """
CREATE TABLE IF NOT EXISTS images(
  id INTEGER PRIMARY KEY, path TEXT UNIQUE, hash TEXT,
  taken TEXT, kind TEXT, prompt TEXT);
CREATE TABLE IF NOT EXISTS tags(
  image_id INTEGER, tag TEXT, UNIQUE(image_id, tag));
CREATE TABLE IF NOT EXISTS watch(folder TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS albums(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE COLLATE NOCASE, pos INTEGER);
CREATE TABLE IF NOT EXISTS smart(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE COLLATE NOCASE, pos INTEGER, spec TEXT);
CREATE TABLE IF NOT EXISTS album_images(
  album_id INTEGER, image_id INTEGER, UNIQUE(album_id, image_id));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""


SORT_MODES = [
    ("ym", "Year / Month   (e.g. 2026/11)"),
    ("y", "Year only   (e.g. 2026)"),
    ("kind", "Type   (Photos, AI Images, Other)"),
    ("kind_ym", "Type, then Year / Month"),
    ("tag", "Tag   (first tag; untagged go in 'Untagged')"),
    ("album", "Album   (a folder per album; images in none go in 'No album')"),
]
KIND_NAMES = {"photo": "Photos", "ai": "AI Images", "other": "Other"}


def safe_name(s):
    s = "".join("_" if c in '<>:"/\\|?*' else c for c in s).strip(" .")
    return s or "Untagged"


def unique_path(target):
    if not target.exists():
        return target
    n = 1
    while True:
        cand = target.with_name(f"{target.stem}_{n}{target.suffix}")
        if not cand.exists():
            return cand
        n += 1


THUMB_DIR = BASE / "thumbs"


def make_thumb(path, placeholder=True, size=THUMB):
    """PIL thumbnail for a file, read from / saved to the on-disk cache when possible."""
    try:
        st = os.stat(path)
    except OSError:
        return Image.new("RGB", (size, size), "#888888") if placeholder else None
    key = hashlib.md5(f"{path}|{st.st_mtime_ns}|{st.st_size}|{size}".encode()).hexdigest()
    cache_file = THUMB_DIR / f"{key}.jpg"
    try:
        if cache_file.exists():
            return Image.open(cache_file).convert("RGB")
    except Exception:
        pass
    try:
        img = Image.open(path)
        img.draft("RGB", (size * 2, size * 2))  # much faster decoding for big JPEGs
        img = img.convert("RGB")
        img.thumbnail((size, size))
    except Exception:
        return Image.new("RGB", (size, size), "#888888") if placeholder else None
    try:
        THUMB_DIR.mkdir(exist_ok=True)
        img.save(cache_file, "JPEG", quality=85)
    except Exception:
        pass
    return img


def thumb_worker(items, token, state, q, size=THUMB):
    for iid, path in items:
        if state["token"] != token:  # a newer page was drawn, stop wasting effort
            return
        q.put((token, iid, path, make_thumb(path, size=size)))


popcount = int.bit_count if hasattr(int, "bit_count") else (lambda x: bin(x).count("1"))


def dhash(img):
    """64-bit 'difference hash': survives resizing, re-saving and small colour changes."""
    px = img.convert("L").resize((9, 8), Image.LANCZOS).tobytes()
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (px[row * 9 + col] > px[row * 9 + col + 1])
    return bits


def find_similar(items, t):
    """items: [(id, 64-bit hash)]. Groups of ids linked by Hamming distance <= t.
    Splits the hash into t+1 bands: hashes within t bits must share at least one identical band,
    so only images sharing a band are compared."""
    n = len(items)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    bands = t + 1
    bounds = [round(i * 64 / bands) for i in range(bands + 1)]
    for b in range(bands):
        lo, width = bounds[b], bounds[b + 1] - bounds[b]
        mask = (1 << width) - 1
        buckets = {}
        for idx, (_, h) in enumerate(items):
            buckets.setdefault((h >> lo) & mask, []).append(idx)
        for members in buckets.values():
            for i in range(len(members) - 1):
                a = members[i]
                ha = items[a][1]
                for j in range(i + 1, len(members)):
                    c = members[j]
                    if popcount(ha ^ items[c][1]) <= t:
                        ra, rc = find(a), find(c)
                        if ra != rc:
                            parent[ra] = rc
    groups = {}
    for idx in range(n):
        groups.setdefault(find(idx), []).append(items[idx][0])
    return sorted((g for g in groups.values() if len(g) > 1), key=len, reverse=True)


def similar_worker(db_path, threshold, q, cancel):
    """Background job: hash any images not yet analysed, then group look-alikes."""
    try:
        db = sqlite3.connect(db_path, timeout=30)
        todo = db.execute("SELECT id, path FROM images WHERE phash IS NULL").fetchall()
        q.put(("total", len(todo)))
        for n, (iid, path) in enumerate(todo, 1):
            if cancel.is_set():
                break
            h = ""
            if os.path.exists(path):
                img = make_thumb(path, placeholder=False)  # also warms the thumbnail cache
                if img is not None:
                    h = format(dhash(img), "016x")
            db.execute("UPDATE images SET phash=? WHERE id=?", (h, iid))
            if n % 25 == 0:
                db.commit()
                q.put(("progress", n))
        db.commit()
        if cancel.is_set():
            db.close()
            q.put(("done", True))
            return
        q.put(("searching",))
        items = []
        for iid, h, path in db.execute(
                "SELECT id, phash, path FROM images WHERE phash IS NOT NULL AND phash != ''"):
            v = int(h, 16)
            if 6 <= popcount(v) <= 58 and os.path.exists(path):  # skip blank / flat images
                items.append((iid, v))
        db.close()
        q.put(("groups", find_similar(items, int(threshold))))
        q.put(("done", False))
    except Exception as e:
        q.put(("error", str(e)))


def fit_zoom(iw, ih, cw, ch, cap=1.0):
    """Zoom that fits the whole image in the viewport (by default never enlarging past 100%)."""
    z = min(cw / max(1, iw), ch / max(1, ih))
    return z if cap is None else min(z, cap)


def link_pane(a_img, a_z, a_cx, a_cy, a_old_z, b_img, b_z):
    """Linked compare panes: where pane B should look, and at what zoom, when pane A changes.
    Same relative position in the picture, and the same zoom factor as A just changed by."""
    if a_old_z:
        b_z = min(max(b_z * (a_z / a_old_z), 0.02), 32.0)
    return b_z, a_cx / a_img.width * b_img.width, a_cy / a_img.height * b_img.height


def clamp_center(cx, cy, iw, ih):
    return min(max(cx, 0.0), float(iw)), min(max(cy, 0.0), float(ih))


def zoom_at(cx, cy, z, new_z, mx, my, cw, ch):
    """New view centre after zooming from z to new_z, keeping the image point under the cursor fixed."""
    ix, iy = cx + (mx - cw / 2) / z, cy + (my - ch / 2) / z
    return ix - (mx - cw / 2) / new_z, iy - (my - ch / 2) / new_z


def view_box(cx, cy, z, cw, ch, iw, ih):
    """The part of the image (integer box) visible in a cw x ch viewport centred on (cx, cy) at zoom z,
    and where its top-left corner lands in the viewport."""
    sw, sh = cw / z, ch / z
    l, t = cx - sw / 2, cy - sh / 2
    left, top = min(max(0, math.floor(l)), iw - 1), min(max(0, math.floor(t)), ih - 1)
    right, bottom = max(min(iw, math.ceil(l + sw)), left + 1), max(min(ih, math.ceil(t + sh)), top + 1)
    return (left, top, right, bottom), ((left - l) * z, (top - t) * z)


def render_view(img, cx, cy, z, cw, ch, hq=True):
    """Draw only what is visible, so panning and zooming cost the same on a 100-megapixel image as on a
    small one. Returns (picture, x, y, cx, cy): where to put it and the (possibly adjusted) centre."""
    iw, ih = img.size
    if iw * z <= cw:
        cx = iw / 2  # an image narrower than the window stays centred
    if ih * z <= ch:
        cy = ih / 2
    box, (x0, y0) = view_box(cx, cy, z, cw, ch, iw, ih)
    crop = img.crop(box)
    size = (max(1, round(crop.width * z)), max(1, round(crop.height * z)))
    if z < 0.5:  # shrink by a whole factor first: much faster for big images
        f = int(1 / z)
        if f > 1 and crop.width >= f and crop.height >= f:
            crop = crop.reduce(f)
    return crop.resize(size, Image.LANCZOS if hq else Image.BILINEAR), round(x0), round(y0), cx, cy


def where_sql(spec):
    """SQL for a view described by spec = {side, search, kind, filters}. Pure, so saved views
    (smart albums) can be counted and applied without touching the window."""
    sql, params = " WHERE 1=1", []
    mode, val = (list(spec.get("side") or ["all", None]) + [None, None])[:2]
    if mode == "fav":
        sql += " AND fav=1"
    elif mode == "rated":
        sql += " AND rating>=4"
    elif mode == "untagged":
        sql += " AND id NOT IN (SELECT image_id FROM tags)"
    elif mode == "tag":
        sql += " AND id IN (SELECT image_id FROM tags WHERE tag=?)"
        params.append(val)
    elif mode == "album":
        sql += " AND id IN (SELECT image_id FROM album_images WHERE album_id=?)"
        params.append(val)
    fv = spec.get("filters") or {}
    if fv:  # detail filters: shape, size in pixels, file size, taken date, format
        def num(key):
            try:
                v = float(str(fv.get(key, "")).strip().replace(",", "."))
            except ValueError:
                return None
            return None if v != v or abs(v) == float("inf") else v  # ignore nan / inf typed by mistake
        o = fv.get("orient", "Any")
        if o == "Landscape":
            sql += " AND width > height"
        elif o == "Portrait":
            sql += " AND height > width"
        elif o == "Square":
            sql += " AND width = height AND width > 0"
        for key, col, op, scale in (("minw", "width", ">=", 1), ("minh", "height", ">=", 1),
                                    ("minmb", "filesize", ">=", 1048576),
                                    ("maxmb", "filesize", "<=", 1048576)):
            v = num(key)
            if v is not None:
                sql += f" AND {col} {op} ?"
                params.append(int(v * scale))
        for key, op in (("dfrom", ">="), ("dto", "<=")):
            d = str(fv.get(key, "")).strip()
            if re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", d):  # 2026, 2026-11 or 2026-11-25
                sql += f" AND substr(taken, 1, {len(d)}) {op} ?"
                params.append(d)
        f = fv.get("fmt", "Any")
        if f == "JPG":
            sql += " AND (lower(path) LIKE '%.jpg' OR lower(path) LIKE '%.jpeg')"
        elif f != "Any":
            sql += " AND lower(path) LIKE ?"
            params.append("%." + f.lower())
    if spec.get("kind", "all") != "all":
        sql += " AND kind=?"
        params.append(spec["kind"])
    for w in (spec.get("search") or "").split():
        like = f"%{w}%"
        sql += (" AND (path LIKE ? OR IFNULL(prompt,'') LIKE ?"
                " OR id IN (SELECT image_id FROM tags WHERE tag LIKE ?))")
        params += [like, like, like]
    return sql, params


RESTORE_DIR = BASE / "restore"
MAX_POINTS = 20  # restore points kept; older ones are pruned
BULK_MIN = 10    # bulk tag / rating / favourite changes on at least this many images make a point


def ensure_schema(db):
    db.executescript(SCHEMA)
    for col in ("fav INTEGER DEFAULT 0", "rating INTEGER DEFAULT 0", "phash TEXT",
                "width INTEGER", "height INTEGER", "filesize INTEGER"):
        try:
            db.execute(f"ALTER TABLE images ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass  # column already exists
    db.commit()


class RestoreStore:
    """Restore points: a snapshot of the library taken before each risky change, plus a log of
    every file the app moved, renamed or deleted. Kept in its own database so that restoring a
    snapshot never rewinds the restore-point list itself."""

    def __init__(self, lib, base=None):
        self.lib = lib
        self.base = Path(base) if base else RESTORE_DIR
        self.trash = self.base / "trash"
        self.base.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.base / "restore.db", timeout=30)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS points(
              id INTEGER PRIMARY KEY, created TEXT, label TEXT, kind TEXT, snapshot TEXT);
            CREATE TABLE IF NOT EXISTS moves(
              id INTEGER PRIMARY KEY, point_id INTEGER, op TEXT, old_path TEXT, new_path TEXT);
        """)

    @staticmethod
    def norm(p):
        return os.path.normcase(os.path.normpath(os.path.abspath(str(p))))

    def in_trash(self, p):
        return self.norm(p).startswith(self.norm(self.trash) + os.sep)

    # ---- points
    def begin(self, label, kind="auto"):
        """Snapshot the library now. Returns the point id, or None if a snapshot could not be made."""
        self.lib.commit()
        cur = self.db.execute("INSERT INTO points(created,label,kind,snapshot) VALUES(?,?,?,?)",
                              (datetime.now().isoformat(timespec="seconds"), label, kind, ""))
        pid = cur.lastrowid
        snap, tmp = self.base / f"snap_{pid}.db.gz", self.base / f"snap_{pid}.tmp"
        try:
            dst = sqlite3.connect(tmp)
            self.lib.backup(dst)
            dst.close()
            with open(tmp, "rb") as f, gzip.open(snap, "wb", compresslevel=3) as g:
                shutil.copyfileobj(f, g)
            self.db.execute("UPDATE points SET snapshot=? WHERE id=?", (snap.name, pid))
            self.db.commit()
            return pid
        except Exception:
            self.db.execute("DELETE FROM points WHERE id=?", (pid,))
            self.db.commit()
            snap.unlink(missing_ok=True)
            return None
        finally:
            tmp.unlink(missing_ok=True)

    def log_move(self, pid, op, old, new):
        self.db.execute("INSERT INTO moves(point_id,op,old_path,new_path) VALUES(?,?,?,?)",
                        (pid, op, str(old), str(new)))
        self.db.commit()

    def end(self, pid, changed=True):
        if changed:
            self.prune()
        else:
            self.discard(pid)

    def discard(self, pid):
        row = self.db.execute("SELECT snapshot FROM points WHERE id=?", (pid,)).fetchone()
        if row and row[0]:
            (self.base / row[0]).unlink(missing_ok=True)
        self.db.execute("DELETE FROM moves WHERE point_id=?", (pid,))
        self.db.execute("DELETE FROM points WHERE id=?", (pid,))
        self.db.commit()

    def delete_points(self, ids, free_space=False):
        """Delete restore points by hand. Each deleted point's file moves are merged into the nearest
        older point, so the remaining points can still put those files back. Files waiting in the
        app trash go to the Windows Recycle Bin when free_space is set, or when no older point
        exists to bring them back. Returns (points deleted, files sent to the Recycle Bin)."""
        deleted = freed = 0
        for pid in sorted(set(ids)):
            row = self.db.execute("SELECT snapshot FROM points WHERE id=?", (pid,)).fetchone()
            if not row:
                continue
            prev = self.db.execute("SELECT id FROM points WHERE id<? ORDER BY id DESC LIMIT 1",
                                   (pid,)).fetchone()
            if free_space or prev is None:
                for mid, new in self.db.execute("SELECT id, new_path FROM moves WHERE point_id=?",
                                                (pid,)).fetchall():
                    if self.in_trash(new) and os.path.exists(new):
                        try:
                            to_recycle_bin(new)
                            self.db.execute("UPDATE moves SET op='recycled' WHERE id=?", (mid,))
                            freed += 1
                        except OSError:
                            pass
            if prev:
                self.db.execute("UPDATE moves SET point_id=? WHERE point_id=?", (prev[0], pid))
            else:
                self.db.execute("DELETE FROM moves WHERE point_id=?", (pid,))
            self.db.execute("DELETE FROM points WHERE id=?", (pid,))
            if row[0]:
                (self.base / row[0]).unlink(missing_ok=True)
            try:
                (self.trash / str(pid)).rmdir()
            except OSError:
                pass
            deleted += 1
        self.db.commit()
        return deleted, freed

    def points(self):
        return self.db.execute(
            "SELECT id, created, label, kind FROM points ORDER BY id DESC").fetchall()

    def summary(self, pid):
        rows = self.db.execute("SELECT op, COUNT(*) FROM moves WHERE point_id=? GROUP BY op", (pid,))
        return dict(rows.fetchall())

    def prune(self, keep=None):
        keep = MAX_POINTS if keep is None else keep
        old = self.db.execute("SELECT id, snapshot FROM points ORDER BY id DESC LIMIT -1 OFFSET ?",
                              (keep,)).fetchall()
        for pid, snap in old:
            # files still sitting in the app trash go to the Windows Recycle Bin, never silently destroyed
            for (new,) in self.db.execute("SELECT new_path FROM moves WHERE point_id=?",
                                          (pid,)).fetchall():
                if self.in_trash(new) and os.path.exists(new):
                    try:
                        to_recycle_bin(new)
                    except OSError:
                        pass
            self.db.execute("DELETE FROM moves WHERE point_id=?", (pid,))
            self.db.execute("DELETE FROM points WHERE id=?", (pid,))
            if snap:
                (self.base / snap).unlink(missing_ok=True)
            try:
                (self.trash / str(pid)).rmdir()
            except OSError:
                pass
        self.db.commit()

    # ---- trash
    def trash_file(self, pid, path):
        d = self.trash / str(pid)
        d.mkdir(parents=True, exist_ok=True)
        dest = unique_path(d / Path(path).name)
        shutil.move(str(path), str(dest))  # instant on the same drive, copy + delete across drives
        self.log_move(pid, "trash", path, dest)
        return dest

    def trash_size(self):
        total = 0
        for dp, _, names in os.walk(self.trash):
            for n in names:
                try:
                    total += os.path.getsize(os.path.join(dp, n))
                except OSError:
                    pass
        return total

    def empty_trash(self):
        """Send everything in the app trash to the Windows Recycle Bin (no longer undoable here)."""
        n = 0
        for mid, new in self.db.execute("SELECT id, new_path FROM moves").fetchall():
            if self.in_trash(new) and os.path.exists(new):
                try:
                    to_recycle_bin(new)
                    self.db.execute("UPDATE moves SET op='recycled' WHERE id=?", (mid,))
                    n += 1
                except OSError:
                    pass
        self.db.commit()
        return n

    # ---- restoring
    def _ids_from(self, point_id):
        return [r[0] for r in self.db.execute(
            "SELECT id FROM points WHERE id>=? ORDER BY id DESC", (point_id,))]

    def revert_plan(self, point_id):
        """Dry run of undoing every point from point_id to the newest.
        Returns (point ids, [(from, to)] file moves, [(path, reason)] problems)."""
        ids = self._ids_from(point_id)
        added, removed = set(), set()

        def exists(p):
            n = self.norm(p)
            return n in added or (n not in removed and os.path.exists(p))

        steps, problems = [], []
        for pid in ids:
            for op, old, new in self.db.execute(
                    "SELECT op, old_path, new_path FROM moves WHERE point_id=? ORDER BY id DESC",
                    (pid,)).fetchall():
                if op == "recycled":
                    problems.append((old, "is in the Windows Recycle Bin, restore it from there"))
                elif not exists(new):
                    problems.append((old, f"the file is no longer at {new}"))
                elif exists(old):
                    problems.append((old, "something already exists at the original location"))
                else:
                    steps.append((new, old))
                    nn, no = self.norm(new), self.norm(old)
                    removed.add(nn)
                    added.discard(nn)
                    added.add(no)
                    removed.discard(no)
        return ids, steps, problems

    def revert(self, point_id, log_pid):
        """Really move the files back (newest change first), logging each move under log_pid."""
        done, problems = 0, []
        for pid in self._ids_from(point_id):
            for op, old, new in self.db.execute(
                    "SELECT op, old_path, new_path FROM moves WHERE point_id=? ORDER BY id DESC",
                    (pid,)).fetchall():
                if op == "recycled":
                    problems.append((old, "is in the Windows Recycle Bin, restore it from there"))
                elif not os.path.exists(new):
                    problems.append((old, f"the file is no longer at {new}"))
                elif os.path.exists(old):
                    problems.append((old, "something already exists at the original location"))
                else:
                    try:
                        os.makedirs(os.path.dirname(old), exist_ok=True)
                        shutil.move(new, old)
                        if log_pid is not None:
                            self.log_move(log_pid, "move", new, old)
                        done += 1
                    except OSError as e:
                        problems.append((old, str(e)))
        return done, problems

    def restore_library(self, point_id):
        """Put the library database back to the snapshot (app settings such as theme are kept)."""
        snap = self.db.execute("SELECT snapshot FROM points WHERE id=?", (point_id,)).fetchone()[0]
        self.lib.commit()
        settings = self.lib.execute("SELECT key, value FROM settings").fetchall()
        tmp = self.base / "restore_tmp.db"
        try:
            with gzip.open(self.base / snap, "rb") as g, open(tmp, "wb") as f:
                shutil.copyfileobj(g, f)
            src = sqlite3.connect(tmp)
            src.backup(self.lib)
            src.close()
        finally:
            tmp.unlink(missing_ok=True)
        ensure_schema(self.lib)  # the snapshot may predate newer columns
        self.lib.executemany("INSERT OR REPLACE INTO settings VALUES(?,?)", settings)
        self.lib.commit()


def file_hash(p):
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def image_details(p):
    """(width, height, file size in bytes); zeros when the file cannot be read."""
    try:
        with Image.open(p) as im:
            w, h = im.size
    except Exception:
        w = h = 0
    try:
        size = os.path.getsize(p)
    except OSError:
        size = 0
    return w, h, size


def details_worker(db_path, q, cancel):
    """Fills in width / height / size for images added before those columns existed."""
    try:
        db = sqlite3.connect(db_path, timeout=30)
        todo = db.execute("SELECT id, path FROM images WHERE width IS NULL").fetchall()
        q.put(("total", len(todo)))
        for n, (iid, path) in enumerate(todo, 1):
            if cancel.is_set():
                break
            w, h, size = image_details(path)
            db.execute("UPDATE images SET width=?, height=?, filesize=? WHERE id=?", (w, h, size, iid))
            if n % 100 == 0:
                db.commit()
                q.put(("progress", n))
        db.commit()
        db.close()
        q.put(("done", cancel.is_set()))
    except Exception as e:
        q.put(("error", str(e)))


def index_worker(sources, db_path, q, cancel, settle=0):
    """Runs in a background thread with its own database connection.
    sources: folders and/or image files. settle: skip files modified in the last N seconds
    (they may still be downloading); they are picked up on the next scan."""
    try:
        db = sqlite3.connect(db_path, timeout=30)
        known = {r[0] for r in db.execute("SELECT path FROM images")}
        files = []
        for src in sources:
            if cancel.is_set():
                break
            if os.path.isfile(src):
                if os.path.splitext(src)[1].lower() in EXTS:
                    files.append(str(Path(src)))
                continue
            for dirpath, _, names in os.walk(src):
                if cancel.is_set():
                    break
                for n in names:
                    if os.path.splitext(n)[1].lower() in EXTS:
                        files.append(str(Path(dirpath) / n))
        files = list(dict.fromkeys(files))
        q.put(("total", len(files)))
        added = skipped = failed = 0
        for n, f in enumerate(files, 1):
            if cancel.is_set():
                break
            if f in known:
                skipped += 1
            else:
                try:
                    if settle and time.time() - os.path.getmtime(f) < settle:
                        continue
                    p = Path(f)
                    taken, kind, prompt = file_info(p)
                    w, h, size = image_details(p)
                    db.execute("INSERT OR IGNORE INTO images(path,hash,taken,kind,prompt,width,height,filesize) "
                               "VALUES(?,?,?,?,?,?,?,?)", (f, file_hash(p), taken, kind, prompt, w, h, size))
                    added += 1
                except Exception:
                    failed += 1
            if n % 25 == 0:
                db.commit()
                q.put(("progress", n, added))
        db.commit()
        db.close()
        q.put(("done", added, skipped, failed, cancel.is_set()))
    except Exception as e:
        q.put(("error", str(e)))


_P = "replace(path, '/', '\\')"
NAME_SQL = f"replace({_P}, rtrim({_P}, replace({_P}, '\\', '')), '')"
SORTS = {
    "Newest first": " ORDER BY taken DESC, id",
    "Oldest first": " ORDER BY taken ASC, id",
    "Name A–Z": f" ORDER BY {NAME_SQL} COLLATE NOCASE ASC, id",
    "Name Z–A": f" ORDER BY {NAME_SQL} COLLATE NOCASE DESC, id",
    "Highest rated": " ORDER BY rating DESC, fav DESC, taken DESC, id",
    "Favourites first": " ORDER BY fav DESC, rating DESC, taken DESC, id",
}


def to_recycle_bin(path):
    """Send a file to the system trash or Recycle Bin (recoverable). Raises OSError on failure."""
    path = Path(path)
    if IS_WIN:
        import ctypes
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT),
                        ("pFrom", wintypes.LPCWSTR), ("pTo", wintypes.LPCWSTR),
                        ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                        ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]

        op = SHFILEOPSTRUCTW()
        op.wFunc = 3  # FO_DELETE
        op.pFrom = str(path.resolve()) + "\0"  # list must end with a double null
        op.fFlags = 0x40 | 0x10 | 0x4 | 0x400  # undo, no confirm, silent, no error UI
        if ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op)) != 0 or op.fAnyOperationsAborted:
            raise OSError("Could not move the file to the Recycle Bin")
        return
    try:
        from send2trash import send2trash
    except ImportError:
        send2trash = None
    if send2trash:
        try:
            send2trash(str(path))
            return
        except Exception as e:
            raise OSError(str(e))
    if IS_MAC:
        esc = str(path.resolve()).replace("\\", "\\\\").replace('"', '\\"')
        ok = _run(["osascript", "-e", f'tell application "Finder" to delete POSIX file "{esc}"'])
    else:
        ok = _run(["gio", "trash", str(path)]) or _run(["trash-put", str(path)])
    if not ok:
        raise OSError("Could not move the file to the trash (install send2trash, or gio / trash-cli)")


LIBRARY_FORMAT, LIBRARY_VERSION = "dewey-library", 1
SETTINGS_EXPORT_KEYS = ("theme", "thumb_size", "slideshow_seconds", "export_presets", "watch_enabled")


def _basename(path):
    return re.split(r"[\\/]", str(path))[-1]


def collect_library_data(db, ids=None, only_with_data=True, include_smart=True, include_settings=False):
    """Everything you have added to the library, keyed by image CONTENT (its hash), not by where the file sits,
    so it can be loaded on another computer. ids limits it to some images; None means the whole library."""
    idset = set(ids) if ids is not None else None
    tags = defaultdict(set)
    for iid, t in db.execute("SELECT image_id, tag FROM tags"):
        tags[iid].add(t)
    names = {r[0]: r[1] for r in db.execute("SELECT id, name FROM albums")}
    in_albums = defaultdict(set)
    for aid, iid in db.execute("SELECT album_id, image_id FROM album_images"):
        if aid in names:
            in_albums[iid].add(names[aid])
    entries = {}
    for iid, path, h, kind, fav, rating, size in db.execute(
            "SELECT id, path, hash, kind, fav, rating, filesize FROM images"):
        if not h or (idset is not None and iid not in idset):
            continue
        e = entries.setdefault(h, {"name": _basename(path), "size": size or 0, "kind": kind or "other",
                                   "tags": set(), "fav": 0, "rating": 0, "albums": set()})
        e["tags"] |= tags[iid]
        e["fav"] = max(e["fav"], fav or 0)
        e["rating"] = max(e["rating"], rating or 0)
        e["albums"] |= in_albums[iid]
        if e["kind"] == "other" and kind:
            e["kind"] = kind
    images, used_albums = [], set()
    for h, e in sorted(entries.items(), key=lambda kv: (kv[1]["name"].lower(), kv[0])):
        if only_with_data and not (e["tags"] or e["fav"] or e["rating"] or e["albums"]):
            continue
        item = {"hash": h, "name": e["name"], "kind": e["kind"]}
        if e["size"]:
            item["size"] = e["size"]
        if e["tags"]:
            item["tags"] = sorted(e["tags"])
        if e["fav"]:
            item["fav"] = 1
        if e["rating"]:
            item["rating"] = e["rating"]
        if e["albums"]:
            item["albums"] = sorted(e["albums"])
            used_albums |= e["albums"]
        images.append(item)
    albums = [{"name": n, "pos": pos} for n, pos in db.execute("SELECT name, pos FROM albums ORDER BY pos, name")
              if idset is None or n in used_albums]
    smart = []
    if include_smart:
        for name, pos, spec in db.execute("SELECT name, pos, spec FROM smart ORDER BY pos, name"):
            d = json.loads(spec)
            side = d.get("side") or ["all", None]
            if side[0] == "album":  # local album ids mean nothing elsewhere: carry the name
                d["side"] = ["album_name", names.get(side[1])]
            smart.append({"name": name, "pos": pos, "spec": d})
    settings = {}
    if include_settings:
        settings = {k: v for k, v in db.execute("SELECT key, value FROM settings") if k in SETTINGS_EXPORT_KEYS}
    return {"format": LIBRARY_FORMAT, "version": LIBRARY_VERSION,
            "exported": datetime.now().isoformat(timespec="seconds"),
            "images": images, "albums": albums, "smart": smart, "settings": settings}


def parse_library_data(text):
    """Read and check a library data file. Returns (clean data, None) or (None, message)."""
    try:
        d = json.loads(text)
    except ValueError:
        return None, "That file is not valid JSON, so it is not a Dewey library file."
    if not isinstance(d, dict) or d.get("format") != LIBRARY_FORMAT:
        return None, "That file is not a Dewey library data file."
    if not isinstance(d.get("version"), int) or d["version"] > LIBRARY_VERSION:
        return None, "That file was made by a newer version of Dewey. Update Dewey, then try again."
    images = []
    for e in d.get("images") or []:
        if not isinstance(e, dict) or not isinstance(e.get("hash"), str) or not e["hash"]:
            continue
        try:
            rating = min(max(int(e.get("rating", 0)), 0), 5)
        except (TypeError, ValueError):
            rating = 0
        kind = e.get("kind") if e.get("kind") in ("photo", "ai", "other") else None
        images.append({"hash": e["hash"], "name": str(e.get("name", "")), "kind": kind,
                       "tags": sorted({str(t).strip().lower() for t in e.get("tags", []) if str(t).strip()}),
                       "fav": 1 if e.get("fav") else 0, "rating": rating,
                       "albums": sorted({str(a).strip() for a in e.get("albums", []) if str(a).strip()})})
    albums = [{"name": str(a.get("name", "")).strip(), "pos": a.get("pos")} for a in d.get("albums") or []
              if isinstance(a, dict) and str(a.get("name", "")).strip()]
    smart = [{"name": str(a.get("name", "")).strip(), "pos": a.get("pos"), "spec": a.get("spec")}
             for a in d.get("smart") or [] if isinstance(a, dict) and str(a.get("name", "")).strip()
             and isinstance(a.get("spec"), dict)]
    settings = {k: str(v) for k, v in (d.get("settings") or {}).items() if k in SETTINGS_EXPORT_KEYS}
    return {"exported": d.get("exported", ""), "images": images, "albums": albums, "smart": smart,
            "settings": settings}, None


def apply_import(db, data, mode="merge", apply_types=False, apply_smart=True, apply_settings=False, dry_run=False):
    """Put library data from a file onto the images here, matched by content. Merge adds to what you have
    (tags are combined, the higher rating and any favourite win). Replace makes each matched image exactly as
    in the file. Nothing changes for images that are not in the file. A dry run reports the same numbers
    and then undoes itself. Returns a dict of counts and the unmatched images."""
    st = {"in_file": len(data["images"]), "matched_hashes": 0, "matched_images": 0, "unmatched": [],
          "tags_added": 0, "tags_removed": 0, "ratings_changed": 0, "favs_changed": 0, "kinds_changed": 0,
          "album_links_added": 0, "albums_created": 0, "smart_added": 0, "smart_replaced": 0,
          "smart_skipped": [], "settings_applied": 0}
    db.commit()
    db.execute("SAVEPOINT dewey_import")
    try:
        by_hash = defaultdict(list)
        for iid, h in db.execute("SELECT id, hash FROM images"):
            by_hash[h].append(iid)
        album_ids = {r[1].lower(): r[0] for r in db.execute("SELECT id, name FROM albums")}

        def album_id(name):
            key = name.lower()
            if key not in album_ids:
                pos = db.execute("SELECT COALESCE(MAX(pos), 0) + 1 FROM albums").fetchone()[0]
                album_ids[key] = db.execute("INSERT INTO albums(name, pos) VALUES(?,?)", (name, pos)).lastrowid
                st["albums_created"] += 1
            return album_ids[key]

        for a in data["albums"]:
            album_id(a["name"])
        for e in data["images"]:
            ids = by_hash.get(e["hash"])
            if not ids:
                st["unmatched"].append((e["name"] or "(unnamed)", e["hash"][:8]))
                continue
            st["matched_hashes"] += 1
            st["matched_images"] += len(ids)
            for iid in ids:
                cur_fav, cur_rating, cur_kind = db.execute("SELECT fav, rating, kind FROM images WHERE id=?", (iid,)).fetchone()
                cur_fav, cur_rating = cur_fav or 0, cur_rating or 0
                if mode == "replace":
                    st["tags_removed"] += db.execute("DELETE FROM tags WHERE image_id=?", (iid,)).rowcount
                    db.execute("DELETE FROM album_images WHERE image_id=?", (iid,))
                for t in e["tags"]:
                    st["tags_added"] += db.execute("INSERT OR IGNORE INTO tags VALUES(?,?)", (iid, t)).rowcount
                new_rating = e["rating"] if mode == "replace" else max(cur_rating, e["rating"])
                new_fav = e["fav"] if mode == "replace" else max(cur_fav, e["fav"])
                if new_rating != cur_rating:
                    db.execute("UPDATE images SET rating=? WHERE id=?", (new_rating, iid))
                    st["ratings_changed"] += 1
                if new_fav != cur_fav:
                    db.execute("UPDATE images SET fav=? WHERE id=?", (new_fav, iid))
                    st["favs_changed"] += 1
                if apply_types and e["kind"] and e["kind"] != cur_kind:
                    db.execute("UPDATE images SET kind=? WHERE id=?", (e["kind"], iid))
                    st["kinds_changed"] += 1
                for name in e["albums"]:
                    st["album_links_added"] += db.execute("INSERT OR IGNORE INTO album_images VALUES(?,?)",
                                                          (album_id(name), iid)).rowcount
        if apply_smart:
            for sm in data["smart"]:
                spec = dict(sm["spec"])
                side = list(spec.get("side") or ["all", None])
                if side[0] == "album_name":
                    aid = album_ids.get(str(side[1] or "").lower())
                    if aid is None:
                        st["smart_skipped"].append((sm["name"], "its album is not in this library"))
                        continue
                    spec["side"] = ["album", aid]
                row = db.execute("SELECT id FROM smart WHERE name=?", (sm["name"],)).fetchone()
                if row and mode == "replace":
                    db.execute("UPDATE smart SET spec=? WHERE id=?", (json.dumps(spec), row[0]))
                    st["smart_replaced"] += 1
                elif row:
                    st["smart_skipped"].append((sm["name"], "you already have one with that name"))
                else:
                    pos = db.execute("SELECT COALESCE(MAX(pos), 0) + 1 FROM smart").fetchone()[0]
                    db.execute("INSERT INTO smart(name, pos, spec) VALUES(?,?,?)", (sm["name"], pos, json.dumps(spec)))
                    st["smart_added"] += 1
        if apply_settings:
            for k, v in data["settings"].items():
                db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, v))
                st["settings_applied"] += 1
        if dry_run:
            db.execute("ROLLBACK TO dewey_import")
        db.execute("RELEASE dewey_import")
    except Exception:
        db.execute("ROLLBACK TO dewey_import")
        db.execute("RELEASE dewey_import")
        raise
    if not dry_run:
        db.commit()
    return st


def _is_win_path(p):
    return bool(re.match(r"^[A-Za-z]:([\\/]|$)", p)) or p.startswith("\\\\")


def relocate_path(path, old, new):
    """The path after moving the folder `old` to `new`, or None when path is not inside `old`. Works across
    systems: a Windows path such as C:/Users/me/Pictures can become /home/me/Pictures (the separators are
    converted)."""
    old, new = old.strip().rstrip("/\\"), new.strip().rstrip("/\\")
    if not old or not new:
        return None
    norm = (lambda t: t.replace("\\", "/").lower()) if _is_win_path(old) else (lambda t: t.replace("\\", "/"))
    np_, no = norm(path), norm(old)
    if np_ == no:
        rest = ""
    elif np_.startswith(no + "/") and len(np_) == len(path):
        rest = path[len(old):]
    else:
        return None
    sep = "\\" if _is_win_path(new) else "/"
    return new + rest.replace("\\", sep).replace("/", sep)


def plan_relocate(db, old, new, check_limit=5000):
    """Preview of a folder change: how many images would move, how many would clash with images already at the
    new place, and (for the first check_limit) how many files really exist there."""
    taken = {r[0] for r in db.execute("SELECT path FROM images")}
    moves, clashes = [], 0
    for iid, path in db.execute("SELECT id, path FROM images"):
        target = relocate_path(path, old, new)
        if target is None:
            continue
        if target == path:
            continue
        if target in taken:
            clashes += 1
        else:
            moves.append((iid, target))
            taken.add(target)
    checked = moves[:check_limit]
    return {"moves": moves, "clashes": clashes, "checked": len(checked),
            "exist": sum(1 for _, t in checked if os.path.exists(t))}


def apply_relocate(db, old, new, include_watch=True):
    plan = plan_relocate(db, old, new, check_limit=0)
    db.executemany("UPDATE images SET path=? WHERE id=?", [(t, i) for i, t in plan["moves"]])
    watch = 0
    if include_watch:
        for (folder,) in db.execute("SELECT folder FROM watch").fetchall():
            target = relocate_path(folder, old, new)
            if target and target != folder:
                db.execute("INSERT OR IGNORE INTO watch VALUES(?)", (target,))
                db.execute("DELETE FROM watch WHERE folder=?", (folder,))
                watch += 1
    db.commit()
    return len(plan["moves"]), plan["clashes"], watch


def common_folder(paths):
    """The deepest folder that holds every path (works for either kind of separator)."""
    parts = [re.split(r"[\\/]", p)[:-1] for p in paths]
    if not parts:
        return ""
    keep = []
    for group in zip(*parts):
        if len({g.lower() for g in group}) != 1:
            break
        keep.append(group[0])
    if not keep:
        return ""
    sep = "\\" if _is_win_path(paths[0]) else "/"
    return sep.join(keep) if keep[0] != "" else "/" + sep.join(keep[1:])


THEMES = {
    "light": dict(bg="#f0f0f0", fg="#000000", field="#ffffff", sel="#3b82f6", selfg="#ffffff",
                  btn="#e1e1e1", btn_active="#d0d0d0", border="#adadad", dim="#6d6d6d"),
    "dark": dict(bg="#1e1f22", fg="#e6e6e6", field="#2b2d31", sel="#3b82f6", selfg="#ffffff",
                 btn="#3a3d42", btn_active="#4a4d54", border="#3a3d42", dim="#8a8f98"),
}

COL_SEL, COL_FAV = "#3b82f6", "#f5c518"


def build_name(pattern, n, taken, kind, tag, stem):
    """Expand a rename pattern: {date} {type} {tag} {name} {n} {n:03}"""
    s = re.sub(r"\{n(?::(\d+))?\}", lambda m: str(n).zfill(int(m.group(1) or 0)), pattern)
    s = (s.replace("{date}", taken[:10]).replace("{type}", kind)
          .replace("{tag}", tag or "untagged").replace("{name}", stem))
    return safe_name(s)


EXPORT_FORMATS = {"JPG": ".jpg", "PNG": ".png", "WebP": ".webp"}
EXPORT_MODES = ["Keep original size", "Percentage", "Longest edge (px)", "Exact width (px)",
                "Exact height (px)", "Fit inside box (px)"]
EXPORT_DEFAULTS = dict(format="Keep original", quality=90, mode="Keep original size", a="", b="",
                       enlarge=False, bg="#ffffff", keep_meta=False, pattern="{name}")
EXPORT_PRESETS = {
    "Web, 1600 px JPG": dict(format="JPG", quality=85, mode="Longest edge (px)", a="1600", b="",
                             enlarge=False, bg="#ffffff", keep_meta=False, pattern="{name}"),
    "Share, 1080 px JPG": dict(format="JPG", quality=88, mode="Longest edge (px)", a="1080", b="",
                               enlarge=False, bg="#ffffff", keep_meta=False, pattern="{name}"),
    "Thumbnails, 400 px WebP": dict(format="WebP", quality=80, mode="Longest edge (px)", a="400", b="",
                                    enlarge=False, bg="#ffffff", keep_meta=False, pattern="{name}"),
    "High quality JPG, full size": dict(format="JPG", quality=95, mode="Keep original size", a="", b="",
                                        enlarge=False, bg="#ffffff", keep_meta=False, pattern="{name}"),
    "Full size PNG, no metadata": dict(format="PNG", quality=90, mode="Keep original size", a="", b="",
                                       enlarge=False, bg="#ffffff", keep_meta=False, pattern="{name}"),
    "Half size, same format": dict(format="Keep original", quality=90, mode="Percentage", a="50", b="",
                                   enlarge=False, bg="#ffffff", keep_meta=False, pattern="{name}"),
}


def parse_color(text):
    t = (text or "").strip().lstrip("#")
    if len(t) == 3:
        t = "".join(c * 2 for c in t)
    try:
        if len(t) != 6:
            raise ValueError
        return tuple(int(t[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        raise ValueError("The background colour must look like #ffffff.")


def target_size(iw, ih, mode, a, b, enlarge):
    """Output size for a resize mode. Proportions are always kept."""
    if mode == "Percentage":
        scale = a / 100.0
    elif mode == "Longest edge (px)":
        scale = a / max(iw, ih)
    elif mode == "Exact width (px)":
        scale = a / iw
    elif mode == "Exact height (px)":
        scale = a / ih
    elif mode == "Fit inside box (px)":
        scale = min(a / iw, b / ih)
    else:
        return iw, ih
    if not enlarge:
        scale = min(scale, 1.0)
    if max(iw, ih) * scale > 30000:  # a safety limit, not a real-world one
        scale = 30000 / max(iw, ih)
    return max(1, round(iw * scale)), max(1, round(ih * scale))


def out_format(src, fmt):
    """The format an image will be written in ('Keep original' follows the file; GIF becomes PNG)."""
    if fmt in EXPORT_FORMATS:
        return fmt
    ext = os.path.splitext(str(src))[1].lower()
    return "JPG" if ext in (".jpg", ".jpeg") else "WebP" if ext == ".webp" else "PNG"


def build_export_opts(form):
    """Check the dialog's values. Returns (options for export_one, None) or (None, message)."""
    f = {**EXPORT_DEFAULTS, **form}
    if f["format"] not in ("Keep original", *EXPORT_FORMATS):
        return None, "Choose a format."
    try:
        q = int(f["quality"])
    except (TypeError, ValueError):
        return None, "Quality must be a number from 1 to 100."
    if not 1 <= q <= 100:
        return None, "Quality must be a number from 1 to 100."
    mode, a, b = f["mode"], None, None
    if mode not in EXPORT_MODES:
        return None, "Choose how to resize."

    def number(key, label, lo, hi):
        try:
            v = float(str(f[key]).strip().replace(",", "."))
        except ValueError:
            return None, f"Enter a number for {label}."
        if v != v or not lo <= v <= hi:
            return None, f"{label.capitalize()} must be between {lo} and {hi}."
        return v, None

    if mode != "Keep original size":
        lim = (1, 1000) if mode == "Percentage" else (1, 30000)
        label = "the percentage" if mode == "Percentage" else "the size in pixels"
        if mode == "Fit inside box (px)":
            a, err = number("a", "the box width", *lim)
            if err:
                return None, err
            b, err = number("b", "the box height", *lim)
        else:
            a, err = number("a", label, *lim)
        if err:
            return None, err
    try:
        bg = parse_color(f["bg"])
    except ValueError as e:
        return None, str(e)
    pattern = (f["pattern"] or "").strip()
    if not pattern:
        return None, "Enter a file name pattern, for example {name}."
    return dict(format=f["format"], quality=q, mode=mode, a=a, b=b, enlarge=bool(f["enlarge"]),
                bg=f["bg"], bg_rgb=bg, keep_meta=bool(f["keep_meta"]), pattern=pattern), None


def oriented_size(path, w, h):
    """Size as it will look after phone-style rotation (EXIF orientation 5 to 8 swaps width and height)."""
    try:
        with Image.open(path) as im:
            if im.getexif().get(0x0112, 1) in (5, 6, 7, 8):
                return im.height, im.width
            return im.width, im.height
    except Exception:
        return w, h


def plan_export(rows, o, dest, tag_of, exact_first=12):
    """rows: (id, path, taken, kind, width, height). Plans every output: unique file name in dest,
    input and output size. Names never overwrite existing files or each other."""
    dest, used, plan = Path(dest), set(), []
    needs_size = "{w}" in o["pattern"] or "{h}" in o["pattern"]
    key = lambda p: os.path.normcase(os.path.normpath(str(p)))
    for n, (iid, path, taken, kind, w, h) in enumerate(rows, 1):
        src = Path(path)
        if not (w and h):
            w, h = image_details(src)[:2]
        if n <= exact_first or needs_size:
            w, h = oriented_size(src, w, h)
        nw, nh = target_size(w, h, o["mode"], o["a"], o["b"], o["enlarge"]) if w and h else (w, h)
        ext = EXPORT_FORMATS[out_format(src, o["format"])]
        pattern = o["pattern"].replace("{w}", str(nw)).replace("{h}", str(nh))
        stem = build_name(pattern, n, taken or "0000-00-00", kind or "other", tag_of(iid), src.stem)
        cand, k = dest / (stem + ext), 1
        while key(cand) in used or cand.exists():
            cand, k = dest / f"{stem}_{k}{ext}", k + 1
        used.add(key(cand))
        plan.append({"id": iid, "src": src, "dest": cand, "size_in": (w, h), "size_out": (nw, nh)})
    return plan


def export_one(src, dest, o):
    """Write one resized / converted copy. The original is never touched; the file is written under a
    temporary name and renamed, so a cancelled run leaves no half-written images."""
    fmt = out_format(src, o["format"])
    keep = o["keep_meta"]
    with Image.open(src) as im0:
        im0.load()
        text = dict(getattr(im0, "text", None) or {}) if keep else {}
        icc = im0.info.get("icc_profile")  # colour profile: colour data, not private data, so always kept
        im = ImageOps.exif_transpose(im0)  # phone photos come out the right way up
        exif = None
        if keep:
            ex = im.getexif()
            ex.pop(0x0112, None)  # orientation is already applied
            exif = ex.tobytes() if len(ex) else None
        if im is im0:
            im = im0.copy()
    has_alpha = im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)
    if fmt == "JPG":
        if has_alpha:  # JPG cannot be see-through: lay it on the chosen background
            rgba = im.convert("RGBA")
            flat = Image.new("RGB", rgba.size, o.get("bg_rgb") or parse_color(o.get("bg", "#ffffff")))
            flat.paste(rgba, mask=rgba.getchannel("A"))
            im = flat
        else:
            im = im.convert("RGB")
    elif fmt == "PNG":
        if im.mode not in ("RGB", "RGBA", "L", "LA"):
            im = im.convert("RGBA" if has_alpha else "RGB")
    else:
        im = im.convert("RGBA" if has_alpha else "RGB")
    iw, ih = im.size
    nw, nh = target_size(iw, ih, o["mode"], o["a"], o["b"], o["enlarge"])
    if (nw, nh) != (iw, ih):
        im = im.resize((nw, nh), Image.LANCZOS if nw * nh <= iw * ih else Image.BICUBIC)
    kw = {}
    if icc:
        kw["icc_profile"] = icc
    if exif:
        kw["exif"] = exif
    q = int(o["quality"])
    if fmt == "JPG":
        kw.update(quality=q, optimize=True)
    elif fmt == "PNG":
        kw["optimize"] = True
        if text:  # AI prompts live in PNG text chunks, so they only survive into PNG output
            info = PngInfo()
            for k, v in text.items():
                info.add_text(str(k), str(v))
            kw["pnginfo"] = info
    else:
        kw.update(quality=q, method=4, lossless=q >= 100)
    dest = Path(dest)
    tmp = dest.with_name(dest.name + ".part")
    try:
        im.save(tmp, format={"JPG": "JPEG", "PNG": "PNG", "WebP": "WEBP"}[fmt], **kw)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink()
    return im.size


def export_worker(jobs, opts, q, cancel):
    """Background thread: jobs = [(src, dest)]."""
    ok = failed = 0
    errors = []
    for n, (src, dest) in enumerate(jobs, 1):
        if cancel.is_set():
            break
        try:
            export_one(src, dest, opts)
            ok += 1
        except Exception as e:
            failed += 1
            errors.append((str(src), str(e)))
        q.put(("progress", n, len(jobs)))
    q.put(("done", ok, failed, errors[:25], cancel.is_set()))


# Markers some AI tools leave in a file's embedded metadata (IPTC/XMP "digital source type")
AI_MARKERS = (b"trainedAlgorithmicMedia", b"Made with Google AI")


def file_info(p):
    taken, kind, prompt = None, "other", None
    try:
        img = Image.open(p)
        raw = img.getexif().get(306)
        if raw:
            taken = datetime.strptime(raw, "%Y:%m:%d %H:%M:%S").isoformat()
            kind = "photo"
        meta = getattr(img, "text", {}) or {}
        prompt = meta.get("parameters") or meta.get("prompt")
        if prompt:
            kind = "ai"
    except Exception:
        pass
    if kind != "ai":
        try:
            with open(p, "rb") as f:
                head = f.read(512 * 1024)
            name = p.name.lower()
            if any(m in head for m in AI_MARKERS) or "gemini" in name or "generated_image" in name:
                kind = "ai"
        except OSError:
            pass
    taken = taken or datetime.fromtimestamp(p.stat().st_mtime).isoformat()
    return taken, kind, prompt


class App:
    def __init__(self, root):
        self.root = root
        root.title("Dewey")
        root.geometry("1280x740")
        self.db = sqlite3.connect(DB_PATH, timeout=30)
        ensure_schema(self.db)
        self.backup_library()
        try:
            self.restore = RestoreStore(self.db)
        except Exception:  # e.g. folder not writable: the app still works, just without restore points
            self.restore = None
        self.page, self.rows, self.total = 0, [], 0
        self.cache, self.cols = {}, 5
        self.normal_bg = root.cget("bg")
        self.selected, self.primary, self.anchor = set(), None, None
        self.sel_path, self.widgets = None, {}
        self.side_filter, self.side_items = ("all", None), []
        self.debounce = None
        self.placeholder = None
        self.thumb_state, self.thumb_q, self.thumb_left = {"token": 0}, queue.Queue(), set()
        self.index_job, self.index_thread = None, None
        self.detail_job = None
        self.active_smart = None
        self.default_theme = ttk.Style().theme_use()
        row = self.db.execute("SELECT value FROM settings WHERE key='theme'").fetchone()
        self.theme = row[0] if row and row[0] in THEMES else "light"
        row = self.db.execute("SELECT value FROM settings WHERE key='thumb_size'").fetchone()
        self.thumb_size = int(row[0]) if row and row[0].isdigit() and int(row[0]) in SIZES else THUMB
        self.apply_theme(self.theme, walk=False)
        self.build_ui()
        self.refresh()
        self.apply_theme(self.theme)
        self.setup_dnd()
        self.setup_keys()
        self.root.after(2000, self.watch_tick)
        self.root.after(1500, self.start_details)

    # ---------- UI ----------
    def build_ui(self):
        top = ttk.Frame(self.root)
        top.pack(fill="x", padx=8, pady=6)
        ttk.Button(top, text="Add folder…", command=self.add_folder).pack(side="left")
        ttk.Label(top, text="  Search:").pack(side="left")
        self.search_var = tk.StringVar()
        e = ttk.Entry(top, textvariable=self.search_var, width=24)
        e.pack(side="left")
        self.search_entry = e
        e.bind("<KeyRelease>", self.on_search_key)
        self.kind_var = tk.StringVar(value="all")
        cb = ttk.Combobox(top, textvariable=self.kind_var, width=8, state="readonly",
                          values=["all", "photo", "ai", "other"])
        cb.pack(side="left", padx=6)
        cb.bind("<<ComboboxSelected>>", lambda e: self.reset_page())
        ttk.Button(top, text="Find duplicates", command=self.show_duplicates).pack(side="left")
        ttk.Button(top, text="Sort into folders…", command=self.sort_dialog).pack(side="left", padx=6)
        ttk.Label(top, text="Mark showing as:").pack(side="left")
        self.mark_var = tk.StringVar(value="ai")
        ttk.Combobox(top, textvariable=self.mark_var, width=6, state="readonly",
                     values=["photo", "ai", "other"]).pack(side="left", padx=4)
        ttk.Button(top, text="Apply", command=self.mark_showing).pack(side="left")
        self.status = ttk.Label(top, text="")
        self.status.pack(side="right")
        self.theme_btn = ttk.Button(top, text="Dark mode", command=self.toggle_theme)
        self.theme_btn.pack(side="right", padx=8)
        ttk.Button(top, text="?", width=3, command=self.show_shortcuts).pack(side="right")

        top2 = ttk.Frame(self.root)
        top2.pack(fill="x", padx=8)
        self.top2 = top2
        ttk.Label(top2, text="Sort:").pack(side="left")
        self.sort_var = tk.StringVar(value="Newest first")
        sc = ttk.Combobox(top2, textvariable=self.sort_var, width=16, state="readonly",
                          values=list(SORTS))
        sc.pack(side="left", padx=4)
        sc.bind("<<ComboboxSelected>>", lambda e: self.reset_page())
        self.filter_btn = ttk.Button(top2, text="Filters ▾", command=self.toggle_filters)
        self.filter_btn.pack(side="left", padx=(8, 0))
        self.build_filter_bar()
        ttk.Button(top2, text="Clean up missing files…", command=self.cleanup_missing).pack(
            side="left", padx=(12, 4))
        ttk.Button(top2, text="Delete duplicates…", command=self.delete_duplicates_dialog).pack(
            side="left")
        ttk.Button(top2, text="Watch folders…", command=self.watch_dialog).pack(side="left", padx=4)
        ttk.Button(top2, text="Find similar…", command=self.similar_dialog).pack(side="left")
        ttk.Button(top2, text="Restore points…", command=self.restore_dialog).pack(side="left", padx=4)
        self.prog = ttk.Frame(top2)  # shown only while a folder is being indexed
        self.prog_label = ttk.Label(self.prog, text="")
        self.prog_label.pack(side="left", padx=6)
        self.prog_bar = ttk.Progressbar(self.prog, length=220, mode="determinate")
        self.prog_bar.pack(side="left")
        ttk.Button(self.prog, text="Cancel", command=self.cancel_index).pack(side="left", padx=6)

        main = ttk.Frame(self.root)
        main.pack(fill="both", expand=True, padx=8)

        # browse sidebar (left)
        side = ttk.Frame(main, width=190)
        side.pack(side="left", fill="y", padx=(0, 8))
        side.pack_propagate(False)
        ttk.Label(side, text="Browse", font=("", 10, "bold")).pack(anchor="w")
        self.side_list = tk.Listbox(side, exportselection=False, activestyle="none")
        self.side_list.pack(fill="both", expand=True)
        self.side_list.bind("<<ListboxSelect>>", self.on_side_select)
        for seq in (("<Button-2>", "<Control-Button-1>", "<Button-3>") if IS_MAC else ("<Button-3>",)):
            self.side_list.bind(seq, self.on_side_menu)  # a Mac's right-click is Button-2 or Ctrl-click

        # detail panel (right)
        d = ttk.Frame(main, width=310)
        d.pack(side="right", fill="y", padx=(8, 0))
        d.pack_propagate(False)
        self.preview = ttk.Label(d, text="Select an image", anchor="center")
        self.preview.pack(fill="x", pady=4)
        self.info = ttk.Label(d, text="", wraplength=290, justify="left")
        self.info.pack(fill="x")
        ttk.Label(d, text="Tags (comma separated):").pack(anchor="w", pady=(8, 0))
        self.tags_var = tk.StringVar()
        te = ttk.Entry(d, textvariable=self.tags_var)
        te.pack(fill="x")
        te.bind("<Return>", lambda e: self.save_tags())
        trow = ttk.Frame(d)
        trow.pack(fill="x", pady=4)
        ttk.Button(trow, text="Save", command=self.save_tags).pack(side="left")
        ttk.Button(trow, text="Add to all selected", command=self.add_tags_selected).pack(side="left", padx=4)
        ttk.Button(trow, text="Remove", command=self.remove_tags_selected).pack(side="left")
        frow = ttk.Frame(d)
        frow.pack(fill="x", pady=(0, 4))
        self.fav_var = tk.BooleanVar()
        self.rating_var = tk.StringVar(value="0")
        ttk.Checkbutton(frow, text="♥ Favourite", variable=self.fav_var,
                        command=self.apply_fav).pack(side="left")
        ttk.Label(frow, text="   Rating:").pack(side="left")
        rc = ttk.Combobox(frow, textvariable=self.rating_var, width=3, state="readonly",
                          values=["0", "1", "2", "3", "4", "5"])
        rc.pack(side="left")
        rc.bind("<<ComboboxSelected>>", lambda e: self.apply_rating())
        arow = ttk.Frame(d)
        arow.pack(fill="x", pady=(0, 4))
        self.album_btn = ttk.Menubutton(arow, text="Add to album ▾")
        self.album_menu = tk.Menu(self.album_btn, tearoff=0, postcommand=self.fill_album_menu)
        self.album_btn.config(menu=self.album_menu)
        self.album_btn.pack(side="left")
        ttk.Button(arow, text="Remove from album", command=self.remove_from_album).pack(side="left", padx=4)
        mrow = ttk.Frame(d)
        mrow.pack(fill="x", pady=(0, 4))
        ttk.Button(mrow, text="Manage tags…", command=self.tag_dialog).pack(side="left")
        ttk.Button(mrow, text="Save view…", command=self.save_smart).pack(side="left", padx=4)
        crow = ttk.Frame(d)
        crow.pack(fill="x", pady=(0, 4))
        ttk.Button(crow, text="Compare 2 selected", command=self.compare_selected).pack(side="left")
        ttk.Button(crow, text="Export…", command=self.export_dialog).pack(side="left", padx=4)
        lrow = ttk.Frame(d)
        lrow.pack(fill="x", pady=(0, 4))
        ttk.Button(lrow, text="Library data…", command=self.library_data_dialog).pack(side="left")
        row = ttk.Frame(d)
        row.pack(fill="x")
        ttk.Button(row, text="View", command=lambda: self.open_viewer(self.primary)).pack(side="left")
        ttk.Button(row, text="Open", command=self.open_file).pack(side="left", padx=4)
        ttk.Button(row, text="Show in folder", command=self.show_in_folder).pack(side="left")
        prow = ttk.Frame(d)
        prow.pack(fill="x", pady=(8, 0))
        ttk.Label(prow, text="Prompt / metadata:").pack(side="left")
        ttk.Button(prow, text="Copy", command=self.copy_prompt).pack(side="right")
        self.prompt = tk.Text(d, height=8, wrap="word", state="disabled")
        self.prompt.pack(fill="both", expand=True)

        # grid (left)
        left = ttk.Frame(main)
        left.pack(side="left", fill="both", expand=True)
        self.canvas = tk.Canvas(left, highlightthickness=0)
        sb = ttk.Scrollbar(left, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.grid_frame = ttk.Frame(self.canvas)
        self.canvas.create_window((0, 0), window=self.grid_frame, anchor="nw")
        self.grid_frame.bind("<Configure>",
                             lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self.on_resize)
        self.wheel_acc = 0.0
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.canvas.bind_all(seq, self.on_grid_wheel)

        pager = ttk.Frame(self.root)
        pager.pack(fill="x", pady=6)
        ttk.Button(pager, text="◀ Prev", command=lambda: self.change_page(-1)).pack(side="left", padx=8)
        self.page_label = ttk.Label(pager, text="")
        self.page_label.pack(side="left")
        ttk.Button(pager, text="Next ▶", command=lambda: self.change_page(1)).pack(side="left", padx=8)
        self.sel_label = ttk.Label(pager, text="")
        self.sel_label.pack(side="left", padx=12)
        ttk.Button(pager, text="Select page", command=self.select_page).pack(side="left")
        ttk.Button(pager, text="Clear selection", command=self.clear_selection).pack(side="left", padx=4)
        ttk.Button(pager, text="Rename…", command=self.rename_dialog).pack(side="left")
        ttk.Label(pager, text="Ctrl-click / Shift-click to select several").pack(side="right", padx=8)
        self.size_label = ttk.Label(pager, text=f"{self.thumb_size}px", width=6)
        self.size_label.pack(side="right")
        self.size_scale = ttk.Scale(pager, from_=0, to=len(SIZES) - 1, length=140,
                                    command=self.on_size_drag)
        self.size_scale.set(SIZES.index(self.thumb_size))
        self.size_scale.pack(side="right")
        self.size_scale.bind("<ButtonRelease-1>", self.on_size_release)
        ttk.Label(pager, text="Thumbnail size").pack(side="right", padx=6)
        for seq in ("<Control-MouseWheel>", "<Control-Button-4>", "<Control-Button-5>"):
            self.canvas.bind_all(seq, self.on_zoom_wheel)
        if IS_MAC:
            self.canvas.bind_all("<Command-MouseWheel>", self.on_zoom_wheel)

    def on_resize(self, event):
        cols = max(1, event.width // (self.thumb_size + 16))
        if cols != self.cols:
            self.cols = cols
            self.render()

    def on_search_key(self, _):
        if self.debounce:
            self.root.after_cancel(self.debounce)
        self.debounce = self.root.after(300, self.reset_page)

    # ---------- data ----------
    def current_spec(self):
        fv = getattr(self, "fvars", None)
        sort_var = getattr(self, "sort_var", None)
        return {"side": list(self.side_filter), "search": self.search_var.get().strip(),
                "kind": self.kind_var.get(),
                "filters": {k: v.get() for k, v in fv.items()} if fv else {},
                "sort": sort_var.get() if sort_var else "Newest first"}

    def where(self):
        return where_sql(self.current_spec())

    def reset_page(self):
        self.active_smart = None  # any change of view leaves a smart album
        self.page = 0
        self.refresh()

    def change_page(self, delta):
        last = max(0, (self.total - 1) // self.page_size)
        self.page = min(max(0, self.page + delta), last)
        self.refresh()

    def refresh(self):
        w, p = self.where()
        self.total = self.db.execute("SELECT COUNT(*) FROM images" + w, p).fetchone()[0]
        self.rows = self.db.execute(
            "SELECT id, path, fav FROM images" + w + SORTS[self.sort_var.get()] + " LIMIT ? OFFSET ?",
            p + [self.page_size, self.page * self.page_size]).fetchall()
        pages = max(1, (self.total + self.page_size - 1) // self.page_size)
        self.page_label.config(text=f"Page {self.page + 1} of {pages}  ({self.total} images)")
        self.render()
        self.selected &= {r[0] for r in self.rows}
        if self.primary not in self.selected:
            self.primary = next(iter(self.selected), None)
        self.update_selection()
        self.refresh_sidebar()

    def thumb_image(self, path):
        """Cached PhotoImage, or a grey placeholder until the background loader fills it in."""
        if path in self.cache:
            return self.cache[path]
        if self.placeholder is None:
            self.placeholder = to_photo(Image.new("RGB", (self.thumb_size, self.thumb_size), "#cccccc"))
        return self.placeholder

    @property
    def page_size(self):
        """Smaller thumbnails fit more on a page; bigger ones fewer."""
        return PAGE_SIZES.get(getattr(self, "thumb_size", THUMB), PAGE)

    def on_size_drag(self, value):
        n = min(max(int(round(float(value))), 0), len(SIZES) - 1)
        self.size_label.config(text=f"{SIZES[n]}px")

    def on_size_release(self, event=None):
        n = min(max(int(round(float(self.size_scale.get()))), 0), len(SIZES) - 1)
        self.size_scale.set(n)  # snap the handle to the nearest step
        self.set_thumb_size(SIZES[n])

    def on_grid_wheel(self, event):
        if not str(event.widget).startswith(str(self.canvas)):  # only while over the thumbnail grid
            return
        n = -wheel_units(event)
        if self.wheel_acc * n < 0:
            self.wheel_acc = 0.0  # scrolling the other way: forget the leftover
        self.wheel_acc += n  # smooth trackpads send many small steps: add them up
        steps = int(self.wheel_acc)
        if steps:
            self.wheel_acc -= steps
            self.canvas.yview_scroll(steps, "units")

    def on_zoom_wheel(self, event):
        u = wheel_units(event)
        if u and str(event.widget).startswith(str(self.canvas)):
            self.step_size(1 if u > 0 else -1)

    def step_size(self, delta):
        n = min(max(SIZES.index(self.thumb_size) + delta, 0), len(SIZES) - 1)
        self.size_scale.set(n)
        self.set_thumb_size(SIZES[n])

    def set_thumb_size(self, size):
        if size == self.thumb_size:
            return
        first = self.page * self.page_size  # index of the first image on screen, to stay near it
        self.thumb_size = size
        self.db.execute("INSERT OR REPLACE INTO settings VALUES('thumb_size', ?)", (str(size),))
        self.db.commit()
        self.cache.clear()
        self.placeholder = None
        self.cols = max(1, self.canvas.winfo_width() // (size + 16))
        self.page = first // self.page_size
        self.refresh()  # a different number of images per page, so fetch the page again

    def start_thumbs(self):
        self.thumb_state["token"] += 1
        token = self.thumb_state["token"]
        todo = [(i, p) for i, p, _ in self.rows if p not in self.cache]
        self.thumb_left = {i for i, _ in todo}
        if not todo:
            return
        threading.Thread(target=thumb_worker, args=(todo, token, self.thumb_state, self.thumb_q, self.thumb_size),
                         daemon=True).start()
        self.root.after(30, lambda: self.poll_thumbs(token))

    def poll_thumbs(self, token):
        if token != self.thumb_state["token"]:
            return  # a newer page has been drawn
        got = 0
        try:
            while got < 12:  # a few at a time keeps the window responsive
                t, iid, path, img = self.thumb_q.get_nowait()
                if t != token:
                    continue
                self.thumb_left.discard(iid)
                w = self.widgets.get(iid)
                if w is None:
                    continue
                ph = to_photo(img)
                while len(self.cache) > 600:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[path] = ph
                w.config(image=ph)
                w.image = ph  # the label must keep its own reference
                got += 1
        except queue.Empty:
            pass
        if self.thumb_left:
            self.root.after(40, lambda: self.poll_thumbs(token))

    def render(self):
        for w in self.grid_frame.winfo_children():
            w.destroy()
        self.widgets = {}
        for n, (iid, path, fav) in enumerate(self.rows):
            ph = self.thumb_image(path)
            lbl = tk.Label(self.grid_frame, image=ph, bd=0, padx=3, pady=3, cursor="hand2")
            lbl.image = ph
            lbl.grid(row=n // self.cols, column=n % self.cols, padx=3, pady=3)
            lbl.bind("<Button-1>", lambda e, i=iid: self.on_click(e, i))
            lbl.bind("<Double-Button-1>", lambda e, i=iid: self.open_viewer(i))
            self.widgets[iid] = lbl
        self.recolor()
        self.canvas.yview_moveto(0)
        self.start_thumbs()

    def recolor(self):
        for iid, _, fav in self.rows:
            w = self.widgets.get(iid)
            if w is not None:
                w.config(bg=COL_SEL if iid in self.selected
                         else COL_FAV if fav else self.normal_bg)

    # ---------- sidebar ----------
    def refresh_sidebar(self):
        def count(sql):
            return self.db.execute(sql).fetchone()[0]
        items = [
            ("All images", ("all", None), count("SELECT COUNT(*) FROM images")),
            ("♥ Favourites", ("fav", None), count("SELECT COUNT(*) FROM images WHERE fav=1")),
            ("★ Rated 4+", ("rated", None), count("SELECT COUNT(*) FROM images WHERE rating>=4")),
            ("Untagged", ("untagged", None),
             count("SELECT COUNT(*) FROM images WHERE id NOT IN (SELECT image_id FROM tags)")),
        ]
        for aid, name, n in self.db.execute(
                "SELECT a.id, a.name, COUNT(ai.image_id) FROM albums a "
                "LEFT JOIN album_images ai ON ai.album_id=a.id GROUP BY a.id ORDER BY a.pos, a.name"):
            items.append((f"▣ {name}", ("album", aid), n))
        for sid, name, spec in self.db.execute(
                "SELECT id, name, spec FROM smart ORDER BY pos, name").fetchall():
            try:
                w, p = where_sql(json.loads(spec))
                n = self.db.execute("SELECT COUNT(*) FROM images" + w, p).fetchone()[0]
            except Exception:
                n = 0
            items.append((f"◆ {name}", ("smart", sid), n))
        for tag, n in self.db.execute("SELECT tag, COUNT(*) FROM tags GROUP BY tag ORDER BY tag"):
            items.append((f"# {tag}", ("tag", tag), n))
        self.side_items = items
        self.side_list.delete(0, "end")
        active = getattr(self, "active_smart", None)
        chosen = chosen_smart = None
        for n, (label, key, cnt) in enumerate(items):
            self.side_list.insert("end", f"{label}  ({cnt})")
            if key == self.side_filter:
                chosen = n
            if active is not None and key == ("smart", active):
                chosen_smart = n
        if chosen_smart is not None:
            chosen = chosen_smart
        if chosen is None:
            self.side_filter, chosen = ("all", None), 0
        self.side_list.selection_set(chosen)

    def on_side_select(self, event=None):
        sel = self.side_list.curselection()
        if sel:
            key = self.side_items[sel[0]][1]
            if key[0] == "smart":
                self.apply_smart(key[1])
            else:
                self.side_filter = key
                self.reset_page()

    # ---------- selection ----------
    def on_click(self, event, iid):
        self.canvas.focus_set()  # so the keyboard shortcuts act on the grid
        ids = [r[0] for r in self.rows]
        shift, ctrl = event.state & 0x1, event.state & 0x4 or (IS_MAC and event.state & 0x8)  # Cmd on a Mac
        if shift and self.anchor in ids:
            a, b = sorted((ids.index(self.anchor), ids.index(iid)))
            self.selected = set(ids[a:b + 1])
        elif ctrl:
            self.selected ^= {iid}
            self.anchor = iid
        else:
            self.selected = {iid}
            self.anchor = iid
        if iid in self.selected:
            self.primary = iid
        else:
            self.primary = next(iter(self.selected), None)
        self.update_selection()

    def select_page(self):
        self.selected = {r[0] for r in self.rows}
        self.primary = self.rows[0][0] if self.rows else None
        self.update_selection()

    def clear_selection(self):
        self.selected, self.primary = set(), None
        self.update_selection()

    def update_selection(self):
        self.recolor()
        n = len(self.selected)
        self.sel_label.config(text=f"{n} selected" if n else "")
        self.show_detail(self.primary)

    def set_prompt(self, text):
        self.prompt.config(state="normal")
        self.prompt.delete("1.0", "end")
        self.prompt.insert("1.0", text)
        self.prompt.config(state="disabled")

    def show_detail(self, iid):
        if iid is None:
            self.sel_path = None
            self.preview.config(image="", text="Select an image")
            self.info.config(text="")
            self.tags_var.set("")
            self.fav_var.set(False)
            self.rating_var.set("0")
            self.set_prompt("")
            return
        path, taken, kind, prompt, fav, rating = self.db.execute(
            "SELECT path, taken, kind, prompt, fav, rating FROM images WHERE id=?",
            (iid,)).fetchone()
        self.sel_path = path
        try:
            img = Image.open(path).convert("RGB")
            img.thumbnail((290, 260))
            self._preview_img = to_photo(img)
            self.preview.config(image=self._preview_img, text="")
        except Exception:
            self.preview.config(image="", text="(file missing)")
        extra = f"\n{len(self.selected)} images selected" if len(self.selected) > 1 else ""
        names = [r[0] for r in self.db.execute(
            "SELECT a.name FROM albums a JOIN album_images ai ON ai.album_id=a.id "
            "WHERE ai.image_id=? ORDER BY a.pos, a.name", (iid,))]
        if names:
            extra = f"\nAlbums: {', '.join(names)}" + extra
        self.info.config(text=f"{Path(path).name}\n{kind} · {taken[:10]}\n{path}{extra}")
        tags = [r[0] for r in self.db.execute(
            "SELECT tag FROM tags WHERE image_id=? ORDER BY tag", (iid,))]
        self.tags_var.set(", ".join(tags))
        self.fav_var.set(bool(fav))
        self.rating_var.set(str(rating or 0))
        self.set_prompt(prompt or "")

    # ---------- tags, favourites, ratings ----------
    def parse_tags(self):
        return {t.strip().lower() for t in self.tags_var.get().split(",") if t.strip()}

    def save_tags(self):
        """Replace the tags of the main (last clicked) image."""
        if self.primary is None:
            return
        self.db.execute("DELETE FROM tags WHERE image_id=?", (self.primary,))
        self.db.executemany("INSERT OR IGNORE INTO tags VALUES(?,?)",
                            [(self.primary, t) for t in self.parse_tags()])
        self.db.commit()
        self.status.config(text="Tags saved")
        self.after_tag_change()

    def add_tags_selected(self):
        tags = self.parse_tags()
        if not self.selected or not tags:
            return
        self.bulk_point(f"Add tags to {len(self.selected)} images")
        self.db.executemany("INSERT OR IGNORE INTO tags VALUES(?,?)",
                            [(i, t) for i in self.selected for t in tags])
        self.db.commit()
        self.status.config(text=f"Added to {len(self.selected)} images")
        self.after_tag_change()

    def remove_tags_selected(self):
        tags = self.parse_tags()
        if not self.selected or not tags:
            return
        self.bulk_point(f"Remove tags from {len(self.selected)} images")
        self.db.executemany("DELETE FROM tags WHERE image_id=? AND tag=?",
                            [(i, t) for i in self.selected for t in tags])
        self.db.commit()
        self.status.config(text=f"Removed from {len(self.selected)} images")
        self.after_tag_change()

    def after_tag_change(self):
        if self.side_filter[0] in ("tag", "untagged") or self.search_var.get().strip():
            self.refresh()
        else:
            self.refresh_sidebar()
            self.show_detail(self.primary)

    def apply_fav(self):
        if not self.selected:
            return
        self.bulk_point(f"Change favourite on {len(self.selected)} images")
        v = int(self.fav_var.get())
        ids = list(self.selected)
        self.db.execute(f"UPDATE images SET fav=? WHERE id IN ({','.join('?' * len(ids))})",
                        [v] + ids)
        self.db.commit()
        self.rows = [(i, p, v if i in self.selected else f) for i, p, f in self.rows]
        self.recolor()
        if self.side_filter[0] == "fav":
            self.refresh()
        else:
            self.refresh_sidebar()

    def apply_rating(self):
        if not self.selected:
            return
        self.bulk_point(f"Change rating on {len(self.selected)} images")
        ids = list(self.selected)
        self.db.execute(f"UPDATE images SET rating=? WHERE id IN ({','.join('?' * len(ids))})",
                        [int(self.rating_var.get())] + ids)
        self.db.commit()
        if self.side_filter[0] == "rated":
            self.refresh()
        else:
            self.refresh_sidebar()

    def open_file(self):
        if self.sel_path and os.path.exists(self.sel_path):
            open_path(self.sel_path)

    def show_in_folder(self):
        if self.sel_path and os.path.exists(self.sel_path):
            reveal_path(self.sel_path)

    # ---------- indexing (background) ----------
    def backup_library(self):
        """Keep library.db.bak as the last known-good copy, taken at launch."""
        try:
            ok = self.db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        except sqlite3.DatabaseError:
            ok = False
        if ok:
            try:
                shutil.copy2(DB_PATH, DB_PATH.with_name(DB_PATH.name + ".bak"))
            except OSError:
                pass
        else:
            messagebox.showwarning(
                "Library problem",
                "library.db looks damaged. Close the app and restore library.db.bak "
                "(rename it to library.db) to go back to the last good copy.")

    def add_folder(self):
        folder = filedialog.askdirectory(title="Choose a folder of images to add")
        if folder:
            self.start_index([folder])

    def start_index(self, sources, silent=False):
        """Import folders and/or image files in the background (silent = no progress bar)."""
        if self.index_job:
            if not silent:
                messagebox.showinfo("Add images", "An import is already running. "
                                    "Wait for it to finish or press Cancel.")
            return
        q, cancel = queue.Queue(), threading.Event()
        self.index_job = (q, cancel, silent)
        if not silent:
            self.prog_bar.config(value=0, maximum=1)
            self.prog_label.config(text="Scanning…")
            self.prog.pack(side="right")
        self.index_thread = threading.Thread(
            target=index_worker, args=(list(sources), str(DB_PATH), q, cancel, 5 if silent else 0),
            daemon=True)
        self.index_thread.start()
        self.root.after(100, self.poll_index)

    def cancel_index(self):
        if self.index_job:
            self.index_job[1].set()
            self.prog_label.config(text="Cancelling…")

    def poll_index(self):
        if not self.index_job:
            return
        q, _, silent = self.index_job
        finished, added = False, 0
        try:
            while True:
                msg = q.get_nowait()
                if msg[0] == "total" and not silent:
                    self.prog_bar.config(maximum=max(1, msg[1]))
                    self.prog_label.config(text=f"Found {msg[1]} images")
                elif msg[0] == "progress" and not silent:
                    self.prog_bar.config(value=msg[1])
                    self.prog_label.config(text=f"{msg[1]} checked, {msg[2]} new")
                elif msg[0] == "done":
                    _, added, skipped, failed, cancelled = msg
                    if silent:
                        if added:
                            self.status.config(text=f"Watch: {added} new image(s) added")
                    else:
                        text = f"Added {added} new, {skipped} already in library"
                        if failed:
                            text += f", {failed} failed"
                        self.status.config(text=text + (" (cancelled)" if cancelled else ""))
                    finished = True
                elif msg[0] == "error":
                    if silent:
                        self.status.config(text="Watch check failed")
                    else:
                        messagebox.showerror("Indexing failed", msg[1])
                    finished = True
        except queue.Empty:
            pass
        if not finished:
            self.root.after(150, self.poll_index)
            return
        self.index_job = None
        self.prog.pack_forget()
        if not silent:
            self.reset_page()
        elif added:
            if self.page == 0 and not self.selected:
                self.refresh()  # nothing to lose, so show the new images straight away
            else:
                self.refresh_sidebar()

    # ---------- smart albums: saved searches that stay up to date ----------
    def spec_is_default(self, spec):
        f = spec.get("filters") or {}
        return (list(spec.get("side") or ["all", None]) == ["all", None] and not spec.get("search")
                and spec.get("kind", "all") == "all"
                and all(f.get(k, d) == d for k, d in self.FILTER_DEFAULTS.items()))

    def describe_spec(self, spec):
        parts = []
        mode, val = (list(spec.get("side") or ["all", None]) + [None, None])[:2]
        names = {"fav": "Favourites", "rated": "Rated 4+", "untagged": "Untagged"}
        if mode in names:
            parts.append(names[mode])
        elif mode == "tag":
            parts.append(f"tag '{val}'")
        elif mode == "album":
            row = self.db.execute("SELECT name FROM albums WHERE id=?", (val,)).fetchone()
            parts.append(f"album '{row[0] if row else '(deleted)'}'")
        if spec.get("search"):
            parts.append(f"search '{spec['search']}'")
        if spec.get("kind", "all") != "all":
            parts.append(f"type {spec['kind']}")
        f = spec.get("filters") or {}
        if f.get("orient", "Any") != "Any":
            parts.append(f["orient"].lower())
        for key, text in (("minw", "width ≥ {} px"), ("minh", "height ≥ {} px"),
                          ("minmb", "size ≥ {} MB"), ("maxmb", "size ≤ {} MB"),
                          ("dfrom", "taken from {}"), ("dto", "taken to {}")):
            if str(f.get(key, "")).strip():
                parts.append(text.format(str(f[key]).strip()))
        if f.get("fmt", "Any") != "Any":
            parts.append(f"format {f['fmt']}")
        return " · ".join(parts) or "everything"

    def apply_spec(self, spec):
        self.side_filter = tuple((list(spec.get("side") or ["all", None]) + [None, None])[:2])
        self.search_var.set(spec.get("search", ""))
        self.kind_var.set(spec.get("kind", "all"))
        f = spec.get("filters") or {}
        for k, d in self.FILTER_DEFAULTS.items():
            self.fvars[k].set(f.get(k, d))
        if spec.get("sort") in SORTS:
            self.sort_var.set(spec["sort"])
        n = self.active_filters()
        self.filter_btn.config(text=f"Filters ({n}) ▾" if n else "Filters ▾")
        if n and not self.filters_open:
            self.toggle_filters()  # show the filters this view uses

    def save_smart(self):
        spec = self.current_spec()
        if self.spec_is_default(spec):
            messagebox.showinfo("Smart album", "The current view shows everything. Search, filter or "
                                "pick a view in the sidebar first, then save it.")
            return
        name = simpledialog.askstring(
            "Save as smart album",
            f"Saves this view and keeps it up to date as images change:\n{self.describe_spec(spec)}\n\nName:",
            parent=self.root)
        if not name or not name.strip():
            return
        try:
            pos = self.db.execute("SELECT COALESCE(MAX(pos), 0) + 1 FROM smart").fetchone()[0]
            cur = self.db.execute("INSERT INTO smart(name, pos, spec) VALUES(?,?,?)",
                                  (name.strip(), pos, json.dumps(spec)))
            self.db.commit()
        except sqlite3.IntegrityError:
            messagebox.showinfo("Smart album", f"A smart album called '{name.strip()}' already exists.")
            return
        self.active_smart = cur.lastrowid
        self.status.config(text=f"Saved smart album '{name.strip()}'")
        self.refresh_sidebar()

    def apply_smart(self, sid):
        row = self.db.execute("SELECT spec FROM smart WHERE id=?", (sid,)).fetchone()
        if not row:
            return
        self.apply_spec(json.loads(row[0]))
        self.reset_page()
        self.active_smart = sid
        self.refresh_sidebar()

    def describe_smart(self, sid):
        name, spec = self.db.execute("SELECT name, spec FROM smart WHERE id=?", (sid,)).fetchone()
        messagebox.showinfo(name, f"Matches: {self.describe_spec(json.loads(spec))}\n\n"
                            "It updates itself as images are added, tagged or changed.")

    def replace_smart(self, sid):
        spec = self.current_spec()
        if self.spec_is_default(spec):
            messagebox.showinfo("Smart album", "The current view shows everything, so there is nothing to save.")
            return
        self.db.execute("UPDATE smart SET spec=? WHERE id=?", (json.dumps(spec), sid))
        self.db.commit()
        self.active_smart = sid
        self.status.config(text="Smart album updated to the current view")
        self.refresh_sidebar()

    def rename_smart(self, sid):
        old = self.db.execute("SELECT name FROM smart WHERE id=?", (sid,)).fetchone()[0]
        name = simpledialog.askstring("Rename smart album", "New name:", initialvalue=old, parent=self.root)
        if not name or not name.strip() or name.strip() == old:
            return
        try:
            self.db.execute("UPDATE smart SET name=? WHERE id=?", (name.strip(), sid))
            self.db.commit()
        except sqlite3.IntegrityError:
            messagebox.showinfo("Rename", f"A smart album called '{name.strip()}' already exists.")
            return
        self.refresh_sidebar()

    def move_smart(self, sid, delta):
        ids = [r[0] for r in self.db.execute("SELECT id FROM smart ORDER BY pos, name")]
        i = ids.index(sid)
        j = i + delta
        if not 0 <= j < len(ids):
            return
        ids[i], ids[j] = ids[j], ids[i]
        self.db.executemany("UPDATE smart SET pos=? WHERE id=?", [(n, a) for n, a in enumerate(ids, 1)])
        self.db.commit()
        self.refresh_sidebar()

    def delete_smart(self, sid):
        name = self.db.execute("SELECT name FROM smart WHERE id=?", (sid,)).fetchone()[0]
        if not messagebox.askyesno("Delete smart album",
                                   f"Delete the smart album '{name}'?\n\nNo images are affected."):
            return
        self.db.execute("DELETE FROM smart WHERE id=?", (sid,))
        self.db.commit()
        if getattr(self, "active_smart", None) == sid:
            self.active_smart = None
        self.refresh_sidebar()

    # ---------- tag manager ----------
    def tag_counts(self):
        return self.db.execute("SELECT tag, COUNT(*) FROM tags GROUP BY tag ORDER BY tag").fetchall()

    def retarget_smart(self, old_tags, new_tag):
        """Smart albums and the current view that point at a renamed or merged tag follow it. When a tag is
        deleted the current view resets, but a smart album keeps its tag and simply matches nothing."""
        for sid, spec in self.db.execute("SELECT id, spec FROM smart").fetchall():
            d = json.loads(spec)
            side = d.get("side") or ["all", None]
            if new_tag and side[0] == "tag" and side[1] in old_tags:  # a deleted tag leaves it matching nothing
                d["side"] = ["tag", new_tag]
                self.db.execute("UPDATE smart SET spec=? WHERE id=?", (json.dumps(d), sid))
        if self.side_filter[0] == "tag" and self.side_filter[1] in old_tags:
            self.side_filter = ("tag", new_tag) if new_tag else ("all", None)

    def merge_tags(self, sources, target):
        """Move every image from the source tags onto the target tag (a plain rename when the
        target is new). Returns the number of images affected."""
        target = (target or "").strip().lower()
        sources = [t for t in dict.fromkeys(sources) if t != target]
        if not target or not sources:
            return 0
        marks = ",".join("?" * len(sources))
        n = self.db.execute(f"SELECT COUNT(DISTINCT image_id) FROM tags WHERE tag IN ({marks})",
                            sources).fetchone()[0]
        if n >= BULK_MIN:
            self.end_point(self.begin_point(f"Merge {len(sources)} tag(s) into '{target}'"), True)
        for t in sources:
            self.db.execute("INSERT OR IGNORE INTO tags SELECT image_id, ? FROM tags WHERE tag=?", (target, t))
            self.db.execute("DELETE FROM tags WHERE tag=?", (t,))
        self.retarget_smart(sources, target)
        self.db.commit()
        return n

    def delete_tags(self, tags):
        tags = list(dict.fromkeys(tags))
        if not tags:
            return 0
        marks = ",".join("?" * len(tags))
        n = self.db.execute(f"SELECT COUNT(DISTINCT image_id) FROM tags WHERE tag IN ({marks})",
                            tags).fetchone()[0]
        if n >= BULK_MIN:
            self.end_point(self.begin_point(f"Delete {len(tags)} tag(s)"), True)
        self.db.execute(f"DELETE FROM tags WHERE tag IN ({marks})", tags)
        self.retarget_smart(tags, None)
        self.db.commit()
        return n

    def quick_rename_tag(self, tag):
        new = simpledialog.askstring(
            "Rename tag", f"New name for '{tag}'\n(use another tag's name to merge them):",
            initialvalue=tag, parent=self.root)
        if new and new.strip() and new.strip().lower() != tag:
            self.merge_tags([tag], new)
            self.refresh()

    def quick_delete_tag(self, tag):
        n = self.db.execute("SELECT COUNT(*) FROM tags WHERE tag=?", (tag,)).fetchone()[0]
        if messagebox.askyesno("Delete tag", f"Remove the tag '{tag}' from {n} image(s)?\n\n"
                               "The images themselves are not touched."):
            self.delete_tags([tag])
            self.refresh()

    def tag_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("Tag manager")
        win.geometry("560x580")
        win.transient(self.root)
        self.make_modal(win)
        top = ttk.Frame(win)
        top.pack(fill="x", padx=12, pady=10)
        ttk.Label(top, text="Filter:").pack(side="left")
        fvar = tk.StringVar()
        fe = ttk.Entry(top, textvariable=fvar)
        fe.pack(side="left", fill="x", expand=True, padx=6)
        body = ttk.Frame(win)
        body.pack(fill="both", expand=True, padx=12)
        tree = ttk.Treeview(body, columns=("tag", "n"), show="headings", selectmode="extended")
        sb = ttk.Scrollbar(body, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.column("tag", width=360)
        tree.column("n", width=90, anchor="e")
        sb.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        status = ttk.Label(win, text="")
        status.pack(anchor="w", padx=12, pady=4)
        st = {"sort": ("tag", False), "rows": []}

        def reload(event=None):
            needle = fvar.get().strip().lower()
            rows = [r for r in self.tag_counts() if needle in r[0]]
            key, desc = st["sort"]
            rows.sort(key=(lambda r: r[0]) if key == "tag" else (lambda r: (r[1], r[0])), reverse=desc)
            st["rows"] = rows
            tree.delete(*tree.get_children())
            for i, (tag, n) in enumerate(rows):
                tree.insert("", "end", iid=str(i), values=(tag, n))
            total = sum(n for _, n in self.tag_counts())
            status.config(text=f"{len(rows)} tags shown · {total} tag assignments in the library")

        def sort_by(key):
            st["sort"] = (key, not st["sort"][1] if st["sort"][0] == key else (key == "n"))
            reload()

        tree.heading("tag", text="Tag", command=lambda: sort_by("tag"))
        tree.heading("n", text="Images", command=lambda: sort_by("n"))

        def chosen():
            return [st["rows"][int(i)][0] for i in tree.selection()]

        def changed(message):
            self.refresh()
            reload()
            status.config(text=message)

        def rename():
            sel = chosen()
            if len(sel) != 1:
                messagebox.showinfo("Rename", "Select exactly one tag to rename.", parent=win)
                return
            new = simpledialog.askstring("Rename tag", f"New name for '{sel[0]}'\n(use another tag's "
                                         "name to merge them):", initialvalue=sel[0], parent=win)
            if new and new.strip() and new.strip().lower() != sel[0]:
                n = self.merge_tags(sel, new)
                changed(f"Renamed '{sel[0]}' to '{new.strip().lower()}' on {n} image(s)")

        def merge():
            sel = chosen()
            if len(sel) < 2:
                messagebox.showinfo("Merge", "Select two or more tags to merge (Ctrl or Shift + click).",
                                    parent=win)
                return
            counts = dict(self.tag_counts())
            default = max(sel, key=lambda t: counts.get(t, 0))
            target = simpledialog.askstring(
                "Merge tags", f"Merge {len(sel)} tags into one tag. Name of the result:\n"
                f"({', '.join(sel[:6])}{'…' if len(sel) > 6 else ''})", initialvalue=default, parent=win)
            if target and target.strip():
                n = self.merge_tags(sel, target)
                changed(f"Merged {len(sel)} tags into '{target.strip().lower()}' ({n} image(s))")

        def delete():
            sel = chosen()
            if not sel:
                messagebox.showinfo("Delete", "Select one or more tags first.", parent=win)
                return
            if not messagebox.askyesno("Delete tags", f"Remove {len(sel)} tag(s) from every image?\n\n"
                                       "The images themselves are not touched. Large changes get a "
                                       "restore point.", parent=win):
                return
            n = self.delete_tags(sel)
            changed(f"Deleted {len(sel)} tag(s) from {n} image(s)")

        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=12, pady=10)
        ttk.Button(btns, text="Rename…", command=rename).pack(side="left")
        ttk.Button(btns, text="Merge selected…", command=merge).pack(side="left", padx=6)
        ttk.Button(btns, text="Delete selected…", command=delete).pack(side="left")
        ttk.Button(btns, text="Close", command=win.destroy).pack(side="right")
        fe.bind("<KeyRelease>", reload)
        reload()
        fe.focus_set()

    # ---------- albums (virtual: nothing is moved or copied unless you export) ----------
    def albums(self):
        return self.db.execute("SELECT id, name FROM albums ORDER BY pos, name").fetchall()

    def fill_album_menu(self):
        m = self.album_menu
        m.delete(0, "end")
        albums = self.albums()
        for aid, name in albums:
            m.add_command(label=name, command=lambda a=aid: self.add_to_album(a))
        if albums:
            m.add_separator()
        m.add_command(label="New album…", command=self.new_album)

    def new_album(self):
        name = simpledialog.askstring("New album", "Album name:", parent=self.root)
        if not name or not name.strip():
            return
        name = name.strip()
        try:
            pos = self.db.execute("SELECT COALESCE(MAX(pos), 0) + 1 FROM albums").fetchone()[0]
            cur = self.db.execute("INSERT INTO albums(name, pos) VALUES(?, ?)", (name, pos))
            self.db.commit()
        except sqlite3.IntegrityError:
            messagebox.showinfo("New album", f"An album called '{name}' already exists.")
            return
        if self.selected:
            self.add_to_album(cur.lastrowid)  # a new album made with images selected starts with them
        else:
            self.refresh_sidebar()

    def add_to_album(self, aid):
        if not self.selected:
            messagebox.showinfo("Albums", "Select one or more images first.")
            return
        name = self.db.execute("SELECT name FROM albums WHERE id=?", (aid,)).fetchone()[0]
        self.bulk_point(f"Add {len(self.selected)} images to album {name}")
        self.db.executemany("INSERT OR IGNORE INTO album_images VALUES(?,?)",
                            [(aid, i) for i in self.selected])
        self.db.commit()
        self.status.config(text=f"Added {len(self.selected)} image(s) to '{name}'")
        self.refresh_sidebar()
        self.show_detail(self.primary)

    def remove_from_album(self):
        mode, aid = self.side_filter
        if mode != "album":
            self.status.config(text="Open an album in the sidebar first, then select its images")
            return
        if not self.selected:
            self.status.config(text="Select the images to remove from this album")
            return
        self.bulk_point(f"Remove {len(self.selected)} images from an album")
        self.db.executemany("DELETE FROM album_images WHERE album_id=? AND image_id=?",
                            [(aid, i) for i in self.selected])
        self.db.commit()
        self.status.config(text=f"Removed {len(self.selected)} image(s) from the album (files untouched)")
        self.refresh()

    def show_album(self, aid):
        self.side_filter = ("album", aid)
        self.reset_page()

    def on_side_menu(self, event):
        i = self.side_list.nearest(event.y)
        if i < 0 or i >= len(self.side_items):
            return
        kind, ident = self.side_items[i][1]
        m = tk.Menu(self.root, tearoff=0)
        if kind == "album":
            m.add_command(label="Rename…", command=lambda: self.rename_album(ident))
            m.add_command(label="Move up", command=lambda: self.move_album(ident, -1))
            m.add_command(label="Move down", command=lambda: self.move_album(ident, 1))
            m.add_separator()
            m.add_command(label="Copy or move to a real folder…", command=lambda: self.export_album(ident))
            m.add_command(label="Export resized or converted copies…", command=lambda: self.export_album_copies(ident))
            m.add_separator()
            m.add_command(label="Delete album…", command=lambda: self.delete_album(ident))
        elif kind == "smart":
            m.add_command(label="What does this match?", command=lambda: self.describe_smart(ident))
            m.add_command(label="Replace with the current view", command=lambda: self.replace_smart(ident))
            m.add_command(label="Rename…", command=lambda: self.rename_smart(ident))
            m.add_command(label="Move up", command=lambda: self.move_smart(ident, -1))
            m.add_command(label="Move down", command=lambda: self.move_smart(ident, 1))
            m.add_separator()
            m.add_command(label="Delete smart album…", command=lambda: self.delete_smart(ident))
        elif kind == "tag":
            m.add_command(label="Rename tag…", command=lambda: self.quick_rename_tag(ident))
            m.add_command(label="Delete tag…", command=lambda: self.quick_delete_tag(ident))
        if m.index("end") is not None:
            m.add_separator()
        m.add_command(label="Save current view as smart album…", command=self.save_smart)
        m.add_command(label="Manage tags…", command=self.tag_dialog)
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    def rename_album(self, aid):
        old = self.db.execute("SELECT name FROM albums WHERE id=?", (aid,)).fetchone()[0]
        name = simpledialog.askstring("Rename album", "New name:", initialvalue=old, parent=self.root)
        if not name or not name.strip() or name.strip() == old:
            return
        try:
            self.db.execute("UPDATE albums SET name=? WHERE id=?", (name.strip(), aid))
            self.db.commit()
        except sqlite3.IntegrityError:
            messagebox.showinfo("Rename album", f"An album called '{name.strip()}' already exists.")
            return
        self.refresh_sidebar()

    def move_album(self, aid, delta):
        ids = [r[0] for r in self.db.execute("SELECT id FROM albums ORDER BY pos, name")]
        i = ids.index(aid)
        j = i + delta
        if not 0 <= j < len(ids):
            return
        ids[i], ids[j] = ids[j], ids[i]
        self.db.executemany("UPDATE albums SET pos=? WHERE id=?", [(n, a) for n, a in enumerate(ids, 1)])
        self.db.commit()
        self.refresh_sidebar()

    def delete_album(self, aid):
        name = self.db.execute("SELECT name FROM albums WHERE id=?", (aid,)).fetchone()[0]
        n = self.db.execute("SELECT COUNT(*) FROM album_images WHERE album_id=?", (aid,)).fetchone()[0]
        if not messagebox.askyesno(
                "Delete album",
                f"Delete the album '{name}'?\n\nThe {n} images in it are not deleted or moved, only the "
                "album is removed. You can undo this from Restore points."):
            return
        self.end_point(self.begin_point(f"Delete album {name}"), True)
        self.db.execute("DELETE FROM album_images WHERE album_id=?", (aid,))
        self.db.execute("DELETE FROM albums WHERE id=?", (aid,))
        self.db.commit()
        if self.side_filter == ("album", aid):
            self.side_filter = ("all", None)
            self.reset_page()
        else:
            self.refresh_sidebar()

    def export_album(self, aid):
        """Albums are virtual. This puts a real copy (or move) of the album's images in a folder."""
        self.show_album(aid)
        self.sort_dialog(scope="current", mode="album")

    # ---------- detail filters ----------
    FILTER_DEFAULTS = dict(orient="Any", minw="", minh="", minmb="", maxmb="", dfrom="", dto="", fmt="Any")

    def build_filter_bar(self):
        fb = ttk.Frame(self.root)
        self.filter_bar, self.filters_open = fb, False
        self.fvars = {k: tk.StringVar(value=v) for k, v in self.FILTER_DEFAULTS.items()}

        def combo(label, key, values, width):
            ttk.Label(fb, text=label).pack(side="left", padx=(8, 2))
            c = ttk.Combobox(fb, textvariable=self.fvars[key], width=width, state="readonly", values=values)
            c.pack(side="left")
            c.bind("<<ComboboxSelected>>", lambda e: self.filters_changed())

        def entry(label, key, width):
            ttk.Label(fb, text=label).pack(side="left", padx=(8, 2))
            e = ttk.Entry(fb, textvariable=self.fvars[key], width=width)
            e.pack(side="left")
            e.bind("<KeyRelease>", self.on_filter_key)

        combo("Shape:", "orient", ["Any", "Landscape", "Portrait", "Square"], 10)
        entry("Width ≥", "minw", 6)
        entry("Height ≥", "minh", 6)
        entry("Size MB ≥", "minmb", 5)
        entry("≤", "maxmb", 5)
        entry("Taken from", "dfrom", 10)
        entry("to", "dto", 10)
        combo("Format:", "fmt", ["Any", "PNG", "JPG", "WEBP", "GIF"], 6)
        ttk.Button(fb, text="Clear filters", command=self.clear_filters).pack(side="left", padx=8)
        ttk.Label(fb, text="dates: 2026, 2026-11 or 2026-11-25").pack(side="left")

    def toggle_filters(self):
        if self.filters_open:
            self.filter_bar.pack_forget()
        else:
            self.filter_bar.pack(fill="x", padx=8, pady=(4, 0), after=self.top2)
        self.filters_open = not self.filters_open

    def active_filters(self):
        return sum(1 for v in self.fvars.values() if v.get().strip() not in ("", "Any"))

    def filters_changed(self):
        n = self.active_filters()
        self.filter_btn.config(text=f"Filters ({n}) ▾" if n else "Filters ▾")
        self.reset_page()

    def on_filter_key(self, _=None):
        if self.debounce:
            self.root.after_cancel(self.debounce)
        self.debounce = self.root.after(400, self.filters_changed)

    def clear_filters(self):
        for k, v in self.FILTER_DEFAULTS.items():
            self.fvars[k].set(v)
        self.filters_changed()

    # ---------- reading image sizes in the background (for images added before v1.14) ----------
    def start_details(self):
        if self.detail_job:
            return
        n = self.db.execute("SELECT COUNT(*) FROM images WHERE width IS NULL").fetchone()[0]
        if not n:
            return
        q, cancel = queue.Queue(), threading.Event()
        self.detail_job = (q, cancel)
        threading.Thread(target=details_worker, args=(str(DB_PATH), q, cancel), daemon=True).start()
        self.root.after(300, self.poll_details)

    def poll_details(self):
        if not self.detail_job:
            return
        q, total, finished = self.detail_job[0], 0, False
        try:
            while True:
                msg = q.get_nowait()
                if msg[0] == "total":
                    self.detail_total = msg[1]
                    self.status.config(text=f"Reading sizes of {msg[1]} images for the filters…")
                elif msg[0] == "progress":
                    self.status.config(text=f"Reading image sizes… {msg[1]} of {getattr(self, 'detail_total', '?')}")
                elif msg[0] in ("done", "error"):
                    finished = True
        except queue.Empty:
            pass
        if not finished:
            self.root.after(300, self.poll_details)
            return
        self.detail_job = None
        self.status.config(text="Image sizes ready for the filters")
        if self.fvars and self.active_filters():
            self.refresh()

    # ---------- keyboard shortcuts ----------
    def make_modal(self, win):
        """Make a dialog modal. Linux (X11) refuses to grab a window that is not on screen yet, so wait."""
        try:
            win.wait_visibility()
            win.grab_set()
        except tk.TclError:
            pass  # a dialog that is not modal still works
    def typing(self):
        """True while a text box, dropdown or list has the keyboard, so letters and arrows stay theirs."""
        w = self.root.focus_get()
        return w is not None and w.winfo_class() in ("Entry", "TEntry", "Text", "TCombobox", "Spinbox",
                                                     "TSpinbox", "Listbox", "Scale", "TScale")

    def setup_keys(self):
        def on(seq, fn, typing_ok=False):
            def run(event):
                if not typing_ok and self.typing():
                    return None
                fn()
                return "break"
            self.root.bind(seq, run)
            if IS_MAC and "<Control-" in seq:
                self.root.bind(seq.replace("<Control-", "<Command-"), run)  # Cmd works as well as Ctrl

        on("<F1>", self.show_shortcuts, True)
        on("<F5>", self.refresh, True)
        on("<Control-f>", self.focus_search, True)
        on("<Control-Shift-F>", self.toggle_filters, True)
        on("<Control-o>", self.add_folder, True)
        on("<Control-s>", self.save_smart, True)
        on("<Control-t>", self.tag_dialog, True)
        on("<Control-a>", self.select_page)
        on("<Escape>", self.clear_selection)
        on("<Return>", lambda: self.open_viewer(self.primary))
        on("<Delete>", self.delete_selected)
        on("<Left>", lambda: self.move_selection(-1, 0))
        on("<Right>", lambda: self.move_selection(1, 0))
        on("<Up>", lambda: self.move_selection(0, -1))
        on("<Down>", lambda: self.move_selection(0, 1))
        on("<Home>", lambda: self.move_selection(-10 ** 6, 0))
        on("<End>", lambda: self.move_selection(10 ** 6, 0))
        on("<Prior>", lambda: self.change_page(-1))
        on("<Next>", lambda: self.change_page(1))
        for n in range(6):
            on(f"<Key-{n}>", lambda n=n: self.rate_selected(n))
        on("<Key-f>", self.toggle_fav)
        on("<Key-c>", self.compare_selected)
        on("<Control-e>", self.export_dialog, True)
        if IS_MAC:
            on("<BackSpace>", self.delete_selected)  # the Mac's delete key

    def focus_search(self):
        self.search_entry.focus_set()
        self.search_entry.select_range(0, "end")

    def rate_selected(self, n):
        if self.selected:
            self.rating_var.set(str(n))
            self.apply_rating()

    def toggle_fav(self):
        if self.selected:
            self.fav_var.set(not self.fav_var.get())
            self.apply_fav()

    def move_selection(self, dx, dy):
        ids = [r[0] for r in self.rows]
        if not ids:
            return
        cur = ids.index(self.primary) if self.primary in ids else None
        n = 0 if cur is None else cur + dx + dy * self.cols
        n = min(max(n, 0), len(ids) - 1)
        self.selected, self.primary, self.anchor = {ids[n]}, ids[n], ids[n]
        self.update_selection()
        self.ensure_visible(ids[n])

    def ensure_visible(self, iid):
        w = self.widgets.get(iid)
        if w is None:
            return
        self.canvas.update_idletasks()
        top, bottom = self.canvas.yview()
        total = max(1, self.grid_frame.winfo_height())
        y0, y1 = w.winfo_y() / total, (w.winfo_y() + w.winfo_height()) / total
        if y0 < top:
            self.canvas.yview_moveto(y0)
        elif y1 > bottom:
            self.canvas.yview_moveto(max(0.0, y1 - (bottom - top)))

    def delete_selected(self):
        """Delete key: move the selected images to the app trash (undoable from Restore points)."""
        self.trash_ids(list(self.selected))

    def trash_ids(self, ids):
        """Ask, then move these images to the app trash and drop them from the library. Returns how many."""
        if not ids:
            return 0
        rows = self.db.execute(
            f"SELECT id, path FROM images WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
        if not messagebox.askyesno(
                "Delete images",
                f"Move {len(rows)} image(s) to the app trash?\n\nThe files leave their folders and the "
                "library entries are removed. You can undo this from Restore points."):
            return 0
        rp = self.begin_point(f"Delete {len(rows)} images")
        done = failed = 0
        for iid, path in rows:
            try:
                if os.path.exists(path):
                    self.trash_file(rp, path)
            except OSError:
                failed += 1
                continue
            self.db.execute("DELETE FROM tags WHERE image_id=?", (iid,))
            self.db.execute("DELETE FROM album_images WHERE image_id=?", (iid,))
            self.db.execute("DELETE FROM images WHERE id=?", (iid,))
            done += 1
        self.db.commit()
        self.end_point(rp, done > 0)
        self.selected, self.primary = set(), None
        self.status.config(text=f"Moved {done} image(s) to the trash" + (f", {failed} failed" if failed else ""))
        self.cache.clear()
        self.refresh()
        return done

    def show_shortcuts(self):
        win = tk.Toplevel(self.root)
        win.title("Keyboard shortcuts")
        win.geometry("560x560")
        win.transient(self.root)
        text = tk.Text(win, wrap="word", padx=14, pady=10)
        text.pack(fill="both", expand=True)
        text.insert("1.0", (
            "Main window\n"
            "  F1                    this list\n"
            "  F5                    refresh\n"
            "  Ctrl+F                jump to search\n"
            "  Ctrl+Shift+F          show / hide the detail filters\n"
            "  Ctrl+O                add a folder\n"
            "  Ctrl+S                save the current view as a smart album\n"
            "  Ctrl+T                open the tag manager\n"
            "  Ctrl+A                select the whole page\n"
            "  Esc                   clear the selection\n"
            "  Arrow keys            move the selection (Home / End: first / last on the page)\n"
            "  Page Up / Page Down   previous / next page\n"
            "  Enter                 open the full-size viewer\n"
            "  Delete                move the selected images to the trash (undoable)\n"
            "  0 to 5                set the rating of the selected images\n"
            "  F                     toggle favourite on the selected images\n"
            "  C                     compare the two selected images side by side\n"
            "  Ctrl+E                export resized or converted copies\n"
            "  Ctrl + mouse wheel    thumbnail size\n"
            "  Ctrl / Shift + click  select several images\n\n"
            "Full-size viewer\n"
            "  Left / Right / Space  previous / next image (Backspace: previous)\n"
            "  Home / End            first / last image\n"
            "  Mouse wheel           zoom in and out around the pointer\n"
            "  Drag                  pan when zoomed in\n"
            "  Double-click, Z       toggle fit and 100%\n"
            "  + / -                 zoom in / out\n"
            "  S                     start / stop the slideshow ([ and ] change the delay)\n"
            "  F11                   full screen (Esc leaves it)\n"
            "  0 to 5, F             rate, favourite\n"
            "  Esc                   close\n\n"
            "Compare window\n"
            "  Mouse wheel / drag    zoom / pan (both images together while linked)\n"
            "  B                     switch between side by side and blink\n"
            "  Space                 flip between the two images in blink mode\n"
            "  A                     auto-blink on / off\n"
            "  S                     swap the two images\n"
            "  L                     link / unlink zoom and pan\n"
            "  Z, + / -              fit or 100%, zoom\n"
            "  0 to 5, F             rate / favourite the image under the pointer\n"
            "  Esc                   close\n\n"
            "Letters, digits and arrows are left alone while you are typing in a box or using a "
            "dropdown or list, so click a thumbnail first to use the shortcuts."))
        text.config(state="disabled")
        ttk.Button(win, text="Close", command=win.destroy).pack(pady=8)

    # ---------- restore points ----------
    def begin_point(self, label, kind="auto"):
        if not self.restore:
            return None
        try:
            return self.restore.begin(label, kind)
        except Exception:
            return None

    def end_point(self, rp, changed):
        if rp is not None and self.restore:
            try:
                self.restore.end(rp, changed)
            except Exception:
                pass

    def log_move(self, rp, op, old, new):
        if rp is not None and self.restore:
            self.restore.log_move(rp, op, old, new)

    def bulk_point(self, label):
        """Restore point for changes to many images at once (single-image tweaks don't need one)."""
        if len(self.selected) >= BULK_MIN:
            self.end_point(self.begin_point(label), True)

    def trash_file(self, rp, path):
        if rp is not None and self.restore:
            self.restore.trash_file(rp, path)
        else:
            to_recycle_bin(path)  # no restore point available: fall back to the Recycle Bin

    def do_restore(self, point_id, label):
        rp = self.begin_point(f"Before restoring to: {label}")  # so the restore can itself be undone
        done, problems = self.restore.revert(point_id, rp)
        self.restore.restore_library(point_id)
        self.end_point(rp, True)
        self.cache.clear()
        self.refresh()
        self.start_details()  # an older snapshot may lack the newer width / height / size columns
        return done, problems

    def restore_dialog(self):
        if not self.restore:
            messagebox.showinfo("Restore points", "Restore points are not available "
                                "(the restore folder next to the app could not be created).")
            return
        win = tk.Toplevel(self.root)
        win.title("Restore points")
        win.geometry("900x580")
        win.transient(self.root)
        self.make_modal(win)
        ttk.Label(win, wraplength=860, justify="left", text=(
            "A restore point is a snapshot of your library taken just before a risky change. "
            "Restoring returns the library, and every file the app renamed, moved or deleted, to how "
            "they were just before that change, and undoes all later changes too. "
            "Deleted files wait in the app trash until their restore point is pruned or deleted. "
            "Select several points with Ctrl or Shift to delete them by hand.")
        ).pack(anchor="w", padx=12, pady=10)
        body = ttk.Frame(win)
        body.pack(fill="both", expand=True, padx=12)
        lb = tk.Listbox(body, width=52, exportselection=False, activestyle="none", selectmode="extended")
        lb.pack(side="left", fill="y")
        box = tk.Text(body, wrap="word", state="disabled")
        box.pack(side="left", fill="both", expand=True, padx=(8, 0))
        status = ttk.Label(win, text="")
        status.pack(anchor="w", padx=12, pady=4)
        pts = []

        def show(text):
            box.config(state="normal")
            box.delete("1.0", "end")
            box.insert("1.0", text)
            box.config(state="disabled")

        def reload():
            pts[:] = self.restore.points()
            lb.delete(0, "end")
            for pid, created, label, kind in pts:
                stamp = datetime.fromisoformat(created).strftime("%d %b %Y %H:%M")
                lb.insert("end", f"{stamp} · {label}")
            status.config(text=f"{len(pts)} restore points (the newest {MAX_POINTS} are kept) · "
                               f"app trash holds {self.restore.trash_size() / 1048576:.1f} MB")
            show("Select a restore point to see what restoring to it would do." if pts else
                 "No restore points yet. One is made automatically before risky changes such as "
                 "renaming, moving or deleting files, and bulk edits.")

        def picked():
            sel = lb.curselection()
            return pts[sel[0]] if sel else None

        def preview(event=None):
            p = picked()
            if not p:
                return
            ids, steps, problems = self.restore.revert_plan(p[0])
            own = self.restore.summary(p[0])
            lines = [f"Restore to: {p[2]}", f"Taken: {p[1].replace('T', ' ')}", "",
                     f"Restoring undoes {len(ids)} operation(s), newest first.",
                     f"Files that will be moved back: {len(steps)}",
                     f"Files that cannot be put back: {len(problems)}"]
            if own:
                lines += ["", "This point itself recorded: " + ", ".join(f"{n} {op}" for op, n in own.items())]
            for path, why in problems[:40]:
                lines.append(f"  - {path}: {why}")
            if len(problems) > 40:
                lines.append(f"  ... and {len(problems) - 40} more")
            if problems:
                lines += ["", "Those files are skipped; their library entries come back but show as missing."]
            show("\n".join(lines))

        def restore_now():
            p = picked()
            if not p:
                return
            if len(lb.curselection()) != 1:
                messagebox.showinfo("Restore", "Select a single restore point to restore to.", parent=win)
                return
            if self.index_job or self.detail_job:
                messagebox.showinfo("Restore", "Wait for the running import to finish first.", parent=win)
                return
            ids, steps, problems = self.restore.revert_plan(p[0])
            msg = (f"Restore to \"{p[2]}\"?\n\nThis undoes {len(ids)} operation(s), moves {len(steps)} "
                   f"files back and puts the library back as it was.")
            if problems:
                msg += f"\n\n{len(problems)} files cannot be put back and will be skipped."
            msg += "\n\nA new restore point is made first, so you can undo the restore."
            if not messagebox.askyesno("Restore", msg, parent=win):
                return
            done, bad = self.do_restore(p[0], p[2])
            reload()
            show(f"Restored. {done} files moved back."
                 + ("".join(f"\n  - {path}: {why}" for path, why in bad[:40]) if bad else ""))

        def make_point():
            name = simpledialog.askstring("Restore point", "Name for this restore point:", parent=win)
            if name and name.strip():
                self.end_point(self.begin_point(f"Manual: {name.strip()}", "manual"), True)
                reload()

        def empty_trash():
            if not messagebox.askyesno(
                    "Empty app trash",
                    "Send everything in the app trash to the Windows Recycle Bin?\n"
                    "Those deletions can then no longer be undone from here.", parent=win):
                return
            n = self.restore.empty_trash()
            reload()
            show(f"Sent {n} files to the Windows Recycle Bin.")

        def open_trash():
            self.restore.trash.mkdir(parents=True, exist_ok=True)
            open_path(self.restore.trash)

        free_var = tk.BooleanVar(value=False)

        def delete_selected():
            sel = lb.curselection()
            if not sel:
                messagebox.showinfo("Delete", "Select one or more restore points first.", parent=win)
                return
            ids = [pts[i][0] for i in sel]
            msg = (f"Delete {len(ids)} restore point(s)?\n\nYou will no longer be able to restore to "
                   "exactly those moments. Your other restore points keep working, and files these "
                   "points moved can still be put back by restoring to an older point.")
            if free_var.get():
                msg += ("\n\nFiles these points deleted will be sent to the Windows Recycle Bin to free "
                        "space. Older restore points will no longer be able to bring those files back.")
            if not messagebox.askyesno("Delete restore points", msg, parent=win):
                return
            n, freed = self.restore.delete_points(ids, free_var.get())
            reload()
            show(f"Deleted {n} restore point(s)."
                 + (f" Sent {freed} files to the Windows Recycle Bin." if freed else ""))

        ttk.Checkbutton(win, variable=free_var,
                        text="When deleting, also free the trash space those points use "
                             "(sends their deleted files to the Windows Recycle Bin)"
                        ).pack(anchor="w", padx=12)
        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=12, pady=10)
        ttk.Button(btns, text="Restore to this point…", command=restore_now).pack(side="left")
        ttk.Button(btns, text="Create restore point…", command=make_point).pack(side="left", padx=6)
        ttk.Button(btns, text="Delete selected…", command=delete_selected).pack(side="left")
        ttk.Button(btns, text="Open trash folder", command=open_trash).pack(side="left", padx=6)
        ttk.Button(btns, text="Empty trash…", command=empty_trash).pack(side="left")
        ttk.Button(btns, text="Close", command=win.destroy).pack(side="right")
        lb.bind("<<ListboxSelect>>", preview)
        reload()

    # ---------- light / dark theme ----------
    def toggle_theme(self):
        mode = "dark" if self.theme == "light" else "light"
        self.db.execute("INSERT OR REPLACE INTO settings VALUES('theme', ?)", (mode,))
        self.db.commit()
        self.apply_theme(mode)

    def apply_theme(self, mode, walk=True):
        pal = THEMES[mode]
        self.theme = mode
        style = ttk.Style()
        if mode == "dark":
            style.theme_use("clam")

            def cfg(name, **kw):
                try:
                    style.configure(name, **kw)
                except tk.TclError:
                    pass

            def mp(name, **kw):
                try:
                    style.map(name, **kw)
                except tk.TclError:
                    pass

            cfg(".", background=pal["bg"], foreground=pal["fg"], fieldbackground=pal["field"],
                bordercolor=pal["border"], lightcolor=pal["border"], darkcolor=pal["border"],
                troughcolor=pal["field"], insertcolor=pal["fg"], focuscolor=pal["bg"])
            cfg("TButton", background=pal["btn"], foreground=pal["fg"], padding=(8, 3))
            mp("TButton", background=[("active", pal["btn_active"]), ("disabled", pal["bg"])],
               foreground=[("disabled", pal["dim"])])
            cfg("TEntry", fieldbackground=pal["field"], foreground=pal["fg"], insertcolor=pal["fg"])
            cfg("TCombobox", fieldbackground=pal["field"], background=pal["btn"],
                foreground=pal["fg"], arrowcolor=pal["fg"], selectbackground=pal["field"],
                selectforeground=pal["fg"])
            mp("TCombobox", fieldbackground=[("readonly", pal["field"])],
               foreground=[("readonly", pal["fg"])], background=[("readonly", pal["btn"])])
            for name in ("TCheckbutton", "TRadiobutton"):
                cfg(name, background=pal["bg"], foreground=pal["fg"],
                    indicatorbackground=pal["field"], indicatorforeground=pal["fg"])
                mp(name, background=[("active", pal["bg"])],
                   indicatorbackground=[("selected", pal["sel"])])
            cfg("TScrollbar", background=pal["btn"], troughcolor=pal["bg"], arrowcolor=pal["fg"],
                bordercolor=pal["bg"])
            mp("TScrollbar", background=[("active", pal["btn_active"])])
            cfg("Horizontal.TProgressbar", background=pal["sel"], troughcolor=pal["field"])
            cfg("Treeview", background=pal["field"], fieldbackground=pal["field"], foreground=pal["fg"])
            cfg("Treeview.Heading", background=pal["btn"], foreground=pal["fg"])
            mp("Treeview", background=[("selected", pal["sel"])], foreground=[("selected", pal["selfg"])])
            cfg("TLabel", background=pal["bg"], foreground=pal["fg"])
        else:
            style.theme_use(self.default_theme)  # back to the native Windows look

        r = self.root
        r.configure(bg=pal["bg"])
        for pat, val in (
                ("*Listbox.background", pal["field"]), ("*Listbox.foreground", pal["fg"]),
                ("*Listbox.selectBackground", pal["sel"]), ("*Listbox.selectForeground", pal["selfg"]),
                ("*Text.background", pal["field"]), ("*Text.foreground", pal["fg"]),
                ("*Text.insertBackground", pal["fg"]), ("*Text.selectBackground", pal["sel"]),
                ("*Text.selectForeground", pal["selfg"]),
                ("*Canvas.background", pal["bg"]), ("*Toplevel.background", pal["bg"]),
                ("*Menu.background", pal["field"]), ("*Menu.foreground", pal["fg"]),
                ("*Menu.activeBackground", pal["sel"]), ("*Menu.activeForeground", pal["selfg"]),
                ("*Label.background", pal["bg"]), ("*Label.foreground", pal["fg"]),
                ("*Scale.background", pal["bg"]), ("*Scale.foreground", pal["fg"]),
                ("*Scale.troughColor", pal["field"]),
                ("*TCombobox*Listbox.background", pal["field"]),
                ("*TCombobox*Listbox.foreground", pal["fg"]),
                ("*TCombobox*Listbox.selectBackground", pal["sel"]),
                ("*TCombobox*Listbox.selectForeground", pal["selfg"])):
            r.option_add(pat, val)
        self.normal_bg = pal["bg"]
        if hasattr(self, "theme_btn"):
            self.theme_btn.config(text="☀ Light mode" if mode == "dark" else "☾ Dark mode")
        if walk:
            self.recolor_tree(r, pal)
            self.recolor()  # thumbnail borders use normal_bg
            self.set_titlebar(mode == "dark")

    def recolor_tree(self, w, pal):
        """Recolour tk (non-ttk) widgets that are already on screen."""
        if getattr(w, "no_theme", False):
            return
        cls = w.winfo_class()
        try:
            if cls in ("Tk", "Toplevel", "Frame", "Canvas"):
                w.configure(bg=pal["bg"])
            elif cls in ("Listbox", "Text"):
                w.configure(bg=pal["field"], fg=pal["fg"], selectbackground=pal["sel"],
                            selectforeground=pal["selfg"])
                if cls == "Text":
                    w.configure(insertbackground=pal["fg"])
            elif cls == "Scale":
                w.configure(bg=pal["bg"], fg=pal["fg"], troughcolor=pal["field"])
        except tk.TclError:
            pass
        for child in w.winfo_children():
            self.recolor_tree(child, pal)

    def set_titlebar(self, dark):
        """Dark title bar on Windows 10/11 (may need a click on the window to repaint)."""
        if os.name != "nt":
            return
        try:
            import ctypes
            self.root.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            val = ctypes.c_int(1 if dark else 0)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(val),
                                                       ctypes.sizeof(val))
        except Exception:
            pass

    # ---------- similar images ----------
    def describe(self, iid):
        path = self.db.execute("SELECT path FROM images WHERE id=?", (iid,)).fetchone()[0]
        try:
            with Image.open(path) as im:
                w, h = im.size
        except Exception:
            w = h = 0
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        return {"id": iid, "path": path, "w": w, "h": h, "pixels": w * h, "size": size}

    def similar_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("Find similar images")
        win.geometry("1060x700")
        win.transient(self.root)
        self.make_modal(win)
        st = {"groups": [], "cur": None, "items": [], "photos": [], "job": None}

        top = ttk.Frame(win)
        top.pack(fill="x", padx=12, pady=10)
        ttk.Label(top, text="Strictness:").pack(side="left")
        scale = tk.Scale(top, from_=0, to=10, orient="horizontal", length=220)
        scale.set(5)
        scale.pack(side="left", padx=6)
        ttk.Label(top, text="0 = near-identical, higher = looser matches. Try 3 to 5 first.").pack(
            side="left", padx=6)
        search_btn = ttk.Button(top, text="Search")
        search_btn.pack(side="left", padx=8)
        auto_btn = ttk.Button(top, text="Keep the largest in every group…", state="disabled")
        auto_btn.pack(side="left")
        bar = ttk.Progressbar(win, mode="determinate")
        bar.pack(fill="x", padx=12)
        status = ttk.Label(win, text="Press Search. Each image is analysed once and remembered, "
                           "so later searches are much quicker.")
        status.pack(anchor="w", padx=12, pady=4)

        body = ttk.Frame(win)
        body.pack(fill="both", expand=True, padx=12, pady=4)
        gl = tk.Listbox(body, width=22, exportselection=False, activestyle="none")
        gl.pack(side="left", fill="y")
        right = ttk.Frame(body)
        right.pack(side="left", fill="both", expand=True, padx=(8, 0))
        canvas = tk.Canvas(right, highlightthickness=0)
        sb = ttk.Scrollbar(right, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = ttk.Frame(canvas)
        canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))

        action = ttk.Frame(win)
        action.pack(fill="x", padx=12, pady=10)
        apply_btn = ttk.Button(action, text="Apply to this group (unticked go to the trash, undoable)")
        apply_btn.pack(side="left")
        skip_btn = ttk.Button(action, text="Skip group")
        skip_btn.pack(side="left", padx=6)

        def clear_view():
            for w in inner.winfo_children():
                w.destroy()
            st["items"], st["photos"], st["cur"] = [], [], None

        def fill_groups():
            gl.delete(0, "end")
            for n, g in enumerate(st["groups"], 1):
                gl.insert("end", f"Group {n} · {len(g)} images")
            clear_view()
            auto_btn.config(state="normal" if st["groups"] else "disabled")
            if st["groups"]:
                gl.selection_set(0)
                show_group()

        def show_group(event=None):
            sel = gl.curselection()
            if not sel:
                return
            clear_view()
            gid = st["cur"] = sel[0]
            infos = [self.describe(i) for i in st["groups"][gid][:30]]
            best = max(infos, key=lambda d: (d["pixels"], d["size"]))
            for n, d in enumerate(infos):
                cell = ttk.Frame(inner, padding=6)
                cell.grid(row=n // 3, column=n % 3, sticky="n")
                try:
                    im = Image.open(d["path"])
                    im.draft("RGB", (460, 460))
                    im = im.convert("RGB")
                    im.thumbnail((230, 230))
                except Exception:
                    im = Image.new("RGB", (230, 170), "#888888")
                ph = to_photo(im)
                st["photos"].append(ph)
                tk.Label(cell, image=ph).pack()
                ttk.Label(cell, justify="center", wraplength=230,
                          text=f"{Path(d['path']).name}\n{d['w']}×{d['h']} · {d['size'] / 1048576:.2f} MB"
                          ).pack()
                d["var"] = tk.BooleanVar(value=d is best)
                ttk.Checkbutton(cell, text="Keep", variable=d["var"]).pack()
                st["items"].append(d)
            canvas.yview_moveto(0)

        def remove_group(gid):
            del st["groups"][gid]
            fill_groups()
            if st["groups"]:
                gl.selection_clear(0, "end")
                gl.selection_set(min(gid, len(st["groups"]) - 1))
                show_group()

        def apply():
            gid = st["cur"]
            if gid is None:
                return
            keep = [d for d in st["items"] if d["var"].get()]
            drop = [d for d in st["items"] if not d["var"].get()]
            if not keep:
                messagebox.showwarning("Keep at least one", "Tick Keep on at least one image.",
                                       parent=win)
                return
            if drop:
                done, failed, freed = self.delete_dups(
                    [((keep[0]["id"], keep[0]["path"]), [(d["id"], d["path"]) for d in drop])])
                status.config(text=f"Moved {done} to the trash ({freed / 1048576:.1f} MB), undo from Restore points"
                              + (f", {failed} failed" if failed else ""))
            remove_group(gid)

        def skip():
            if st["cur"] is not None:
                remove_group(st["cur"])

        def auto_all():
            if not st["groups"]:
                return
            plan = []
            for g in st["groups"]:
                infos = [self.describe(i) for i in g]
                best = max(infos, key=lambda d: (d["pixels"], d["size"]))
                plan.append(((best["id"], best["path"]),
                             [(d["id"], d["path"]) for d in infos if d is not best]))
            extras = sum(len(x) for _, x in plan)
            if not messagebox.askyesno(
                    "Keep the largest",
                    f"Keep the largest image in each of {len(plan)} groups and move the other "
                    f"{extras} to the app trash?\nYou can undo this from Restore points.", parent=win):
                return
            done, failed, freed = self.delete_dups(plan)
            messagebox.showinfo("Done", f"Moved {done} files to the trash "
                                f"({freed / 1048576:.1f} MB).\nFailed: {failed}", parent=win)
            st["groups"] = []
            fill_groups()

        def poll():
            job = st["job"]
            if not job:
                return
            q = job[0]
            finished = False
            try:
                while True:
                    msg = q.get_nowait()
                    if msg[0] == "total":
                        bar.config(maximum=max(1, msg[1]), value=0)
                        status.config(text=f"Analysing {msg[1]} new images…" if msg[1]
                                      else "Comparing images…")
                    elif msg[0] == "progress":
                        bar.config(value=msg[1])
                    elif msg[0] == "searching":
                        bar.config(value=bar.cget("maximum"))
                        status.config(text="Comparing images…")
                    elif msg[0] == "groups":
                        st["groups"] = msg[1]
                        fill_groups()
                        n = len(msg[1])
                        status.config(text=f"Found {n} group{'s' if n != 1 else ''} of similar images."
                                      if n else "No similar images found. Try a higher strictness.")
                    elif msg[0] == "done":
                        if msg[1]:
                            status.config(text="Cancelled. Progress is kept.")
                        finished = True
                    elif msg[0] == "error":
                        messagebox.showerror("Search failed", msg[1], parent=win)
                        finished = True
            except queue.Empty:
                pass
            if finished:
                st["job"] = None
                search_btn.config(state="normal")
            else:
                win.after(150, poll)

        def search():
            if st["job"]:
                return
            q, cancel = queue.Queue(), threading.Event()
            st["job"] = (q, cancel)
            search_btn.config(state="disabled")
            status.config(text="Starting…")
            threading.Thread(target=similar_worker, args=(str(DB_PATH), scale.get(), q, cancel),
                             daemon=True).start()
            poll()

        def close():
            if st["job"]:
                st["job"][1].set()
                st["job"] = None
            win.destroy()
            self.cache.clear()
            self.refresh()

        search_btn.config(command=search)
        auto_btn.config(command=auto_all)
        apply_btn.config(command=apply)
        skip_btn.config(command=skip)
        ttk.Button(action, text="Close", command=close).pack(side="right")
        gl.bind("<<ListboxSelect>>", show_group)
        win.protocol("WM_DELETE_WINDOW", close)

    # ---------- drag and drop (optional) ----------
    def setup_dnd(self):
        if not DND_FILES:
            return
        try:
            self.root.drop_target_register(DND_FILES)
            self.root.dnd_bind("<<Drop>>", self.on_drop)
            self.status.config(text="Tip: drop folders or images onto this window to add them")
        except Exception:
            pass

    def on_drop(self, event):
        self.start_index(list(self.root.tk.splitlist(event.data)))

    # ---------- watch folders ----------
    def watch_folders(self):
        return [r[0] for r in self.db.execute("SELECT folder FROM watch ORDER BY folder")]

    def watch_enabled(self):
        r = self.db.execute("SELECT value FROM settings WHERE key='watch_enabled'").fetchone()
        return r is None or r[0] == "1"

    def watch_tick(self):
        try:
            if self.watch_enabled():
                folders = self.watch_folders()
                if folders:
                    self.start_index(folders, silent=True)
        finally:
            self.root.after(WATCH_MS, self.watch_tick)

    def watch_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("Watch folders")
        win.geometry("580x400")
        win.transient(self.root)
        self.make_modal(win)
        ttk.Label(win, justify="left", text=(
            "New images in these folders are added to the library automatically.\n"
            "They are checked once at startup, then every minute while the app is open.")
        ).pack(anchor="w", padx=12, pady=10)
        lb = tk.Listbox(win, activestyle="none")
        lb.pack(fill="both", expand=True, padx=12)

        def reload():
            lb.delete(0, "end")
            for f in self.watch_folders():
                lb.insert("end", f)

        def add():
            f = filedialog.askdirectory(parent=win, title="Folder to watch")
            if f:
                self.db.execute("INSERT OR IGNORE INTO watch VALUES(?)", (str(Path(f)),))
                self.db.commit()
                reload()
                self.start_index([str(Path(f))])  # import what is already in it

        def remove():
            for i in lb.curselection():
                self.db.execute("DELETE FROM watch WHERE folder=?", (lb.get(i),))
            self.db.commit()
            reload()

        def toggle():
            self.db.execute("INSERT OR REPLACE INTO settings VALUES('watch_enabled', ?)",
                            ("1" if enabled.get() else "0",))
            self.db.commit()

        def check_now():
            folders = self.watch_folders()
            if folders:
                self.start_index(folders)

        enabled = tk.BooleanVar(value=self.watch_enabled())
        ttk.Checkbutton(win, text="Check these folders automatically", variable=enabled,
                        command=toggle).pack(anchor="w", padx=12, pady=6)
        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=12, pady=(0, 10))
        ttk.Button(btns, text="Add folder…", command=add).pack(side="left")
        ttk.Button(btns, text="Remove selected", command=remove).pack(side="left", padx=4)
        ttk.Button(btns, text="Check now", command=check_now).pack(side="left")
        ttk.Button(btns, text="Close", command=win.destroy).pack(side="right")
        reload()

    def on_close(self):
        if self.detail_job:
            self.detail_job[1].set()
        if self.index_job:
            self.index_job[1].set()
            if self.index_thread:
                self.index_thread.join(timeout=3)
        self.root.destroy()

    # ---------- manual type override ----------
    def mark_showing(self):
        if not self.total:
            return
        kind = self.mark_var.get()
        if not messagebox.askyesno(
                "Mark type",
                f"Set the type to '{kind}' for all {self.total} images matching the "
                f"current search / filter (every page)?"):
            return
        w, p = self.where()
        self.end_point(self.begin_point(f"Mark {self.total} images as {kind}"), True)
        self.db.execute("UPDATE images SET kind=?" + w, [kind] + p)
        self.db.commit()
        self.status.config(text=f"Marked {self.total} as {kind}")
        self.refresh()

    # ---------- full-size viewer ----------
    def copy_prompt(self):
        text = self.prompt.get("1.0", "end").strip()
        if text:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.status.config(text="Prompt copied")

    def open_viewer(self, start_id=None):
        w, p = self.where()
        items = self.db.execute("SELECT id, path FROM images" + w + SORTS[self.sort_var.get()],
                                p).fetchall()
        if not items:
            return
        idx = next((n for n, r in enumerate(items) if r[0] == start_id), 0)
        win = tk.Toplevel(self.root)
        win.geometry("1100x800")
        win.configure(bg="black")
        win.no_theme = True
        row = self.db.execute("SELECT value FROM settings WHERE key='slideshow_seconds'").fetchone()
        secs = int(row[0]) if row and row[0].isdigit() and 1 <= int(row[0]) <= 60 else 4
        interval, shuffle = tk.IntVar(value=secs), tk.BooleanVar(value=False)
        bar = tk.Frame(win, bg="#141414")
        bar.pack(side="bottom", fill="x")
        canvas = tk.Canvas(win, bg="black", highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        st = {"i": idx, "img": None, "z": 1.0, "cx": 0.0, "cy": 0.0, "fit": True, "photo": None,
              "drag": None, "show": False, "full": False, "meta": (0, 0), "ready": False,
              "closed": False, "job": None, "hq": None, "resize": None}

        def button(text, cmd, **kw):
            b = flat_button(bar, text, lambda: (cmd(), canvas.focus_set()), **kw)
            b.pack(side="left", padx=(6, 0), pady=5)
            return b

        def label(text, **kw):
            lb = tk.Label(bar, text=text, bg="#141414", fg="#aaaaaa", **kw)
            lb.pack(side="left", padx=(8, 0))
            return lb

        def canvas_size():
            return max(50, canvas.winfo_width()), max(50, canvas.winfo_height())

        def refresh_meta():
            iid = items[st["i"]][0]
            st["meta"] = self.db.execute("SELECT fav, rating FROM images WHERE id=?", (iid,)).fetchone()

        def update_title():
            fav, rating = st["meta"]
            zoom = f"{round(st['z'] * 100)}%" if st["img"] is not None else ""
            zoom_lbl.config(text=zoom)
            win.title(f"{Path(items[st['i']][1]).name}    {st['i'] + 1} / {len(items)}    {zoom}    "
                      f"{'▶ ' if st['show'] else ''}{'♥ ' if fav else ''}{'★' * (rating or 0)}")

        def render(hq=True):
            if st["closed"]:
                return
            canvas.delete("all")
            img, (cw, ch) = st["img"], canvas_size()
            if img is None:
                canvas.create_text(cw / 2, ch / 2, text="(file missing)", fill="white")
                update_title()
                return
            if st["fit"]:
                st["z"] = fit_zoom(img.width, img.height, cw, ch)
                st["cx"], st["cy"] = img.width / 2, img.height / 2
            crop, x0, y0, st["cx"], st["cy"] = render_view(img, st["cx"], st["cy"], st["z"], cw, ch, hq)
            st["photo"] = to_photo(crop)
            canvas.create_image(x0, y0, anchor="nw", image=st["photo"])
            update_title()

        def later_sharp():  # quick preview while moving, full quality shortly after you stop
            if st["hq"]:
                win.after_cancel(st["hq"])
            st["hq"] = win.after(200, lambda: render(True))

        def load():
            try:
                with Image.open(items[st["i"]][1]) as im:
                    st["img"] = im.convert("RGB")
            except Exception:
                st["img"] = None
            st["fit"] = True
            refresh_meta()
            render()

        # ---- zoom and pan
        def zoom_by(factor, mx=None, my=None):
            img = st["img"]
            if img is None:
                return
            cw, ch = canvas_size()
            mx, my = (cw / 2 if mx is None else mx), (ch / 2 if my is None else my)
            z = st["z"]
            nz = min(max(z * factor, 0.02), 16.0)
            if nz == z:
                return
            st["cx"], st["cy"] = clamp_center(*zoom_at(st["cx"], st["cy"], z, nz, mx, my, cw, ch),
                                              img.width, img.height)
            st["z"], st["fit"] = nz, False
            render(False)
            later_sharp()

        def on_wheel(e):
            u = wheel_units(e)
            if u:
                zoom_by(1.2 ** max(-3.0, min(3.0, u)), e.x, e.y)

        def fit():
            st["fit"] = True
            render()

        def actual(e=None):  # 100%; a double-click zooms in on the spot you clicked
            img = st["img"]
            if img is None:
                return
            if e is not None and st["fit"] and abs(st["z"] - 1.0) > 1e-6:
                cw, ch = canvas_size()
                st["cx"], st["cy"] = clamp_center(*zoom_at(st["cx"], st["cy"], st["z"], 1.0, e.x, e.y, cw, ch),
                                                  img.width, img.height)
            elif e is not None and not st["fit"]:
                fit()
                return
            st["z"], st["fit"] = 1.0, False
            render()

        def drag_start(e):
            st["drag"] = (e.x, e.y, st["cx"], st["cy"])

        def drag_move(e):
            img = st["img"]
            if not st["drag"] or img is None:
                return
            cw, ch = canvas_size()
            if st["fit"] and img.width * st["z"] <= cw and img.height * st["z"] <= ch:
                return  # whole image already visible, nothing to pan
            x0, y0, cx0, cy0 = st["drag"]
            st["cx"], st["cy"] = clamp_center(cx0 - (e.x - x0) / st["z"], cy0 - (e.y - y0) / st["z"],
                                              img.width, img.height)
            st["fit"] = False
            render(False)
            later_sharp()

        # ---- moving between images and the slideshow
        def schedule_show():
            if st["job"]:
                win.after_cancel(st["job"])
                st["job"] = None
            if st["show"] and not st["closed"]:
                try:
                    delay = max(1, int(interval.get()))
                except (tk.TclError, ValueError):  # half-typed text in the box
                    delay = secs
                st["job"] = win.after(delay * 1000, advance)

        def advance():
            st["job"] = None
            if not st["show"] or st["closed"]:
                return
            n = len(items)
            if shuffle.get() and n > 1:
                j = st["i"]
                while j == st["i"]:
                    j = random.randrange(n)
            else:
                j = (st["i"] + 1) % n  # the slideshow loops
            st["i"] = j
            load()
            schedule_show()

        def toggle_show():
            st["show"] = not st["show"]
            show_btn.config(text="⏸ Pause" if st["show"] else "▶ Slideshow")
            schedule_show()
            update_title()

        def set_interval(v=None):
            try:
                v = int(interval.get() if v is None else v)
            except (tk.TclError, ValueError):
                v = secs
            v = min(max(v, 1), 60)
            interval.set(v)
            self.db.execute("INSERT OR REPLACE INTO settings VALUES('slideshow_seconds', ?)", (str(v),))
            self.db.commit()
            schedule_show()

        def go(delta=None, to=None):
            n = st["i"] + delta if delta is not None else to
            n = min(max(n, 0), len(items) - 1)
            if n != st["i"]:
                st["i"] = n
                load()
                schedule_show()  # restart the countdown after a manual move

        def toggle_full():
            st["full"] = not st["full"]
            win.attributes("-fullscreen", st["full"])

        def close():
            st["closed"] = True
            for k in ("job", "hq", "resize"):
                if st[k]:
                    try:
                        win.after_cancel(st[k])
                    except tk.TclError:
                        pass
            win.destroy()
            self.refresh()

        def escape(e=None):
            if st["full"]:
                toggle_full()
            else:
                close()

        def on_key(e):
            if e.widget.winfo_class() in ("Spinbox", "Entry"):
                return
            c = e.char
            iid = items[st["i"]][0]
            if c and c in "012345":
                self.db.execute("UPDATE images SET rating=? WHERE id=?", (int(c), iid))
            elif c.lower() == "f":
                self.db.execute("UPDATE images SET fav=1-fav WHERE id=?", (iid,))
            elif c in ("+", "="):
                zoom_by(1.25)
                return
            elif c in ("-", "_"):
                zoom_by(1 / 1.25)
                return
            elif c.lower() == "z":
                fit() if not st["fit"] else actual()
                return
            elif c.lower() == "s":
                toggle_show()
                return
            elif c == "[":
                set_interval(interval.get() - 1)
                return
            elif c == "]":
                set_interval(interval.get() + 1)
                return
            else:
                return
            self.db.commit()
            refresh_meta()
            update_title()

        def on_resize(e):
            if not st["ready"]:
                return
            if st["resize"]:
                win.after_cancel(st["resize"])
            st["resize"] = win.after(120, render)

        # ---- the control bar
        button("◀ Prev", lambda: go(-1))
        button("Next ▶", lambda: go(1))
        label("|")
        button("Fit", fit)
        button("100%", actual)
        button("−", lambda: zoom_by(1 / 1.25))
        button("+", lambda: zoom_by(1.25))
        zoom_lbl = label("", width=6)
        label("|")
        show_btn = button("▶ Slideshow", toggle_show)
        label("every")
        spin = tk.Spinbox(bar, from_=1, to=60, width=3, textvariable=interval, command=set_interval,
                          bg="#2b2b2b", fg="#dddddd", buttonbackground="#2b2b2b", relief="flat",
                          insertbackground="#dddddd")
        spin.pack(side="left", padx=(6, 0))
        spin.bind("<Return>", lambda e: (set_interval(), canvas.focus_set()))
        spin.bind("<FocusOut>", lambda e: set_interval())
        label("s")
        tk.Checkbutton(bar, text="Shuffle", variable=shuffle, bg="#141414", fg="#aaaaaa",
                       selectcolor="#2b2b2b", activebackground="#141414", activeforeground="#ffffff",
                       highlightthickness=0, bd=0).pack(side="left", padx=(8, 0))
        button("⛶ Full screen", toggle_full)
        tk.Label(bar, text="wheel zoom · drag pan · double-click 100% · S slideshow · F11 full screen",
                 bg="#141414", fg="#666666").pack(side="right", padx=8)

        canvas.bind("<MouseWheel>", on_wheel)
        canvas.bind("<Button-4>", on_wheel)
        canvas.bind("<Button-5>", on_wheel)
        canvas.bind("<ButtonPress-1>", drag_start)
        canvas.bind("<B1-Motion>", drag_move)
        canvas.bind("<Double-Button-1>", actual)
        canvas.bind("<Configure>", on_resize)

        def nav(fn):
            return lambda e: None if e.widget.winfo_class() in ("Spinbox", "Entry") else fn()

        win.bind("<Right>", nav(lambda: go(1)))
        win.bind("<space>", nav(lambda: go(1)))
        win.bind("<Left>", nav(lambda: go(-1)))
        win.bind("<BackSpace>", nav(lambda: go(-1)))
        win.bind("<Home>", nav(lambda: go(to=0)))
        win.bind("<End>", nav(lambda: go(to=len(items) - 1)))
        win.bind("<F11>", lambda e: toggle_full())
        win.bind("<Escape>", escape)
        win.bind("<Key>", on_key)
        win.protocol("WM_DELETE_WINDOW", close)
        win.focus_force()

        def start():
            st["ready"] = True
            load()
            canvas.focus_set()

        win.after(80, start)

    # ---------- library data: export / import / relocate ----------
    def library_data_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("Library data")
        win.geometry("560x400")
        win.transient(self.root)
        self.make_modal(win)
        ttk.Label(win, wraplength=520, justify="left", text=(
            "Your tags, ratings, favourites, albums and smart albums can be saved to one file and loaded "
            "on another computer (or after a reinstall). Images are matched by their content, not by where "
            "the files are, so it works across Windows, Mac and Linux. The images themselves are not "
            "included.")).pack(anchor="w", padx=14, pady=(14, 8))

        def row(title, text, command):
            f = ttk.Frame(win)
            f.pack(fill="x", padx=14, pady=6)
            ttk.Button(f, text=title, width=22, command=lambda: (win.destroy(), command())).pack(side="left")
            ttk.Label(f, text=text, wraplength=320, justify="left").pack(side="left", padx=10)

        row("Export library data…", "Save tags, ratings, favourites and albums to a file.", self.export_library_dialog)
        row("Import library data…", "Load such a file onto the images in this library, with a preview first "
            "and a restore point so it can be undone.", self.import_library_dialog)
        row("Relocate folders…", "Your images moved to another drive or folder? Change the folder in the "
            "library in one step.", self.relocate_dialog)
        ttk.Button(win, text="Close", command=win.destroy).pack(side="right", padx=14, pady=14)

    def library_scope_ids(self, scope):
        if scope == "all":
            return None
        if scope == "selected":
            return list(self.selected)
        w, p = self.where()
        return [r[0] for r in self.db.execute("SELECT id FROM images" + w, p)]

    def export_library_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("Export library data")
        win.geometry("560x420")
        win.transient(self.root)
        self.make_modal(win)
        scope_var = tk.StringVar(value="all")
        smart_var, settings_var = tk.BooleanVar(value=True), tk.BooleanVar(value=False)
        ttk.Label(win, text="What to export", font=("", 10, "bold")).pack(anchor="w", padx=14, pady=(14, 2))
        for value, text in (("all", "The whole library (images that have tags, ratings, favourites or albums)"),
                            ("current", "Only the images showing now (all of them, whatever they have)"),
                            ("selected", "Only the selected images")):
            ttk.Radiobutton(win, text=text, variable=scope_var, value=value).pack(anchor="w", padx=28)
        ttk.Checkbutton(win, variable=smart_var, text="Include smart albums").pack(anchor="w", padx=14, pady=(10, 0))
        ttk.Checkbutton(win, variable=settings_var,
                        text="Include settings (dark mode, thumbnail size, slideshow delay, export presets)"
                        ).pack(anchor="w", padx=14)
        ttk.Label(win, foreground="#777777", wraplength=520, justify="left", text=(
            "Folders are not included, because they differ between computers. Use Relocate folders after "
            "importing if your images live somewhere else.")).pack(anchor="w", padx=14, pady=8)
        status = ttk.Label(win, text="", wraplength=520, justify="left")
        status.pack(anchor="w", padx=14, pady=4)

        def run():
            ids = self.library_scope_ids(scope_var.get())
            if ids is not None and not ids:
                status.config(text="No images in that choice. Select some images first.")
                return
            path = filedialog.asksaveasfilename(
                parent=win, title="Save library data", defaultextension=".json", initialfile="dewey-library.json",
                filetypes=[("Dewey library data", "*.json"), ("All files", "*.*")])
            if not path:
                return
            data = collect_library_data(self.db, ids, only_with_data=scope_var.get() == "all",
                                        include_smart=smart_var.get(), include_settings=settings_var.get())
            Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            status.config(text=f"Saved {len(data['images'])} images, {len(data['albums'])} albums and "
                               f"{len(data['smart'])} smart albums to\n{path}")

        btns = ttk.Frame(win)
        btns.pack(side="bottom", fill="x", padx=14, pady=14)
        ttk.Button(btns, text="Export…", command=run).pack(side="left")
        ttk.Button(btns, text="Close", command=win.destroy).pack(side="right")

    def import_library_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("Import library data")
        win.geometry("680x680")
        win.transient(self.root)
        self.make_modal(win)
        file_var, mode_var = tk.StringVar(), tk.StringVar(value="merge")
        types_var, smart_var, settings_var = tk.BooleanVar(value=False), tk.BooleanVar(value=True), tk.BooleanVar(value=False)
        st = {"data": None, "report": ""}
        ttk.Label(win, text="File", font=("", 10, "bold")).pack(anchor="w", padx=14, pady=(14, 2))
        fr = ttk.Frame(win)
        fr.pack(fill="x", padx=14)
        ttk.Entry(fr, textvariable=file_var).pack(side="left", fill="x", expand=True)
        ttk.Button(fr, text="Browse…", command=lambda: (file_var.set(filedialog.askopenfilename(
            parent=win, title="Library data file", filetypes=[("Dewey library data", "*.json"), ("All files", "*.*")])
            or file_var.get()), load())).pack(side="left", padx=6)
        ttk.Label(win, text="How to combine", font=("", 10, "bold")).pack(anchor="w", padx=14, pady=(10, 2))
        for value, text in (("merge", "Merge: add to what I already have (tags combined, higher rating wins, any favourite stays)"),
                            ("replace", "Replace: make the matched images exactly as in the file (their other tags and albums are removed)")):
            ttk.Radiobutton(win, text=text, variable=mode_var, value=value, command=lambda: preview()).pack(anchor="w", padx=28)
        ttk.Checkbutton(win, variable=types_var, command=lambda: preview(),
                        text="Also apply image types (photo / ai / other)").pack(anchor="w", padx=14, pady=(8, 0))
        ttk.Checkbutton(win, variable=smart_var, command=lambda: preview(), text="Add smart albums").pack(anchor="w", padx=14)
        ttk.Checkbutton(win, variable=settings_var, command=lambda: preview(),
                        text="Apply settings from the file").pack(anchor="w", padx=14)
        ttk.Label(win, text="Preview", font=("", 10, "bold")).pack(anchor="w", padx=14, pady=(10, 2))
        box = tk.Text(win, height=16, wrap="word", state="disabled")
        box.pack(fill="both", expand=True, padx=14)
        status = ttk.Label(win, text="")
        status.pack(anchor="w", padx=14, pady=4)

        def show(text):
            box.config(state="normal")
            box.delete("1.0", "end")
            box.insert("1.0", text)
            box.config(state="disabled")

        def describe(r, dry):
            lines = [f"The file holds {r['in_file']} images; {r['matched_hashes']} of them are in this library "
                     f"({r['matched_images']} image(s) here, counting copies) and {len(r['unmatched'])} are not.", ""]
            lines += [f"{'Would add' if dry else 'Added'} {r['tags_added']} tag(s)"
                      + (f" and remove {r['tags_removed']}" if r["tags_removed"] else ""),
                      f"{r['ratings_changed']} rating(s) and {r['favs_changed']} favourite(s) changed",
                      f"{r['album_links_added']} album membership(s), {r['albums_created']} new album(s)",
                      f"{r['smart_added']} smart album(s) added" + (f", {r['smart_replaced']} replaced" if r["smart_replaced"] else "")]
            if r["kinds_changed"]:
                lines.append(f"{r['kinds_changed']} image type(s) changed")
            if r["settings_applied"]:
                lines.append(f"{r['settings_applied']} setting(s) applied")
            for name, why in r["smart_skipped"][:10]:
                lines.append(f"Smart album '{name}' skipped: {why}")
            if r["unmatched"]:
                lines += ["", "Not found in this library (add the folder they live in, then import again):"]
                lines += [f"  {n}  ({h})" for n, h in r["unmatched"][:25]]
                if len(r["unmatched"]) > 25:
                    lines.append(f"  ... and {len(r['unmatched']) - 25} more (Save report… has them all)")
            return "\n".join(lines)

        def load():
            path = file_var.get().strip()
            if not path:
                return
            try:
                text = Path(path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as e:
                st["data"] = None
                show(f"Cannot read that file: {e}")
                return
            data, err = parse_library_data(text)
            if err:
                st["data"] = None
                show(err)
                return
            st["data"] = data
            has_settings = bool(data["settings"])
            status.config(text=f"File made {data['exported'] or 'at an unknown time'}"
                               + ("" if has_settings else " (it has no settings)"))
            preview()

        def options():
            return dict(mode=mode_var.get(), apply_types=types_var.get(), apply_smart=smart_var.get(),
                        apply_settings=settings_var.get())

        def preview():
            if not st["data"]:
                return
            r = apply_import(self.db, st["data"], dry_run=True, **options())
            st["report"] = describe(r, True)
            if r["unmatched"]:
                st["report"] += "\n\nAll unmatched:\n" + "\n".join(f"  {n}  ({h})" for n, h in r["unmatched"])
            show(describe(r, True))

        def save_report():
            if not st["report"]:
                return
            path = filedialog.asksaveasfilename(parent=win, defaultextension=".txt", initialfile="import-report.txt")
            if path:
                Path(path).write_text(st["report"], encoding="utf-8")

        def run():
            if not st["data"]:
                messagebox.showinfo("Import", "Choose a library data file first.", parent=win)
                return
            if not messagebox.askyesno("Import", "Apply this to your library?\n\nA restore point is made first, so "
                                       "you can undo it from Restore points.", parent=win):
                return
            rp = self.begin_point("Import library data")
            try:
                r = apply_import(self.db, st["data"], **options())
            except Exception as e:
                messagebox.showerror("Import failed", f"Nothing was changed.\n\n{e}", parent=win)
                self.end_point(rp, False)
                return
            self.end_point(rp, True)
            show(describe(r, False))
            self.status.config(text=f"Imported library data: {r['matched_hashes']} images matched")
            self.refresh_sidebar()
            self.refresh()

        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=14, pady=10)
        ttk.Button(btns, text="Import", command=run).pack(side="left")
        ttk.Button(btns, text="Save report…", command=save_report).pack(side="left", padx=6)
        ttk.Button(btns, text="Close", command=win.destroy).pack(side="right")
        show("Choose a library data file to see what importing it would do.")

    def relocate_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("Relocate folders")
        win.geometry("700x520")
        win.transient(self.root)
        self.make_modal(win)
        old_var, new_var, watch_var = tk.StringVar(), tk.StringVar(), tk.BooleanVar(value=True)
        ttk.Label(win, wraplength=660, justify="left", text=(
            "Moved your images to another drive or folder, or to another computer? Enter the folder as the "
            "library knows it now and where it is now. Every image under the old folder is pointed at the new one. "
            "Files are not moved. A restore point is made first.")).pack(anchor="w", padx=14, pady=(14, 6))
        for label, var, browse in (("Old folder (as the library has it):", old_var, False), ("New folder:", new_var, True)):
            ttk.Label(win, text=label).pack(anchor="w", padx=14, pady=(6, 0))
            f = ttk.Frame(win)
            f.pack(fill="x", padx=14)
            ttk.Entry(f, textvariable=var).pack(side="left", fill="x", expand=True)
            if browse:
                ttk.Button(f, text="Browse…", command=lambda: new_var.set(
                    filedialog.askdirectory(parent=win, title="New folder") or new_var.get())).pack(side="left", padx=6)
            else:
                ttk.Button(f, text="Detect", command=lambda: old_var.set(common_folder(
                    [r[0] for r in self.db.execute("SELECT path FROM images")]))).pack(side="left", padx=6)
        ttk.Checkbutton(win, variable=watch_var, text="Also update watched folders").pack(anchor="w", padx=14, pady=8)
        box = tk.Text(win, height=10, wrap="word", state="disabled")
        box.pack(fill="both", expand=True, padx=14)

        def show(text):
            box.config(state="normal")
            box.delete("1.0", "end")
            box.insert("1.0", text)
            box.config(state="disabled")

        def preview():
            old, new = old_var.get().strip(), new_var.get().strip()
            if not old or not new:
                show("Enter both folders.")
                return None
            pl = plan_relocate(self.db, old, new)
            if not pl["moves"] and not pl["clashes"]:
                show("No image in the library is under that old folder. Check the spelling, or press Detect.")
                return pl
            lines = [f"{len(pl['moves'])} image(s) would move to the new folder."]
            if pl["clashes"]:
                lines.append(f"{pl['clashes']} would clash with images already at the new place and are left alone.")
            lines.append(f"Of the first {pl['checked']} checked, {pl['exist']} exist at the new place"
                         + (" (good)." if pl["checked"] and pl["exist"] == pl["checked"] else
                            ". If few exist there, the new folder may be wrong."))
            if pl["moves"]:
                i, t = pl["moves"][0]
                lines += ["", "Example:", "  " + self.db.execute("SELECT path FROM images WHERE id=?", (i,)).fetchone()[0],
                          "  becomes", "  " + t]
            show("\n".join(lines))
            return pl

        def run():
            pl = preview()
            if not pl or not pl["moves"]:
                return
            if not messagebox.askyesno("Relocate", f"Point {len(pl['moves'])} images at the new folder?\n\n"
                                       "You can undo this from Restore points.", parent=win):
                return
            rp = self.begin_point(f"Relocate {len(pl['moves'])} images")
            moved, clashes, watch = apply_relocate(self.db, old_var.get().strip(), new_var.get().strip(), watch_var.get())
            self.end_point(rp, True)
            self.cache.clear()
            self.refresh()
            show(f"Done. {moved} image(s) now point at the new folder"
                 + (f", {watch} watched folder(s) updated" if watch else "")
                 + (f", {clashes} left alone" if clashes else "") + ".")
            self.status.config(text=f"Relocated {moved} images")

        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=14, pady=10)
        ttk.Button(btns, text="Preview", command=preview).pack(side="left")
        ttk.Button(btns, text="Relocate", command=run).pack(side="left", padx=6)
        ttk.Button(btns, text="Close", command=win.destroy).pack(side="right")
        show("Enter the old and new folders, then Preview.")

    # ---------- export resized or converted copies ----------
    def export_album_copies(self, aid):
        self.show_album(aid)
        self.export_dialog(scope="current")

    def stored_json(self, key, default):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        try:
            return json.loads(row[0]) if row else default
        except ValueError:
            return default

    def store_json(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES(?, ?)", (key, json.dumps(value)))
        self.db.commit()

    def first_tag_of(self, iid):
        t = self.db.execute("SELECT tag FROM tags WHERE image_id=? ORDER BY tag LIMIT 1", (iid,)).fetchone()
        return t[0] if t else ""

    def export_rows(self, scope):
        cols = "SELECT id, path, taken, kind, width, height FROM images"
        if scope == "selected":
            ids = list(self.selected)
            if not ids:
                return []
            return self.db.execute(cols + f" WHERE id IN ({','.join('?' * len(ids))}) ORDER BY taken, path",
                                   ids).fetchall()
        if scope == "all":
            return self.db.execute(cols + " ORDER BY taken, path").fetchall()
        w, p = self.where()
        return self.db.execute(cols + w + " ORDER BY taken, path", p).fetchall()

    def export_dialog(self, scope=None):
        win = tk.Toplevel(self.root)
        win.title("Export images")
        win.geometry("760x820")
        win.transient(self.root)
        self.make_modal(win)
        last = {**EXPORT_DEFAULTS, **self.stored_json("export_last", {})}
        user_presets = self.stored_json("export_presets", {})
        scope_var = tk.StringVar(value=scope or ("selected" if self.selected else "current"))
        preset_var = tk.StringVar(value="")
        fmt_var, mode_var = tk.StringVar(value=last["format"]), tk.StringVar(value=last["mode"])
        q_var = tk.IntVar(value=int(last["quality"]))
        a_var, b_var = tk.StringVar(value=str(last["a"])), tk.StringVar(value=str(last["b"]))
        enlarge_var, meta_var = tk.BooleanVar(value=bool(last["enlarge"])), tk.BooleanVar(value=bool(last["keep_meta"]))
        bg_var, pattern_var = tk.StringVar(value=last["bg"]), tk.StringVar(value=last["pattern"])
        dest_var = tk.StringVar(value=self.stored_json("export_dest", ""))
        add_var = tk.BooleanVar(value=False)
        st = {"job": None}

        pad = {"padx": 12, "pady": 3}

        def heading(text):
            ttk.Label(win, text=text, font=("", 10, "bold")).pack(anchor="w", padx=12, pady=(10, 2))

        heading("Which images?")
        sc = ttk.Frame(win)
        sc.pack(anchor="w", padx=24)
        for value, text in (("selected", "The selected images"), ("current", "Everything showing now"),
                            ("all", "Whole library")):
            ttk.Radiobutton(sc, text=text, variable=scope_var, value=value).pack(side="left", padx=(0, 14))

        heading("Preset")
        pr = ttk.Frame(win)
        pr.pack(fill="x", **pad)
        preset_box = ttk.Combobox(pr, textvariable=preset_var, state="readonly", width=34)
        preset_box.pack(side="left")
        save_btn = ttk.Button(pr, text="Save as preset…")
        save_btn.pack(side="left", padx=6)
        del_btn = ttk.Button(pr, text="Delete preset")
        del_btn.pack(side="left")

        heading("Format and quality")
        fq = ttk.Frame(win)
        fq.pack(fill="x", **pad)
        ttk.Label(fq, text="Format:").pack(side="left")
        fmt_box = ttk.Combobox(fq, textvariable=fmt_var, state="readonly", width=14,
                               values=["Keep original", "JPG", "PNG", "WebP"])
        fmt_box.pack(side="left", padx=6)
        ttk.Label(fq, text="Quality:").pack(side="left", padx=(12, 0))
        scale = tk.Scale(fq, from_=1, to=100, orient="horizontal", variable=q_var, length=220)
        scale.pack(side="left", padx=6)
        ttk.Label(fq, text="(100 = lossless WebP)").pack(side="left")

        heading("Size")
        sz = ttk.Frame(win)
        sz.pack(fill="x", **pad)
        mode_box = ttk.Combobox(sz, textvariable=mode_var, state="readonly", width=20, values=EXPORT_MODES)
        mode_box.pack(side="left")
        lab_a = ttk.Label(sz, text="", width=15, anchor="e")
        lab_a.pack(side="left")
        ent_a = ttk.Entry(sz, textvariable=a_var, width=8)
        ent_a.pack(side="left", padx=4)
        lab_b = ttk.Label(sz, text="", width=15, anchor="e")
        lab_b.pack(side="left")
        ent_b = ttk.Entry(sz, textvariable=b_var, width=8)
        ent_b.pack(side="left", padx=4)
        ttk.Checkbutton(win, text="Allow enlarging small images (off by default)",
                        variable=enlarge_var).pack(anchor="w", padx=24)

        heading("Transparency and metadata")
        tm = ttk.Frame(win)
        tm.pack(fill="x", **pad)
        ttk.Label(tm, text="Background for see-through images when saving as JPG:").pack(side="left")
        ttk.Entry(tm, textvariable=bg_var, width=9).pack(side="left", padx=6)
        ttk.Checkbutton(win, variable=meta_var,
                        text="Keep metadata (camera details; an AI prompt is kept only in PNG files)"
                        ).pack(anchor="w", padx=24)
        ttk.Label(win, foreground="#777777", text="Off by default: copies carry no prompt, location or edit "
                  "history. Photos taken sideways are always rotated the right way up.").pack(anchor="w", padx=24)

        heading("File names and destination")
        nm = ttk.Frame(win)
        nm.pack(fill="x", **pad)
        ttk.Label(nm, text="Name pattern:").pack(side="left")
        ttk.Entry(nm, textvariable=pattern_var, width=30).pack(side="left", padx=6)
        ttk.Label(nm, foreground="#777777",
                  text="{name} {date} {type} {tag} {n} {n:03} {w} {h}").pack(side="left")
        ds = ttk.Frame(win)
        ds.pack(fill="x", **pad)
        ttk.Label(ds, text="Folder:").pack(side="left")
        ttk.Entry(ds, textvariable=dest_var).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(ds, text="Browse…", command=lambda: dest_var.set(
            filedialog.askdirectory(parent=win, title="Export to") or dest_var.get())).pack(side="left")
        ttk.Checkbutton(win, variable=add_var,
                        text="Add the exported copies to the library afterwards").pack(anchor="w", padx=24)

        heading("Preview")
        box = tk.Text(win, height=8, wrap="none", state="disabled")
        box.pack(fill="both", expand=True, padx=12)
        bar = ttk.Progressbar(win, mode="determinate")
        bar.pack(fill="x", padx=12, pady=(6, 0))
        status = ttk.Label(win, text="")
        status.pack(anchor="w", padx=12, pady=4)

        def show(text):
            box.config(state="normal")
            box.delete("1.0", "end")
            box.insert("1.0", text)
            box.config(state="disabled")

        def form():
            return dict(format=fmt_var.get(), quality=q_var.get(), mode=mode_var.get(), a=a_var.get(),
                        b=b_var.get(), enlarge=enlarge_var.get(), bg=bg_var.get(), keep_meta=meta_var.get(),
                        pattern=pattern_var.get())

        def apply(o):
            o = {**EXPORT_DEFAULTS, **o}
            fmt_var.set(o["format"])
            q_var.set(int(o["quality"]))
            mode_var.set(o["mode"])
            a_var.set(str(o["a"]))
            b_var.set(str(o["b"]))
            enlarge_var.set(bool(o["enlarge"]))
            bg_var.set(o["bg"])
            meta_var.set(bool(o["keep_meta"]))
            pattern_var.set(o["pattern"])
            sync()

        def sync(event=None):
            mode = mode_var.get()
            labels = {"Percentage": ("Percent:", ""), "Longest edge (px)": ("Longest edge px:", ""),
                      "Exact width (px)": ("Width px:", ""), "Exact height (px)": ("Height px:", ""),
                      "Fit inside box (px)": ("Box width px:", "Box height px:")}
            la, lb = labels.get(mode, ("", ""))
            lab_a.config(text=la)
            lab_b.config(text=lb)
            ent_a.config(state="normal" if mode != "Keep original size" else "disabled")
            ent_b.config(state="normal" if mode == "Fit inside box (px)" else "disabled")
            scale.config(state="disabled" if fmt_var.get() == "PNG" else "normal")

        def all_presets():
            return {**EXPORT_PRESETS, **user_presets}

        def reload_presets():
            preset_box.config(values=list(all_presets()))

        def on_preset(event=None):
            o = all_presets().get(preset_var.get())
            if o:
                apply(o)

        def save_preset():
            o, err = build_export_opts(form())
            if err:
                messagebox.showinfo("Preset", err, parent=win)
                return
            name = simpledialog.askstring("Save preset", "Name for this preset:", parent=win)
            if not name or not name.strip():
                return
            name = name.strip()
            if name in EXPORT_PRESETS:
                messagebox.showinfo("Preset", "That is the name of a built-in preset. Choose another.", parent=win)
                return
            user_presets[name] = {k: o[k] for k in EXPORT_DEFAULTS if k in o}
            user_presets[name]["a"] = form()["a"]
            user_presets[name]["b"] = form()["b"]
            self.store_json("export_presets", user_presets)
            reload_presets()
            preset_var.set(name)

        def delete_preset():
            name = preset_var.get()
            if name in user_presets:
                del user_presets[name]
                self.store_json("export_presets", user_presets)
                preset_var.set("")
                reload_presets()
            else:
                messagebox.showinfo("Preset", "Built-in presets cannot be deleted. "
                                    "Pick one of your own presets first.", parent=win)

        def preview():
            o, err = build_export_opts(form())
            if err:
                show(err)
                return
            rows = self.export_rows(scope_var.get())
            if not rows:
                show("No images to export." + (" Select some images first." if scope_var.get() == "selected" else ""))
                return
            dest = dest_var.get().strip()
            plan = plan_export(rows, o, dest or ".", self.first_tag_of)
            lines = [f"{len(plan)} image(s)  →  {dest or '(choose a folder first)'}", ""]
            for it in plan[:12]:
                (iw, ih), (ow, oh) = it["size_in"], it["size_out"]
                lines.append(f"{it['src'].name}  ({iw}×{ih})   →   {it['dest'].name}  ({ow}×{oh})")
            if len(plan) > 12:
                lines.append(f"... and {len(plan) - 12} more")
            show("\n".join(lines))

        def finish(ok, failed, errors, cancelled, dest):
            st["job"] = None
            go_btn.config(state="normal")
            close_btn.config(text="Close")
            text = f"Exported {ok} image(s)" + (f", {failed} failed" if failed else "") + (" (cancelled)" if cancelled else "")
            status.config(text=text)
            show(text + ("\n\n" + "\n".join(f"{Path(p).name}: {e}" for p, e in errors) if errors else ""))
            if add_var.get() and ok:
                self.start_index([dest])

        def poll():
            job = st["job"]
            if not job:
                return
            q, _, dest = job
            done = None
            try:
                while True:
                    msg = q.get_nowait()
                    if msg[0] == "progress":
                        bar.config(maximum=max(1, msg[2]), value=msg[1])
                        status.config(text=f"Exporting… {msg[1]} of {msg[2]}")
                    elif msg[0] == "done":
                        done = msg
            except queue.Empty:
                pass
            if done:
                finish(done[1], done[2], done[3], done[4], dest)
            else:
                win.after(150, poll)

        def run():
            o, err = build_export_opts(form())
            if err:
                messagebox.showinfo("Export", err, parent=win)
                return
            dest = dest_var.get().strip()
            if not dest:
                messagebox.showinfo("Export", "Choose a folder to export to.", parent=win)
                return
            rows = self.export_rows(scope_var.get())
            if not rows:
                messagebox.showinfo("Export", "There are no images to export.", parent=win)
                return
            try:
                Path(dest).mkdir(parents=True, exist_ok=True)
            except OSError as e:
                messagebox.showinfo("Export", f"Cannot use that folder: {e}", parent=win)
                return
            plan = plan_export(rows, o, dest, self.first_tag_of, exact_first=0)
            if not messagebox.askyesno("Export", f"Write {len(plan)} copies to\n{dest}?\n\n"
                                       "Your original images are not changed.", parent=win):
                return
            self.store_json("export_last", {**{k: o[k] for k in EXPORT_DEFAULTS if k in o},
                                             "a": form()["a"], "b": form()["b"]})
            self.store_json("export_dest", dest)
            q, cancel = queue.Queue(), threading.Event()
            st["job"] = (q, cancel, dest)
            go_btn.config(state="disabled")
            close_btn.config(text="Cancel export")
            bar.config(value=0, maximum=max(1, len(plan)))
            threading.Thread(target=export_worker,
                             args=([(it["src"], it["dest"]) for it in plan], o, q, cancel), daemon=True).start()
            poll()

        def close():
            if st["job"]:
                st["job"][1].set()  # cancel; finish() reports what was done
                return
            win.destroy()

        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=12, pady=10)
        ttk.Button(btns, text="Preview", command=preview).pack(side="left")
        ttk.Button(btns, text="Open folder", command=lambda: dest_var.get().strip() and os.path.isdir(
            dest_var.get().strip()) and open_path(dest_var.get().strip())).pack(side="left", padx=6)
        close_btn = ttk.Button(btns, text="Close", command=close)
        close_btn.pack(side="right")
        go_btn = ttk.Button(btns, text="Export", command=run)
        go_btn.pack(side="right", padx=6)

        save_btn.config(command=save_preset)
        del_btn.config(command=delete_preset)
        preset_box.bind("<<ComboboxSelected>>", on_preset)
        fmt_box.bind("<<ComboboxSelected>>", sync)
        mode_box.bind("<<ComboboxSelected>>", sync)
        win.protocol("WM_DELETE_WINDOW", close)
        reload_presets()
        sync()
        show("Choose the options, then Preview to see the file names and sizes, or Export.")

    # ---------- compare two images ----------
    def compare_selected(self):
        order = [r[0] for r in self.rows if r[0] in self.selected]
        if not order:
            self.status.config(text="Select two images (Ctrl-click), then press C to compare them")
            return
        if len(order) != 2:
            messagebox.showinfo("Compare", "Select exactly two images on this page (Ctrl-click) to compare.")
            return
        self.open_compare(order)

    def open_compare(self, ids):
        panes = []
        for iid in ids:
            path, fav, rating = self.db.execute("SELECT path, fav, rating FROM images WHERE id=?",
                                                (iid,)).fetchone()
            panes.append({"id": iid, "path": path, "img": None, "bytes": 0, "z": 1.0, "cx": 0.0,
                          "cy": 0.0, "fav": fav or 0, "rating": rating or 0})
        win = tk.Toplevel(self.root)
        win.geometry("1400x820")
        win.configure(bg="black")
        win.no_theme = True
        BAR = "#141414"
        bar = tk.Frame(win, bg=BAR)
        bar.pack(side="top", fill="x")
        body = tk.Frame(win, bg="black")
        body.pack(fill="both", expand=True)
        body.grid_rowconfigure(0, weight=1)
        link_var = tk.BooleanVar(value=True)
        secs_var = tk.StringVar(value="0.8")
        st = {"mode": "side", "cur": 0, "fit": True, "link": True, "drag": None, "hover": 0, "auto": False,
              "closed": False, "ready": False, "hq": None, "resize": None, "job": None}
        slots = []

        def pane_for(slot):
            return st["cur"] if st["mode"] == "blink" else slot

        def csize(slot):
            c = slots[slot]["canvas"]
            return max(50, c.winfo_width()), max(50, c.winfo_height())

        def caption(pi):
            p = panes[pi]
            dim = f"{p['img'].width}×{p['img'].height}" if p["img"] is not None else "missing"
            return (f"{'AB'[pi]}   {Path(p['path']).name}  ·  {dim}  ·  {p['bytes'] / 1048576:.2f} MB   "
                    f"{'♥ ' if p['fav'] else ''}{'★' * p['rating']}")

        def update_title():
            win.title(f"Compare: {Path(panes[0]['path']).name}  vs  {Path(panes[1]['path']).name}"
                      f"   [{'linked' if st['link'] else 'unlinked'}]")

        def settle_fit():
            """Make each pane's zoom and centre match its fitted view, before zooming away from it."""
            for pi, p in enumerate(panes):
                if p["img"] is not None:
                    cw, ch = csize(pi if st["mode"] == "side" else 0)
                    p["z"] = fit_zoom(p["img"].width, p["img"].height, cw, ch, cap=None)
                    p["cx"], p["cy"] = p["img"].width / 2, p["img"].height / 2

        def draw(slot, hq=True):
            pi, sl = pane_for(slot), slots[slot]
            p, c = panes[pi], sl["canvas"]
            c.delete("all")
            sl["cap"].config(text=caption(pi))
            cw, ch = csize(slot)
            if p["img"] is None:
                c.create_text(cw / 2, ch / 2, text="(file missing)", fill="white")
                return
            img = p["img"]
            if st["fit"]:
                p["z"] = fit_zoom(img.width, img.height, cw, ch, cap=None)
                p["cx"], p["cy"] = img.width / 2, img.height / 2
            crop, x0, y0, p["cx"], p["cy"] = render_view(img, p["cx"], p["cy"], p["z"], cw, ch, hq)
            sl["photo"] = to_photo(crop)
            c.create_image(x0, y0, anchor="nw", image=sl["photo"])
            c.create_text(10, 8, anchor="nw", text="AB"[pi], fill="#ffd54a", font=("", 18, "bold"))

        def render_all(hq=True):
            if st["closed"]:
                return
            for slot in range(1 if st["mode"] == "blink" else 2):
                draw(slot, hq)
            update_title()

        def later_sharp():
            if st["hq"]:
                win.after_cancel(st["hq"])
            st["hq"] = win.after(200, lambda: render_all(True))

        def sync(pi, old_z):
            """Keep the other image looking at the same spot at the same zoom."""
            a, b = panes[pi], panes[1 - pi]
            if st["link"] and a["img"] is not None and b["img"] is not None:
                b["z"], b["cx"], b["cy"] = link_pane(a["img"], a["z"], a["cx"], a["cy"], old_z, b["img"], b["z"])

        # ---- zoom, pan, fit
        def zoom_by(slot, factor, mx=None, my=None):
            pi = pane_for(slot)
            p = panes[pi]
            if p["img"] is None:
                return
            if st["fit"]:
                settle_fit()
            cw, ch = csize(slot)
            mx, my = (cw / 2 if mx is None else mx), (ch / 2 if my is None else my)
            old = p["z"]
            nz = min(max(old * factor, 0.02), 32.0)
            if nz == old:
                return
            p["cx"], p["cy"] = clamp_center(*zoom_at(p["cx"], p["cy"], old, nz, mx, my, cw, ch),
                                            p["img"].width, p["img"].height)
            p["z"], st["fit"] = nz, False
            sync(pi, old)
            render_all(False)
            later_sharp()

        def on_wheel(slot):
            def handler(e):
                u = wheel_units(e)
                if u:
                    zoom_by(slot, 1.2 ** max(-3.0, min(3.0, u)), e.x, e.y)
            return handler

        def drag_start(slot):
            def handler(e):
                pi = pane_for(slot)
                st["drag"] = (e.x, e.y, panes[pi]["cx"], panes[pi]["cy"], pi)
            return handler

        def drag_move(slot):
            def handler(e):
                if not st["drag"]:
                    return
                x0, y0, cx0, cy0, pi = st["drag"]
                p = panes[pi]
                if p["img"] is None:
                    return
                if st["fit"]:
                    settle_fit()
                    cx0, cy0 = p["cx"], p["cy"]
                    st["drag"] = (x0, y0, cx0, cy0, pi)
                st["fit"] = False
                p["cx"], p["cy"] = clamp_center(cx0 - (e.x - x0) / p["z"], cy0 - (e.y - y0) / p["z"],
                                                p["img"].width, p["img"].height)
                sync(pi, None)
                render_all(False)
                later_sharp()
            return handler

        def fit():
            st["fit"] = True
            render_all()

        def actual():
            settle_fit()
            for p in panes:
                p["z"] = 1.0
            st["fit"] = False
            sync(0, None)
            render_all()

        def toggle_actual():
            fit() if not st["fit"] else actual()

        # ---- modes: side by side, blink, auto-blink, swap, link
        def set_mode(mode):
            st["mode"] = mode
            if mode == "blink":
                slots[1]["frame"].grid_remove()
                body.grid_columnconfigure(0, weight=1, uniform="")
                body.grid_columnconfigure(1, weight=0, uniform="")
            else:
                slots[1]["frame"].grid(row=0, column=1, sticky="nsew")
                for c in (0, 1):
                    body.grid_columnconfigure(c, weight=1, uniform="pane")
            mode_btn.config(text="Blink mode" if mode == "side" else "Side by side")
            win.update_idletasks()
            render_all()

        def toggle_mode():
            set_mode("blink" if st["mode"] == "side" else "side")

        def flip():
            if st["mode"] == "blink":
                st["cur"] = 1 - st["cur"]
                render_all()

        def auto_tick():
            st["job"] = None
            if st["auto"] and not st["closed"] and st["mode"] == "blink":
                flip()
                try:
                    delay = float(secs_var.get())
                except ValueError:
                    delay = 0.8
                st["job"] = win.after(int(min(max(delay, 0.2), 5.0) * 1000), auto_tick)

        def toggle_auto():
            st["auto"] = not st["auto"]
            auto_btn.config(text="Stop auto-blink" if st["auto"] else "Auto-blink")
            if st["job"]:
                win.after_cancel(st["job"])
                st["job"] = None
            if st["auto"]:
                if st["mode"] != "blink":
                    set_mode("blink")
                auto_tick()

        def swap():
            panes[0], panes[1] = panes[1], panes[0]
            render_all()

        def toggle_link():
            st["link"] = link_var.get()
            if st["link"] and not st["fit"]:
                sync(pane_for(st["hover"]), None)
                render_all()
            update_title()

        # ---- per-image actions
        def rate_pane(pi, n):
            p = panes[pi]
            p["rating"] = n
            self.db.execute("UPDATE images SET rating=? WHERE id=?", (n, p["id"]))
            self.db.commit()
            render_all()

        def fav_pane(pi):
            p = panes[pi]
            p["fav"] = 1 - p["fav"]
            self.db.execute("UPDATE images SET fav=? WHERE id=?", (p["fav"], p["id"]))
            self.db.commit()
            render_all()

        def trash_pane(pi):
            if self.trash_ids([panes[pi]["id"]]):
                close()

        def close():
            st["closed"] = True
            for k in ("job", "hq", "resize"):
                if st[k]:
                    try:
                        win.after_cancel(st[k])
                    except tk.TclError:
                        pass
            win.destroy()
            self.refresh()

        def on_key(e):
            if e.widget.winfo_class() in ("Spinbox", "Entry"):
                return  # typing in the blink-speed box
            c = e.char
            hp = pane_for(st["hover"])
            if c and c in "012345":
                rate_pane(hp, int(c))
            elif c.lower() == "f":
                fav_pane(hp)
            elif c.lower() == "b":
                toggle_mode()
            elif c == " ":
                flip()
            elif c.lower() == "a":
                toggle_auto()
            elif c.lower() == "s":
                swap()
            elif c.lower() == "l":
                link_var.set(not link_var.get())
                toggle_link()
            elif c.lower() == "z":
                toggle_actual()
            elif c in ("+", "="):
                zoom_by(st["hover"], 1.25)
            elif c in ("-", "_"):
                zoom_by(st["hover"], 1 / 1.25)

        def on_resize(e):
            if not st["ready"]:
                return
            if st["resize"]:
                win.after_cancel(st["resize"])
            st["resize"] = win.after(120, render_all)

        # ---- build the panes
        def button(parent, text, cmd, **kw):
            return flat_button(parent, text, cmd, **kw)

        for slot in range(2):
            frame = tk.Frame(body, bg="black")
            head = tk.Frame(frame, bg="#101010")
            head.pack(side="top", fill="x")
            cap = tk.Label(head, text="", bg="#101010", fg="#dddddd", anchor="w")
            cap.pack(side="left", padx=6, pady=3)
            button(head, "Trash", lambda s=slot: trash_pane(pane_for(s))).pack(side="right", padx=4, pady=2)
            button(head, "♥", lambda s=slot: fav_pane(pane_for(s))).pack(side="right", pady=2)
            canvas = tk.Canvas(frame, bg="black", highlightthickness=0)
            canvas.pack(fill="both", expand=True)
            canvas.bind("<MouseWheel>", on_wheel(slot))
            canvas.bind("<Button-4>", on_wheel(slot))
            canvas.bind("<Button-5>", on_wheel(slot))
            canvas.bind("<ButtonPress-1>", drag_start(slot))
            canvas.bind("<B1-Motion>", drag_move(slot))
            canvas.bind("<Double-Button-1>", lambda e: toggle_actual())
            canvas.bind("<Enter>", lambda e, s=slot: st.__setitem__("hover", s))
            if slot == 0:
                canvas.bind("<Configure>", on_resize)
            frame.grid(row=0, column=slot, sticky="nsew", padx=(0, 1) if slot == 0 else 0)
            body.grid_columnconfigure(slot, weight=1, uniform="pane")
            slots.append({"frame": frame, "cap": cap, "canvas": canvas, "photo": None})

        mode_btn = button(bar, "Blink mode", toggle_mode)
        mode_btn.pack(side="left", padx=(6, 0), pady=5)
        button(bar, "⇄ Swap", swap).pack(side="left", padx=(6, 0), pady=5)
        auto_btn = button(bar, "Auto-blink", toggle_auto)
        auto_btn.pack(side="left", padx=(6, 0), pady=5)
        tk.Label(bar, text="every", bg=BAR, fg="#aaaaaa").pack(side="left", padx=(8, 0))
        tk.Spinbox(bar, values=("0.3", "0.5", "0.8", "1", "1.5", "2", "3"), width=4, textvariable=secs_var,
                   bg="#2b2b2b", fg="#dddddd", buttonbackground="#2b2b2b", relief="flat",
                   insertbackground="#dddddd").pack(side="left", padx=(4, 0))
        tk.Label(bar, text="s", bg=BAR, fg="#aaaaaa").pack(side="left", padx=(2, 0))
        tk.Label(bar, text="|", bg=BAR, fg="#aaaaaa").pack(side="left", padx=(8, 0))
        button(bar, "Fit", fit).pack(side="left", padx=(6, 0), pady=5)
        button(bar, "100%", actual).pack(side="left", padx=(6, 0), pady=5)
        button(bar, "−", lambda: zoom_by(st["hover"], 1 / 1.25)).pack(side="left", padx=(6, 0), pady=5)
        button(bar, "+", lambda: zoom_by(st["hover"], 1.25)).pack(side="left", padx=(6, 0), pady=5)
        tk.Checkbutton(bar, text="Link zoom and pan", variable=link_var, command=toggle_link, bg=BAR,
                       fg="#aaaaaa", selectcolor="#2b2b2b", activebackground=BAR, activeforeground="#ffffff",
                       highlightthickness=0, bd=0).pack(side="left", padx=(10, 0))
        tk.Label(bar, text="0-5 / F rate or favourite the image under the pointer", bg=BAR,
                 fg="#666666").pack(side="right", padx=8)

        win.bind("<Key>", on_key)
        win.bind("<Escape>", lambda e: close())
        win.protocol("WM_DELETE_WINDOW", close)
        win.focus_force()

        def start():
            st["ready"] = True
            for p in panes:
                try:
                    with Image.open(p["path"]) as im:
                        p["img"] = im.convert("RGB")
                    p["bytes"] = os.path.getsize(p["path"])
                except Exception:
                    p["img"] = None
            render_all()

        win.after(80, start)

    # ---------- housekeeping ----------
    def missing_ids(self):
        return [i for i, p in self.db.execute("SELECT id, path FROM images").fetchall()
                if not os.path.exists(p)]

    def remove_entries(self, ids):
        self.db.executemany("DELETE FROM tags WHERE image_id=?", [(i,) for i in ids])
        self.db.executemany("DELETE FROM album_images WHERE image_id=?", [(i,) for i in ids])
        self.db.executemany("DELETE FROM images WHERE id=?", [(i,) for i in ids])
        self.db.commit()

    def cleanup_missing(self):
        total = self.db.execute("SELECT COUNT(*) FROM images").fetchone()[0]
        missing = self.missing_ids()
        if not missing:
            messagebox.showinfo("Clean up", "No missing files found. Everything in the library still exists.")
            return
        warn = ("\n\nWARNING: every file looks missing. Is an external drive disconnected?"
                if len(missing) == total else "")
        if not messagebox.askyesno(
                "Clean up",
                f"{len(missing)} library entries point to files that no longer exist.\n"
                f"Remove them from the library? No image files are touched.{warn}"):
            return
        rp = self.begin_point(f"Remove {len(missing)} missing entries")
        self.remove_entries(missing)
        self.end_point(rp, True)
        self.status.config(text=f"Removed {len(missing)} missing entries")
        self.cache.clear()
        self.refresh()

    def dup_plan(self, mode):
        """Return [(keeper, [extras])] for exact duplicates; each item is (id, path)."""
        groups = {}
        for iid, path, h in self.db.execute(
                "SELECT id, path, hash FROM images WHERE hash IN "
                "(SELECT hash FROM images GROUP BY hash HAVING COUNT(*) > 1) ORDER BY hash, id"):
            if os.path.exists(path):
                groups.setdefault(h, []).append((iid, path))
        plan = []
        for g in groups.values():
            if len(g) < 2:
                continue
            if mode == "short":
                keep = min(g, key=lambda r: (len(r[1]), r[0]))
            elif mode == "oldest":
                keep = min(g, key=lambda r: (os.path.getmtime(r[1]), r[0]))
            else:
                keep = min(g, key=lambda r: r[0])
            plan.append((keep, [r for r in g if r is not keep]))
        return plan

    def delete_dups(self, plan):
        """Move the extra copies to the app trash (undoable from Restore points); tags, favourite
        and rating are merged into the kept copy."""
        done = failed = freed = 0
        rp = self.begin_point(f"Delete {sum(len(o) for _, o in plan)} duplicate files")
        for keep, others in plan:
            for iid, path in others:
                try:
                    size = os.path.getsize(path)
                    self.trash_file(rp, path)
                except OSError:
                    failed += 1
                    continue
                self.db.execute("INSERT OR IGNORE INTO tags SELECT ?, tag FROM tags WHERE image_id=?",
                                (keep[0], iid))
                self.db.execute(
                    "UPDATE images SET fav=MAX(fav, (SELECT fav FROM images WHERE id=?)), "
                    "rating=MAX(rating, (SELECT rating FROM images WHERE id=?)) WHERE id=?",
                    (iid, iid, keep[0]))
                self.db.execute("INSERT OR IGNORE INTO album_images "
                                "SELECT album_id, ? FROM album_images WHERE image_id=?", (keep[0], iid))
                self.db.execute("DELETE FROM album_images WHERE image_id=?", (iid,))
                self.db.execute("DELETE FROM tags WHERE image_id=?", (iid,))
                self.db.execute("DELETE FROM images WHERE id=?", (iid,))
                freed += size
                done += 1
        self.db.commit()
        self.end_point(rp, done > 0)
        return done, failed, freed

    def delete_duplicates_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("Delete duplicates")
        win.geometry("760x600")
        win.transient(self.root)
        self.make_modal(win)
        mode_var = tk.StringVar(value="first")
        ttk.Label(win, text="Which copy do you want to keep?",
                  font=("", 10, "bold")).pack(anchor="w", padx=12, pady=(10, 2))
        for value, text in [("first", "The one added to the library first"),
                            ("short", "The one with the shortest path (often the original)"),
                            ("oldest", "The oldest file (by modified date)")]:
            ttk.Radiobutton(win, text=text, variable=mode_var, value=value,
                            command=lambda: preview()).pack(anchor="w", padx=24)
        ttk.Label(win, text="Preview", font=("", 10, "bold")).pack(anchor="w", padx=12, pady=(10, 2))
        box = tk.Text(win, wrap="none", state="disabled")
        box.pack(fill="both", expand=True, padx=12)
        status = ttk.Label(win, text="")
        status.pack(anchor="w", padx=12, pady=4)

        def preview():
            plan = self.dup_plan(mode_var.get())
            extras = sum(len(x) for _, x in plan)
            size = sum(os.path.getsize(path) for _, x in plan for _, path in x if os.path.exists(path))
            box.config(state="normal")
            box.delete("1.0", "end")
            if not plan:
                box.insert("end", "No duplicate files found.")
            for keep, others in plan[:80]:
                box.insert("end", f"KEEP    {keep[1]}\n")
                for _, path in others:
                    box.insert("end", f"delete  {path}\n")
                box.insert("end", "\n")
            if len(plan) > 80:
                box.insert("end", f"... and {len(plan) - 80} more sets\n")
            box.config(state="disabled")
            status.config(text=f"{extras} extra copies in {len(plan)} sets, about {size / 1048576:.1f} MB")

        def run():
            plan = self.dup_plan(mode_var.get())
            extras = sum(len(x) for _, x in plan)
            if not extras:
                return
            if not messagebox.askyesno(
                    "Delete duplicates",
                    f"Move {extras} extra copies to the app trash?\n"
                    "You can undo this from Restore points. Tags, favourites and ratings are kept on the copy you keep.",
                    parent=win):
                return
            done, failed, freed = self.delete_dups(plan)
            messagebox.showinfo("Delete duplicates",
                                f"Moved {done} files to the trash ({freed / 1048576:.1f} MB).\n"
                                f"Failed: {failed}", parent=win)
            win.destroy()
            self.cache.clear()
            self.refresh()

        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=12, pady=10)
        ttk.Button(btns, text="Move extras to trash", command=run).pack(side="right")
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right", padx=6)
        preview()

    # ---------- bulk rename ----------
    def rename_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("Rename images")
        win.geometry("620x560")
        win.transient(self.root)
        self.make_modal(win)
        scope_var = tk.StringVar(value="selected" if self.selected else "current")
        pat_var = tk.StringVar(value="{date}_{n:03}")
        start_var = tk.StringVar(value="1")

        def heading(text):
            ttk.Label(win, text=text, font=("", 10, "bold")).pack(anchor="w", padx=12, pady=(10, 2))

        heading("Which images?")
        for value, text in [("selected", "Only the selected images"),
                            ("current", "Everything showing now (current search / filter)")]:
            ttk.Radiobutton(win, text=text, variable=scope_var, value=value).pack(anchor="w", padx=24)
        heading("New name pattern")
        ttk.Entry(win, textvariable=pat_var).pack(fill="x", padx=12)
        ttk.Label(win, justify="left", text=(
            "{date} taken date    {type} photo / ai / other    {tag} first tag\n"
            "{name} original name    {n} counter    {n:03} counter padded to 3 digits"
        )).pack(anchor="w", padx=12, pady=4)
        srow = ttk.Frame(win)
        srow.pack(fill="x", padx=12)
        ttk.Label(srow, text="Counter starts at:").pack(side="left")
        ttk.Entry(srow, textvariable=start_var, width=6).pack(side="left", padx=6)
        heading("Preview")
        box = tk.Text(win, height=12, wrap="none", state="disabled")
        box.pack(fill="both", expand=True, padx=12)
        status = ttk.Label(win, text="")
        status.pack(anchor="w", padx=12, pady=4)

        def first_tag(iid):
            t = self.db.execute("SELECT tag FROM tags WHERE image_id=? ORDER BY tag LIMIT 1",
                                (iid,)).fetchone()
            return t[0] if t else ""

        def get_rows():
            if scope_var.get() == "selected":
                ids = list(self.selected)
                if not ids:
                    return []
                return self.db.execute(
                    f"SELECT id, path, taken, kind FROM images WHERE id IN ({','.join('?' * len(ids))})"
                    " ORDER BY taken, path", ids).fetchall()
            w, p = self.where()
            return self.db.execute("SELECT id, path, taken, kind FROM images" + w +
                                   " ORDER BY taken, path", p).fetchall()

        def plan():
            try:
                start = int(start_var.get())
            except ValueError:
                start = 1
            out = []
            for k, r in enumerate(get_rows()):
                src = Path(r[1])
                new = build_name(pat_var.get(), start + k, r[2], r[3], first_tag(r[0]), src.stem)
                out.append((r[0], src, src.with_name(new + src.suffix)))
            return out

        def preview():
            items = plan()
            box.config(state="normal")
            box.delete("1.0", "end")
            if not items:
                box.insert("end", "No images to rename.")
            for _, src, tgt in items[:15]:
                box.insert("end", f"{src.name}  →  {tgt.name}\n")
            if len(items) > 15:
                box.insert("end", f"... and {len(items) - 15} more\n")
            box.config(state="disabled")
            status.config(text=f"{len(items)} files (a name that already exists gets _1, _2 added)")

        def run():
            items = plan()
            if not items:
                return
            if not messagebox.askyesno(
                    "Rename files",
                    f"Rename {len(items)} files on disk?\nThis changes the real filenames.",
                    parent=win):
                return
            rp = self.begin_point(f"Rename {len(items)} files")
            done = missing = failed = 0
            for iid, src, tgt in items:
                if not src.exists():
                    missing += 1
                    continue
                if tgt == src:
                    continue
                try:
                    tgt = unique_path(tgt)
                    src.rename(tgt)
                    self.log_move(rp, "rename", str(src), str(tgt))
                    self.db.execute("UPDATE images SET path=? WHERE id=?", (str(tgt), iid))
                    done += 1
                except (OSError, sqlite3.IntegrityError):
                    failed += 1
            self.db.commit()
            self.end_point(rp, done > 0)
            messagebox.showinfo("Rename finished",
                                f"Renamed {done} files.\nMissing skipped: {missing}\nFailed: {failed}",
                                parent=win)
            win.destroy()
            self.cache.clear()
            self.refresh()

        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=12, pady=10)
        ttk.Button(btns, text="Preview", command=preview).pack(side="left")
        ttk.Button(btns, text="Rename", command=run).pack(side="right")
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right", padx=6)

    # ---------- sort into folders ----------
    def sort_rows(self, scope):
        if scope == "selected":
            ids = list(self.selected)
            if not ids:
                return []
            return self.db.execute(
                f"SELECT id, path, taken, kind FROM images WHERE id IN ({','.join('?' * len(ids))})",
                ids).fetchall()
        w, p = self.where() if scope == "current" else ("", [])
        return self.db.execute("SELECT id, path, taken, kind FROM images" + w, p).fetchall()

    def folder_for(self, row, mode):
        iid, _, taken, kind = row
        y, m = taken[:4], taken[5:7]
        kname = KIND_NAMES.get(kind, "Other")
        if mode == "album":
            ctx = self.side_filter[1] if self.side_filter[0] == "album" else None
            r = None
            if ctx:  # exporting the album being viewed: use it even if the image is in other albums too
                r = self.db.execute("SELECT a.name FROM albums a JOIN album_images ai ON ai.album_id=a.id "
                                    "WHERE a.id=? AND ai.image_id=?", (ctx, iid)).fetchone()
            if not r:
                r = self.db.execute("SELECT a.name FROM albums a JOIN album_images ai ON ai.album_id=a.id "
                                    "WHERE ai.image_id=? ORDER BY a.pos, a.name LIMIT 1", (iid,)).fetchone()
            return Path(safe_name(r[0]) if r else "No album")
        if mode == "y":
            return Path(y)
        if mode == "ym":
            return Path(y) / m
        if mode == "kind":
            return Path(kname)
        if mode == "kind_ym":
            return Path(kname) / y / m
        t = self.db.execute("SELECT tag FROM tags WHERE image_id=? ORDER BY tag LIMIT 1",
                            (iid,)).fetchone()
        return Path(safe_name(t[0]) if t else "Untagged")

    def sort_dialog(self, scope=None, mode=None):
        win = tk.Toplevel(self.root)
        win.title("Sort into folders")
        win.geometry("560x640")
        win.transient(self.root)
        self.make_modal(win)
        scope_var = tk.StringVar(value=scope or ("selected" if self.selected else "current"))
        mode_var = tk.StringVar(value=mode or "ym")
        action_var = tk.StringVar(value="copy")
        dest_var = tk.StringVar()

        def heading(text):
            ttk.Label(win, text=text, font=("", 10, "bold")).pack(anchor="w", padx=12, pady=(10, 2))

        def radios(var, options):
            for value, text in options:
                ttk.Radiobutton(win, text=text, variable=var, value=value).pack(anchor="w", padx=24)

        heading("Which images?")
        radios(scope_var, [("selected", "Only the selected images"),
                           ("current", "Everything showing now (current search / filter)"),
                           ("all", "Whole library")])
        heading("Folder structure")
        radios(mode_var, SORT_MODES)
        heading("Copy or move?")
        radios(action_var, [("copy", "Copy (originals stay where they are)"),
                            ("move", "Move (library is updated to the new locations)")])
        heading("Destination folder")
        drow = ttk.Frame(win)
        drow.pack(fill="x", padx=12)
        ttk.Entry(drow, textvariable=dest_var).pack(side="left", fill="x", expand=True)
        ttk.Button(drow, text="Browse…", command=lambda: dest_var.set(
            filedialog.askdirectory(parent=win, title="Choose destination") or dest_var.get()
        )).pack(side="left", padx=(6, 0))

        heading("Preview")
        box = tk.Text(win, height=10, wrap="none", state="disabled")
        box.pack(fill="both", expand=True, padx=12)
        status = ttk.Label(win, text="")
        status.pack(anchor="w", padx=12, pady=4)

        def preview():
            rows = self.sort_rows(scope_var.get())
            counts = Counter(str(self.folder_for(r, mode_var.get())) for r in rows)
            box.config(state="normal")
            box.delete("1.0", "end")
            if not rows:
                box.insert("end", "No images to sort.")
            for folder, n in sorted(counts.items()):
                box.insert("end", f"{folder}   ({n})\n")
            box.config(state="disabled")
            status.config(text=f"{len(rows)} images → {len(counts)} folders")

        def run():
            dest = dest_var.get().strip()
            if not dest:
                messagebox.showwarning("Sort", "Choose a destination folder first.", parent=win)
                return
            rows = self.sort_rows(scope_var.get())
            if not rows:
                return
            move = action_var.get() == "move"
            if move and not messagebox.askyesno(
                    "Move files", f"Move {len(rows)} files into '{dest}'?", parent=win):
                return
            dest, mode = Path(dest), mode_var.get()
            rp = self.begin_point(f"Move {len(rows)} files into folders") if move else None
            done = missing = failed = 0
            for n, r in enumerate(rows):
                src = Path(r[1])
                if not src.exists():
                    missing += 1
                    continue
                target = dest / self.folder_for(r, mode) / src.name
                if target.exists() and os.path.samefile(src, target):
                    continue
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target = unique_path(target)
                    if move:
                        shutil.move(str(src), str(target))
                        self.log_move(rp, "move", str(src), str(target))
                        self.db.execute("UPDATE images SET path=? WHERE id=?", (str(target), r[0]))
                    else:
                        shutil.copy2(src, target)
                    done += 1
                except (OSError, sqlite3.IntegrityError):
                    failed += 1
                if n % 10 == 0:
                    status.config(text=f"Working… {done} done")
                    win.update_idletasks()
            self.db.commit()
            if move:
                self.end_point(rp, done > 0)
            messagebox.showinfo(
                "Sort finished",
                f"{'Moved' if move else 'Copied'} {done} images.\n"
                f"Missing files skipped: {missing}\nFailed: {failed}", parent=win)
            win.destroy()
            if move:
                self.cache.clear()
                self.refresh()

        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=12, pady=10)
        ttk.Button(btns, text="Preview", command=preview).pack(side="left")
        ttk.Button(btns, text="Sort", command=run).pack(side="right")
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right", padx=6)

    # ---------- duplicates ----------
    def show_duplicates(self):
        sets = self.db.execute(
            "SELECT hash FROM images GROUP BY hash HAVING COUNT(*)>1").fetchall()
        win = tk.Toplevel(self.root)
        win.title("Duplicates")
        win.geometry("700x450")
        text = tk.Text(win, wrap="none")
        text.pack(fill="both", expand=True)
        if not sets:
            text.insert("end", "No exact duplicates found.")
        for n, (h,) in enumerate(sets, 1):
            text.insert("end", f"Set {n}\n")
            for (path,) in self.db.execute("SELECT path FROM images WHERE hash=?", (h,)):
                text.insert("end", f"   {path}\n")
            text.insert("end", "\n")
        text.config(state="disabled")


def run_smoke(root, app, result):
    """`Dewey --smoke`: open the main window and one of every kind of window, then quit. The automatic builds
    run this on each system to prove the program really starts there. Exit code 0 means it all opened.
    It works on a throwaway library, never your real one."""
    import tempfile
    import traceback

    def pump(seconds=0.3):
        end = time.time() + seconds
        while time.time() < end:
            root.update()
            time.sleep(0.02)

    def close_windows():
        for w in list(root.winfo_children()):
            if isinstance(w, tk.Toplevel):
                w.destroy()
        root.update()

    step = "start"
    try:
        tmp = Path(tempfile.mkdtemp(prefix="dewey-images-"))
        for i, size in enumerate(((640, 480), (480, 640), (500, 500)), 1):
            Image.new("RGB", size, (30 * i, 90, 160)).save(tmp / f"smoke{i}.png")
        step = "importing images"
        index_worker([str(tmp)], str(DB_PATH), queue.Queue(), threading.Event())
        app.reset_page()
        pump(0.6)
        ids = [r[0] for r in app.rows]
        assert len(ids) >= 3, f"expected 3 images in the grid, found {len(ids)}"
        step = "dark and light theme"
        app.apply_theme("dark")
        pump(0.2)
        app.apply_theme("light")
        pump(0.2)
        step = "filter bar"
        app.toggle_filters()
        pump(0.2)
        app.toggle_filters()
        step = "selecting"
        app.select_page()
        pump(0.2)
        app.clear_selection()
        for name, opener in (("full-size viewer", lambda: app.open_viewer(ids[0])),
                             ("compare view", lambda: app.open_compare(ids[:2])),
                             ("shortcut list", app.show_shortcuts), ("tag manager", app.tag_dialog),
                             ("export", app.export_dialog), ("restore points", app.restore_dialog),
                             ("watch folders", app.watch_dialog), ("sort into folders", app.sort_dialog),
                             ("rename", app.rename_dialog), ("delete duplicates", app.delete_duplicates_dialog),
                             ("find similar", app.similar_dialog),
                             ("library data", app.library_data_dialog),
                             ("export library data", app.export_library_dialog),
                             ("import library data", app.import_library_dialog),
                             ("relocate folders", app.relocate_dialog)):
            step = name
            opener()
            pump(0.4)
            close_windows()
        print("SMOKE OK", flush=True)
    except Exception:
        print(f"SMOKE FAILED while: {step}", flush=True)
        traceback.print_exc()
        result[0] = 1
    root.after(100, root.destroy)


if __name__ == "__main__":
    try:
        root = TkinterDnD.Tk() if TkinterDnD else tk.Tk()
    except Exception:  # drag-and-drop library present but not usable
        root = tk.Tk()
    try:  # window, taskbar and dialog icon
        if IS_WIN:
            root.iconbitmap(default=str(resource_path("icon.ico")))
        else:
            _icon = tk.PhotoImage(file=str(resource_path("icon.png")))  # Tk reads PNG itself
            root.iconphoto(True, _icon)
            root._icon = _icon  # keep a reference or it vanishes
    except Exception:
        pass
    app = App(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    result = [0]
    if "--smoke" in sys.argv:
        root.after(800, lambda: run_smoke(root, app, result))
    root.mainloop()
    sys.exit(result[0])
