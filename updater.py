"""
In-app updater for Clipboard Manager (shared by windows.pyw and mac.py).

How it works
  * GitHub Actions writes build_info.py with the build number before packaging.
  * The app asks GitHub for the latest release (tags look like "build-24").
  * If that number is higher than ours, an "Update" button appears. Clicking it
    downloads the new file, checks it, swaps it in, and reopens the app.

Snippets are never touched: only the .exe / .app itself is replaced.
"""

import hashlib
import json
import os
import queue
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser

import customtkinter as ctk

try:
    from build_info import BUILD          # written by GitHub Actions
except ImportError:
    BUILD = 0                             # running from source: updater is off

REPO = "Mattytee18/Clipboard-2.0"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
DOWNLOAD_PREFIX = f"https://github.com/{REPO}/releases/download/".lower()
RELEASES_PAGE = f"https://github.com/{REPO}/releases/latest"
RECHECK_MS = 6 * 60 * 60 * 1000           # look again every 6 hours
MAC_STAGE_PREFIX = ".ClipboardManagerUpdate-"

ENABLED = bool(BUILD) and getattr(sys, "frozen", False) \
    and sys.platform in ("win32", "darwin")


class UpdateError(Exception):
    """An update problem with a message that is fine to show to the user."""


# ── Network ───────────────────────────────────────────────────────────────────

def ssl_context():
    ctx = ssl.create_default_context()
    try:                                  # packaged Mac apps have no CA list
        import certifi
        ctx.load_verify_locations(certifi.where())
    except ImportError:
        pass
    return ctx


def _open(url, timeout=20):
    req = urllib.request.Request(url, headers={
        "User-Agent": "ClipboardManager-Updater"})
    return urllib.request.urlopen(req, timeout=timeout, context=ssl_context())


def check():
    """Return a dict describing a newer release, or None if we're up to date."""
    with _open(API_URL) as r:
        rel = json.load(r)
    m = re.fullmatch(r"build-(\d+)", rel.get("tag_name", ""))
    if not m or int(m.group(1)) <= BUILD:
        return None
    ext = ".exe" if sys.platform == "win32" else ".zip"
    for a in rel.get("assets", []):
        if (a.get("name", "").lower().endswith(ext)
                and a.get("state") == "uploaded"
                and a.get("browser_download_url", "").lower()
                     .startswith(DOWNLOAD_PREFIX)):
            return {"build": int(m.group(1)), "url": a["browser_download_url"],
                    "size": a.get("size", 0), "digest": a.get("digest") or ""}
    return None                           # release is still uploading


def download(info, dest, progress):
    sha, done = hashlib.sha256(), 0
    with _open(info["url"], timeout=60) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            sha.update(chunk)
            done += len(chunk)
            if info["size"]:
                progress(min(99, done * 100 // info["size"]))
    if info["size"] and done != info["size"]:
        raise UpdateError("The download was cut off. Please try again.")
    if info["digest"].startswith("sha256:") \
            and sha.hexdigest() != info["digest"][7:].lower():
        raise UpdateError("The download was damaged. Please try again.")


# ── Install ───────────────────────────────────────────────────────────────────
# prepare_*() runs in the background and leaves the app untouched.
# The function it returns does the swap, right before the app closes.

_NO_WRITE = ("The app can't be replaced where it is now. Move it to a folder "
             "you own, such as your Desktop, then try again.")


def prepare_windows(info, progress):
    exe = sys.executable
    new = exe + ".new"
    try:
        download(info, new, progress)
    except PermissionError:
        raise UpdateError(_NO_WRITE)
    with open(new, "rb") as f:
        if f.read(2) != b"MZ":
            raise UpdateError("The download wasn't a Windows app.")

    def swap():
        old = f"{exe}.old-{os.getpid()}"
        _retry(os.replace, exe, old)      # Windows lets a running .exe be renamed
        try:
            _retry(os.replace, new, exe)
            # The new copy must unpack itself instead of reusing our temp files.
            env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
            try:
                import ctypes
                ctypes.windll.kernel32.SetDllDirectoryW(None)
            except Exception:
                pass
            subprocess.Popen([exe], env=env, cwd=os.path.dirname(exe),
                             close_fds=True)
        except Exception:
            _retry(os.replace, old, exe)  # put the working version back
            raise
    return swap


def _retry(fn, *args):
    for i in range(10):                   # antivirus may hold a file briefly
        try:
            return fn(*args)
        except PermissionError:
            if i == 9:
                raise
            time.sleep(0.3)


_MAC_SWAP = r'''
pid="$1"; app="$2"; new="$3"; stage="$4"
n=0
while kill -0 "$pid" 2>/dev/null; do
  n=$((n+1)); [ "$n" -gt 150 ] && exit 1
  sleep 0.2
done
if mv "$app" "$stage/previous.app"; then
  if mv "$new" "$app" && open "$app"; then
    rm -rf "$stage"; exit 0
  fi
  rm -rf "$app"
  mv "$stage/previous.app" "$app" || exit 1
fi
open "$app"
rm -rf "$stage"
'''


def mac_app_path():
    # …/Clipboard Manager.app/Contents/MacOS/Clipboard Manager
    return os.path.dirname(os.path.dirname(os.path.dirname(sys.executable)))


def prepare_mac(info, progress):
    app = mac_app_path()
    if not app.endswith(".app"):
        raise UpdateError("Couldn't find the app to update.")
    if "/AppTranslocation/" in app:
        raise UpdateError("Drag Clipboard Manager into your Applications folder, "
                          "open it from there, then try again.")
    try:
        stage = tempfile.mkdtemp(prefix=MAC_STAGE_PREFIX,
                                 dir=os.path.dirname(app))
    except OSError:
        raise UpdateError(_NO_WRITE)
    try:
        zpath = os.path.join(stage, "update.zip")
        download(info, zpath, progress)
        out = os.path.join(stage, "new")
        subprocess.run(["ditto", "-x", "-k", zpath, out], check=True,
                       capture_output=True)
        os.remove(zpath)
        apps = [n for n in os.listdir(out) if n.endswith(".app")]
        new = os.path.join(out, apps[0]) if len(apps) == 1 else ""
        macos = os.path.join(new, "Contents", "MacOS")
        if not new or not any(os.access(os.path.join(macos, n), os.X_OK)
                              for n in os.listdir(macos)):
            raise UpdateError("The download wasn't a Mac app.")
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise

    def swap():
        subprocess.Popen(["/bin/sh", "-c", _MAC_SWAP, "sh",
                          str(os.getpid()), app, new, stage],
                         start_new_session=True, cwd="/",
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    return swap


def clean_leftovers():
    """Delete files left behind by an earlier update."""
    if sys.platform == "win32":
        folder, name = os.path.split(sys.executable)
        for _ in range(5):                # the old copy may still be closing
            left = [n for n in os.listdir(folder)
                    if n == name + ".new" or n.startswith(name + ".old-")]
            for n in left:
                try:
                    os.remove(os.path.join(folder, n))
                except OSError:
                    pass
            if not left:
                return
            time.sleep(2)
    else:
        folder = os.path.dirname(mac_app_path())
        for n in os.listdir(folder):
            p = os.path.join(folder, n)
            # A day old or more, so an update in progress is left alone, and
            # never one that still holds the only copy of the app.
            if n.startswith(MAC_STAGE_PREFIX) \
                    and time.time() - os.path.getmtime(p) > 86400 \
                    and not os.path.exists(os.path.join(p, "previous.app")):
                shutil.rmtree(p, ignore_errors=True)


# ── Interface ─────────────────────────────────────────────────────────────────

class Updater:
    """Adds the update button + "Check for updates" link to the main window."""

    def __init__(self, app, theme, save_settings):
        self.app, self.root, self.t = app, app.root, theme
        self._save = save_settings
        self._q = queue.Queue()           # background threads → window
        self._info = None
        self._busy = False

        self.button = ctk.CTkButton(
            app.header, text="", font=app.f_ui_b, height=34, corner_radius=17,
            fg_color=theme["COL_ACCENT"], hover_color=theme["COL_ACCENT_HOV"],
            text_color="#FFFFFF", text_color_disabled="#FFFFFF",
            command=self._ask)
        self.link = ctk.CTkLabel(
            app.header, font=app.f_micro, text_color=theme["COL_FAINT"],
            text=(f"Version {BUILD}  ·  Check for updates" if ENABLED
                  else "Updates are off in this copy"))
        self.link.pack(side="left", padx=(14, 0), pady=(6, 0))
        if not ENABLED:
            return

        self.link.configure(cursor="hand2")
        self.link.bind("<Button-1>", lambda e: self._start_check(manual=True))
        self._report_last_update()
        self._thread(clean_leftovers)
        self._poll()
        self.root.after(1500, self._auto_check)

    # Background work ---------------------------------------------------------

    def _thread(self, fn, on_done=None, on_error=None):
        def run():
            try:
                res = fn()
                if on_done:
                    self._q.put(lambda: on_done(res))
            except Exception as e:
                err = e
                if on_error:
                    self._q.put(lambda: on_error(err))
        threading.Thread(target=run, daemon=True).start()

    def _poll(self):
        try:
            while True:
                self._q.get_nowait()()
        except queue.Empty:
            pass
        self.root.after(150, self._poll)

    # Checking ----------------------------------------------------------------

    def _auto_check(self):
        self._start_check(manual=False)
        self.root.after(RECHECK_MS, self._auto_check)

    def _start_check(self, manual):
        if self._busy:
            return
        if manual:
            self.app._flash("Checking for updates…")

        def done(info):
            if self._busy:
                return
            if info is None:
                if manual:
                    self.app._flash("✓  You're up to date")
                return
            self._info = info
            self._show_button("⬆  Update available")
            # Ask once per version; after that the button is enough.
            first = self.app._settings.get("update_asked") != info["build"]
            if manual or (first and self.root.grab_current() is None):
                self.app._settings["update_asked"] = info["build"]
                self._save(self.app._settings)
                self._ask()

        def failed(_):
            if manual:                    # offline at launch: stay quiet
                self.app._flash("Couldn't check for updates")
        self._thread(check, done, failed)

    def _show_button(self, text, state="normal"):
        self.button.configure(text=text, state=state)
        if not self.button.winfo_manager():
            self.link.pack_forget()       # the button takes the link's place
            self.button.pack(side="left", padx=(16, 0))

    # Updating ----------------------------------------------------------------

    def _ask(self):
        if self._busy or not self._info:
            return
        if _Dialog(self.app, self.t, "Update available",
                   f"Version {self._info['build']} is ready (you have "
                   f"{BUILD}). The app will close and reopen by itself. "
                   "Your snippets stay as they are.",
                   "Update now", "Later").ok:
            self._update()

    def _update(self):
        self._busy = True
        info = self._info
        self._show_button("Downloading…", "disabled")
        prepare = prepare_windows if sys.platform == "win32" else prepare_mac
        last = [-1]

        def progress(pct):
            if pct != last[0]:
                last[0] = pct
                self._q.put(lambda: self._show_button(
                    f"Downloading {pct}%", "disabled"))
        self._thread(lambda: prepare(info, progress), self._install, self._failed)

    def _install(self, swap):
        self._show_button("Restarting…", "disabled")
        self.root.update_idletasks()
        self.app._settings["update_pending"] = self._info["build"]
        self._save(self.app._settings)
        try:
            swap()
        except Exception as e:
            self.app._settings.pop("update_pending", None)
            self._save(self.app._settings)
            self._failed(e)
            return
        try:
            self.root.destroy()
        finally:
            os._exit(0)

    def _failed(self, err):
        self._busy = False
        self._show_button("⬆  Update available")
        self._offer_page(str(err) if isinstance(err, UpdateError) else
                         "Something went wrong. Check your internet connection "
                         "and try again.")

    def _offer_page(self, msg):
        if _Dialog(self.app, self.t, "The update didn't install",
                   msg + " You can also download it yourself.",
                   "Open download page", "Close").ok:
            webbrowser.open(RELEASES_PAGE)

    def _report_last_update(self):
        pending = self.app._settings.pop("update_pending", None)
        if pending is None:
            return
        self._save(self.app._settings)
        if BUILD >= pending:
            self.root.after(800, lambda: self.app._flash(
                f"✓  Updated to version {BUILD}"))
        else:
            self.root.after(800, lambda: self._offer_page(
                "Your computer didn't let the app replace itself."))


class _Dialog(ctk.CTkToplevel):
    def __init__(self, app, t, title, message, yes, no):
        super().__init__(app.root)
        self.ok = False
        self.title(title)
        self.configure(fg_color=t["COL_BG"])
        self.resizable(False, False)
        self.transient(app.root)
        wrap = ctk.CTkFrame(self, fg_color="transparent")
        wrap.pack(fill="both", expand=True, padx=22, pady=20)
        ctk.CTkLabel(wrap, text=title, font=app.f_h, text_color=t["COL_TEXT"]
                     ).pack(anchor="w", pady=(0, 6))
        ctk.CTkLabel(wrap, text=message, font=app.f_ui, text_color=t["COL_MUTED"],
                     wraplength=340, justify="left").pack(anchor="w", pady=(0, 16))
        row = ctk.CTkFrame(wrap, fg_color="transparent")
        row.pack(fill="x")
        ctk.CTkButton(row, text=yes, command=self._yes, font=app.f_ui_b, height=38,
                      corner_radius=10, fg_color=t["COL_ACCENT"],
                      hover_color=t["COL_ACCENT_HOV"], text_color="#FFFFFF"
                      ).pack(side="right")
        ctk.CTkButton(row, text=no, command=self.destroy, font=app.f_ui, height=38,
                      width=90, corner_radius=10, fg_color=t["COL_PANEL2"],
                      hover_color=t["COL_BORDER"], text_color=t["COL_TEXT"]
                      ).pack(side="right", padx=(0, 10))
        self.bind("<Escape>", lambda e: self.destroy())
        self.after(80, self._safe_grab)
        self.geometry(f"+{app.root.winfo_rootx() + 110}"
                      f"+{app.root.winfo_rooty() + 120}")
        self.wait_window()

    def _safe_grab(self):
        try:
            self.grab_set(); self.focus_force()
        except Exception:
            pass

    def _yes(self):
        self.ok = True
        self.destroy()
