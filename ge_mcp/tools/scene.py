"""Scene-level operations: saving, on-disk backups (and, in future sessions, audits)."""

import re
import shutil
import subprocess
import time
from pathlib import Path

from .. import config
from ..bridge import bridge


def backup_scene(note: str = "", include_data: bool = True) -> str:
    """Timestamped on-disk backup of the open map -- the crash insurance.

    Copies map.i3d, its sibling cache files, and (by default) the maps data/
    folder (DEM, density/weight maps -- everything terrain and foliage paints
    touch) to map_backups/<mod>-<timestamp>[-note]/ next to this package
    (override location with a "backup_dir" key in ge-mcp.config.json).

    Backs up the files as LAST SAVED: run save_scene first to snapshot current
    edits -- the report shows how stale the last save is. Restore = close the
    map in GE, copy the backed-up files over the originals, reopen.
    """
    r = bridge("return getSceneFilename()", timeout=6.0)
    if not r["ok"] or not (r["result"] or "").strip():
        return "[ERROR] could not get the scene filename from the editor.\n" + r["result"]
    scene = Path(r["result"].strip())
    if not scene.is_file():
        return "[ERROR] scene file not found on disk: " + str(scene)

    stale_s = time.time() - scene.stat().st_mtime
    stale = ("%dm%02ds ago" % (stale_s // 60, stale_s % 60)) if stale_s < 3600 \
        else ("%.1fh ago" % (stale_s / 3600))

    files = sorted(scene.parent.glob(scene.name + "*"))       # map.i3d + .cache siblings
    data_dir = scene.parent / "data"
    total = sum(f.stat().st_size for f in files if f.is_file())
    if include_data and data_dir.is_dir():
        total += sum(f.stat().st_size for f in data_dir.rglob("*") if f.is_file())

    root = Path(config.load().get("backup_dir") or (config.CONFIG_PATH.parent / "map_backups"))
    free = shutil.disk_usage(root.parent if not root.exists() else root).free
    if free < total * 1.2:
        return "[ERROR] not enough free space at " + str(root) + \
               " (%.0f MB needed, %.0f MB free)" % (total / 1e6, free / 1e6)

    tag = re.sub(r"[^a-zA-Z0-9_-]+", "-", note.strip())[:40].strip("-")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    mod = scene.parent.parent.name or scene.stem
    dest = root / (mod + "-" + stamp + (("-" + tag) if tag else ""))
    dest.mkdir(parents=True, exist_ok=False)

    n = 0
    for f in files:
        if f.is_file():
            shutil.copy2(f, dest / f.name)
            n += 1
    if include_data and data_dir.is_dir():
        shutil.copytree(data_dir, dest / "data")
        n += sum(1 for f in data_dir.rglob("*") if f.is_file())

    return ("BACKED UP " + str(n) + " file(s), %.0f MB -> " % (total / 1e6) + str(dest)
            + "\nsnapshot of the last save (" + stale + ")"
            + (" -- run save_scene first if you meant to include unsaved edits" if stale_s > 120 else "")
            + "\nrestore: close the map in GE, copy these files back over "
            + str(scene.parent) + ", reopen.")


def _norm_path(p: str) -> str:
    return str(p).replace("\\", "/").strip().lower()


def _editor_windows():
    """Visible top-level windows whose title starts with 'GIANTS Editor'."""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    found = []
    proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                if buf.value.startswith("GIANTS Editor"):
                    found.append((hwnd, buf.value))
        return True

    user32.EnumWindows(proc_t(cb), 0)
    return found


def _menu_save_id(hwnd):
    """Command id of the editor's File > Save menu item, or None."""
    import ctypes
    user32 = ctypes.windll.user32
    user32.GetMenu.restype = ctypes.c_void_p
    user32.GetSubMenu.restype = ctypes.c_void_p
    MF_BYPOSITION = 0x400
    bar = user32.GetMenu(hwnd)
    if not bar:
        return None
    for top in range(max(0, user32.GetMenuItemCount(ctypes.c_void_p(bar)))):
        sub = user32.GetSubMenu(ctypes.c_void_p(bar), top)
        if not sub:
            continue
        for i in range(max(0, user32.GetMenuItemCount(ctypes.c_void_p(sub)))):
            buf = ctypes.create_unicode_buffer(256)
            user32.GetMenuStringW(ctypes.c_void_p(sub), i, buf, 256, MF_BYPOSITION)
            label = buf.value.split("\t", 1)[0].replace("&", "").strip().lower()
            if label == "save":
                item = user32.GetMenuItemID(ctypes.c_void_p(sub), i)
                if item not in (0, 0xFFFFFFFF, -1):
                    return item
    return None


def _post_file_save(scene: str):
    """Post File > Save to the editor window that has `scene` open.

    -> (True, window title) or (False, reason). Works whatever has keyboard
    focus in the editor and does not bring the window to the front."""
    import ctypes
    wins = _editor_windows()
    if not wins:
        return False, "no visible GIANTS Editor window"
    want = _norm_path(scene)
    match = [w for w in wins if want and want in _norm_path(w[1])]
    if not match and len(wins) == 1:
        match = wins
    if len(match) != 1:
        return False, ("%d GIANTS Editor windows and none (or several) show the open map "
                       "in its title" % len(wins))
    hwnd, title = match[0]
    item = _menu_save_id(hwnd)
    if item is None:
        return False, "no File > Save item found in the editor's menu bar"
    WM_COMMAND = 0x0111
    if not ctypes.windll.user32.PostMessageW(hwnd, WM_COMMAND, item, 0):
        return False, "PostMessage failed"
    return True, title


def _xml_problem(path: str):
    """None if the saved file is well-formed XML, else 'line N: error  <line text>'.

    GIANTS Editor 10 writes string user attributes without escaping them, even
    ones it loaded correctly escaped: a value holding ", & or < (JSON from other
    tools, e.g. Lush's editor* attributes) gives an i3d that neither the editor
    nor the game can load ("error while loading i3d")."""
    import xml.parsers.expat
    p = Path(path)
    if not p.is_file() or p.suffix.lower() != ".i3d":
        return None
    parser = xml.parsers.expat.ParserCreate()
    try:
        with open(p, "rb") as f:
            parser.ParseFile(f)
    except xml.parsers.expat.ExpatError as e:
        text = ""
        try:
            with open(p, "rb") as f:
                for i, ln in enumerate(f, 1):
                    if i == e.lineno:
                        text = ln.decode("iso-8859-1", "replace").strip()[:160]
                        break
        except OSError:
            pass
        return "line %d: %s  %s" % (e.lineno, xml.parsers.expat.ErrorString(e.code), text)
    except OSError:
        return None
    return None


def save_scene(timeout_s: int = 45) -> str:
    """Save the scene with the editor's own File > Save command, then wait for
    the editor's ON_SAVE event to confirm the save actually happened.

    The command is posted to the editor window that has the map open, so it
    works whatever has keyboard focus (Ctrl+S typed into the console input box
    does nothing) and doesn't bring the editor to the front. If that window or
    its menu can't be found, it falls back to focusing the editor and sending
    Ctrl+S. If no SAVE event arrives (e.g. a modal dialog was open), it says
    so -- verify manually in that case. Then it checks the saved i3d is valid
    XML: the editor writes string user attributes without escaping them, so a
    value holding \", & or < (JSON from other tools) gives a file nothing can
    load, and the result says which line. Use after any committed paint/terrain
    work (crash = unsaved work lost)."""
    r = bridge("return tostring(__geMcpSeq or 0) .. '\\t' .. tostring(getSceneFilename() or '')",
               timeout=6.0)
    if not r["ok"]:
        return "Bridge not answering; cannot verify a save. " + r["result"]
    seq_s, _, scene = (r["result"] or "0").partition("\t")
    try:
        seq0 = int(seq_s.strip())
    except ValueError:
        seq0 = 0
    try:
        posted, how = _post_file_save(scene.strip())
    except Exception as exc:                  # ctypes trouble: use the fallback
        posted, how = False, "menu lookup failed: " + str(exc)
    if posted:
        method = "File > Save"
    else:
        ps = ("$ws = New-Object -ComObject WScript.Shell; "
              "if (-not $ws.AppActivate('GIANTS Editor')) { Write-Output 'NOACTIVATE'; exit 1 }; "
              "Start-Sleep -Milliseconds 400; $ws.SendKeys('^s'); Write-Output 'SENT'")
        try:
            proc = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                                  capture_output=True, text=True, timeout=15)
        except Exception as exc:
            return "[ERROR] could not send Ctrl+S (" + how + "): " + str(exc)
        if "NOACTIVATE" in (proc.stdout or ""):
            return "[ERROR] could not focus a 'GIANTS Editor' window (is it running?)"
        method = "Ctrl+S (" + how + ")"
    poll = ("local b = __geMcpEvents or {} "
            "for i = #b, 1, -1 do local e = b[i] "
            "if e.seq > " + str(seq0) + " and e.kind == 'SAVE' then "
            "return e.seq .. '\\t' .. tostring(e.detail or '') end end return ''")
    deadline = time.time() + max(5, timeout_s)
    while time.time() < deadline:
        time.sleep(0.6)
        r2 = bridge(poll, timeout=8.0)
        if r2["ok"] and (r2["result"] or "").strip():
            detail = r2["result"].split("\t", 1)
            saved = (detail[1] if len(detail) > 1 else "").strip() or scene.strip()
            out = "SAVED via " + method + " (ON_SAVE event confirmed): " + saved
            problem = _xml_problem(saved)
            if problem:
                out += ("\nWARNING: the saved file is not valid XML, so neither GIANTS Editor nor "
                        "the game can load it (" + problem + "). The editor writes string user "
                        "attributes without escaping them: a value holding \", & or < (JSON from "
                        "other tools, e.g. Lush's editor* attributes) breaks the file. Escape those "
                        "characters in the value (&quot; &amp; &lt;) before the file is opened "
                        "again, or restore a backup.")
            return out
    return (method + " was sent but NO SAVE event arrived within " + str(timeout_s) + "s. "
            "A dialog may have been open or the save is still running -- check the editor.")


TOOLS = [save_scene, backup_scene]


def register(mcp):
    for fn in TOOLS:
        mcp.tool()(fn)
