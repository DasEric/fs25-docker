"""Run the built-in GIANTS updater of FS25 headlessly (console command /update)."""

from contextlib import suppress
import mmap
import os
import re
import subprocess
import time

from common import GAME, Failure, compat, product_key, run_proton, stop_wine, terminate, xvfb


GIB = 1024 ** 3
MIB = 1024 ** 2
# The GIANTS key prompt uses the bare executable name as its title (see dlc.py and activate()).
KEY_DIALOG = re.compile(r"FarmingSimulator2025(\s+v[0-9.]+)?|.*(Product ?Key|Produktschl).*", re.I)
SCAN_EVERY = 10      # seconds between progress scans of the game and prefix files
SETTLE = 45          # quiet seconds after an applied update before the updater is closed
IDLE = 180           # quiet seconds without any update activity: no update was offered
LIMIT = 3 * 3600     # absolute limit for download and installation
PRESS_DELAY = 4      # a dialog must be visible this long before it is confirmed
PRESS_AGAIN = 20     # seconds before an unchanged dialog is confirmed again
MAX_PRESSES = 8      # confirmations per dialog window
BUSY = 15            # no confirmation while files were written in the last seconds


def file_version(path):
    """Read the FileVersion from the PE VS_FIXEDFILEINFO block."""
    try:
        with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
            offset = data.find(b"\xbd\x04\xef\xfe")
            if offset < 0 or offset + 16 > len(data):
                return None
            high = int.from_bytes(data[offset + 8:offset + 12], "little")
            low = int.from_bytes(data[offset + 12:offset + 16], "little")
            return f"{high >> 16}.{high & 0xFFFF}.{low >> 16}.{low & 0xFFFF}"
    except (OSError, ValueError):
        return None


def fingerprint():
    state = {}
    for name in ("FarmingSimulator2025.exe", "dedicatedServer.exe"):
        path = GAME / name
        with suppress(OSError):
            info = path.stat()
            state[name] = (file_version(path), info.st_size, info.st_mtime_ns)
    return state


def describe(state):
    entry = state.get("FarmingSimulator2025.exe")
    return (entry and entry[0]) or "unknown"


def written(roots, since):
    """Bytes of regular files created or rewritten since the given wall-clock time.

    ctime is used because installers often restore the original modification time.
    """
    total = 0
    for root in roots:
        for folder, _, files in os.walk(root):
            for name in files:
                with suppress(OSError):
                    info = os.lstat(os.path.join(folder, name))
                    if info.st_ctime >= since and not os.path.islink(os.path.join(folder, name)):
                        total += info.st_size
    return total


def clean(title):
    return "".join(char if char.isprintable() else " " for char in title).strip()[:120]


def visible_windows(env):
    result = subprocess.run(["xdotool", "search", "--onlyvisible", "--name", "."], env=env,
                            capture_output=True, text=True, timeout=10)
    windows = {}
    for window in result.stdout.split():
        if not window.isdigit():
            continue
        name = subprocess.run(["xdotool", "getwindowname", window], env=env, capture_output=True,
                              text=True, errors="replace", timeout=10)
        if name.returncode == 0 and name.stdout.strip():
            windows[window] = name.stdout.strip()
    return windows


def xdo(env, *args, data=None):
    subprocess.run(["xdotool", *args], env=env, input=data, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=15)


def drive(env, roots, before, key, stop):
    """Confirm the updater dialogs until the update is applied or nothing happens."""
    since = time.time()
    began = last_activity = last_write = time.monotonic()
    seen, dialogs = set(), {}
    game_bytes = other_bytes = 0
    next_scan = began
    while not stop():
        now = time.monotonic()
        if now - began > LIMIT:
            raise Failure("The FS25 updater did not finish within three hours.")

        windows = visible_windows(env)
        for window, title in windows.items():
            if (window, title) not in seen:
                seen.add((window, title))
                print(f"Updater window: {clean(title)}")
                last_activity = now
                dialogs[window] = {"title": title, "since": now, "presses": 0, "next": 0.0, "typed": False}
            dialog = dialogs[window]
            if dialog["title"] != title:
                dialog.update(title=title, since=now, presses=0, next=0.0)
            if now - dialog["since"] < PRESS_DELAY or now - last_write < BUSY:
                continue
            if KEY_DIALOG.fullmatch(title) and key and not dialog["typed"]:
                xdo(env, "windowfocus", "--sync", window)
                xdo(env, "key", "--clearmodifiers", "ctrl+a")
                xdo(env, "type", "--clearmodifiers", "--delay", "40", "--file", "-", data=key.encode())
                xdo(env, "key", "--clearmodifiers", "Return")
                dialog.update(typed=True, presses=dialog["presses"] + 1, next=now + PRESS_AGAIN)
                print("Product key entered in the updater.")
            elif dialog["presses"] < MAX_PRESSES and now >= dialog["next"]:
                xdo(env, "windowfocus", "--sync", window)
                xdo(env, "key", "--clearmodifiers", "Return")
                dialog.update(presses=dialog["presses"] + 1, next=now + PRESS_AGAIN)
                print(f"Confirmed: {clean(title)}")
        for window in set(dialogs) - set(windows):
            del dialogs[window]

        if now >= next_scan:
            next_scan = now + SCAN_EVERY
            game_now, other_now = written(roots[:1], since), written(roots[1:], since)
            if game_now + other_now - game_bytes - other_bytes >= MIB:
                last_activity = last_write = now
                print(f"Update progress: {other_now / GIB:.2f} GiB downloaded/unpacked, "
                      f"{game_now / GIB:.2f} GiB of game files written")
            game_bytes, other_bytes = game_now, other_now

        changed = fingerprint() != before or game_bytes >= MIB
        quiet = now - last_activity
        if changed and quiet >= SETTLE:
            return True
        if not changed and quiet >= IDLE:
            return False
        time.sleep(2)
    raise Failure("The update was interrupted.")


def update_game(tag, env, stop=lambda: False):
    before = fingerprint()
    print(f"Starting the FS25 updater (installed version {describe(before)}). "
          "Progress is shown here; do not stop the server while files are written.")
    roots = [GAME, compat(tag) / "pfx" / "drive_c"]
    with xvfb("1280x720x24") as display:
        gui = dict(env, DISPLAY=display)
        launcher = run_proton(tag, GAME / "FarmingSimulator2025.exe", env=gui, cwd=GAME,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            applied = drive(gui, roots, before, product_key(), stop)
        finally:
            terminate(launcher)
            stop_wine(tag, gui)
    after = fingerprint()
    if not applied:
        print(f"No FS25 update was offered or applied; the installed version is {describe(after)}.")
    else:
        print(f"FS25 update finished: {describe(before)} -> {describe(after)}.")
    return applied
