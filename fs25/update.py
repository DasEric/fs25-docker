"""Run the built-in GIANTS updater of FS25 headlessly (console command /update).

The updater is driven through its Win32 controls: winedbg lists every visible
dialog with its texts and buttons, the console shows them, and the forward
button (Update, Next, Install, OK, Finish, ...) is clicked at its screen position.
Screenshots of the virtual display are kept in work/update-screens.
"""

from contextlib import suppress
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import time
import zlib

from common import GAME, PROTON, ROOT, WORK, Failure, product_key, proton, run_proton, stop_wine, terminate, xvfb


GIB = 1024 ** 3
MIB = 1024 ** 2
SCREENS = WORK / "update-screens"
MAX_SCREENS = 100     # newest screenshots kept in work/update-screens
SCAN_EVERY = 10      # seconds between progress reports
HEARTBEAT = 30       # seconds between status lines and screenshots
SETTLE = 60          # quiet seconds after an applied update before the updater is closed
IDLE = 240           # quiet seconds without any update activity: no update was offered
LIMIT = 3 * 3600     # absolute limit for download and installation
CLICK_AGAIN = 30     # seconds before an unchanged dialog is clicked again
MAX_CLICKS = 3       # clicks per unchanged dialog

WS_VISIBLE, WS_DISABLED = 0x10000000, 0x08000000
FORWARD = ("update", "aktualisieren", "jetzt aktualisieren", "herunterladen", "download", "installieren",
           "install", "weiter", "next", "fortfahren", "continue", "akzeptieren", "accept", "ja", "yes",
           "ok", "fertigstellen", "fertig", "finish", "done", "starten", "start", "play", "spielen")
BACKWARD = re.compile(r"abbrech|cancel|nein|\bno\b|später|later|zurück|back|beenden|exit|quit|"
                      r"deinstall|uninstall|repair|reparier|verify|überprüf|option|einstellung|setting", re.I)
AGREE = re.compile(r"akzeptiere|accept|agree|zustimm|einverstanden", re.I)
KEY_HINT = re.compile(r"product ?key|produktschl|serial|serien|activation|aktivier|schlüssel|key", re.I)
LINE = re.compile(r"( *)([0-9a-fA-F]{8,16}) +(.+?) +([0-9a-fA-F]{8}) [0-9a-fA-F]{8,16} [0-9a-fA-F]{8} (.*)")
RECT = re.compile(r"window=(-?\d+),(-?\d+)-(-?\d+),(-?\d+)")


# ---------------------------------------------------------------- dialogs

def winedbg(tag, env, commands):
    with tempfile.NamedTemporaryFile("w", dir=WORK, prefix=".winedbg-", suffix=".txt",
                                     delete=False, encoding="ascii") as script:
        script.write("\n".join(commands) + "\n")
    try:
        result = subprocess.run([str(proton(tag)), "runinprefix", "winedbg", "--file",
                                 "Z:" + script.name.replace("/", "\\")],
                                env=env, capture_output=True, text=True, errors="replace", timeout=60)
        return result.stdout
    finally:
        os.unlink(script.name)


def parse_tree(listing):
    """Visible top-level windows of the `info wnd` tree with their visible descendants."""
    tops, stack = [], []
    for line in listing.splitlines():
        match = LINE.fullmatch(line.rstrip())
        if not match:
            continue
        indent, handle, kind, style, _ = match.groups()
        depth, style = len(indent), int(style, 16)
        while stack and stack[-1][0] >= depth:
            stack.pop()
        visible = bool(style & WS_VISIBLE) and (not stack or stack[-1][1])
        node = {"handle": handle.lower(), "class": kind.strip(), "style": style, "children": [],
                "text": "", "rect": None}
        top = node if depth == 1 else (stack[-1][2] if stack else None)
        if depth == 1 and visible and node["class"] not in ("IME", "Wine IME", "Shell_TrayWnd"):
            tops.append(node)
        elif depth > 1 and visible and top is not None and any(top is item for item in tops):
            top["children"].append(node)
        stack.append((depth, visible, top))
    return tops


def parse_details(output):
    """Window details of `info * wnd` blocks, in command order."""
    blocks = re.split(r"^(?=next=)", output, flags=re.M)[1:]
    result = []
    for block in blocks:
        kind = re.search(r"class='([^']*)'", block)
        text = re.search(r"text='(.*)'\s*$", block, re.M)
        rect = RECT.search(block)
        result.append({"class": kind[1] if kind else "", "text": text[1] if text else "",
                       "rect": tuple(map(int, rect.groups())) if rect else None})
    return result


class Unreadable(Exception):
    pass


def dialogs(tag, env):
    try:
        listing = winedbg(tag, env, ["info wnd"])
        tops = parse_tree(listing)
        for top in tops:
            del top["children"][40:]
        nodes = [node for top in tops for node in [top, *top["children"]]]
        if not nodes:
            if "Window handle" not in listing:
                raise Unreadable("winedbg returned no window list")
            return []
        details = parse_details(winedbg(tag, env, [f"info * wnd 0x{node['handle']}" for node in nodes]))
    except subprocess.TimeoutExpired:
        raise Unreadable("winedbg timed out") from None
    except (OSError, subprocess.SubprocessError) as error:
        raise Unreadable(f"winedbg failed ({type(error).__name__})") from None
    if len(details) != len(nodes) or any(d["class"] != n["class"] for d, n in zip(details, nodes)):
        raise Unreadable("the windows changed while they were read")
    for node, detail in zip(nodes, details):
        node.update(text=detail["text"], rect=detail["rect"])
    return tops


def label(text):
    text = "" if text == "-- Empty --" else text
    return re.sub(r"\s+", " ", text.replace("&", "")).strip()


def describe(top):
    lines = [f"Updater dialog: {clean(label(top['text'])) or top['class']}"]
    for node in top["children"]:
        text = clean(label(node["text"]))
        if not text:
            continue
        if node["class"] == "Button":
            state = " (disabled)" if node["style"] & WS_DISABLED else ""
            lines.append(f"  [{text}]{state}")
        elif node["class"] != "Edit":
            lines.append(f"  {text}")
    return "\n".join(lines)


def button_kind(node):
    return node["style"] & 0xF


def forward_button(top):
    buttons = [node for node in top["children"] if node["class"] == "Button" and node["rect"]
               and not node["style"] & WS_DISABLED and button_kind(node) in (0, 1)]
    best = None
    for node in buttons:
        text = label(node["text"]).lower()
        if not text or BACKWARD.search(text):
            continue
        for rank, word in enumerate(FORWARD):
            if text == word or text.startswith(word + " ") or text.endswith(" " + word):
                if best is None or rank < best[0]:
                    best = (rank, node)
                break
    return best[1] if best else None


def agree_controls(top):
    return [node for node in top["children"] if node["class"] == "Button" and node["rect"]
            and button_kind(node) in (2, 3, 4, 5, 6, 9) and AGREE.search(node["text"])
            and not re.search(r"nicht|not|don't|decline|ablehn", node["text"], re.I)]


def key_field(top):
    texts = " ".join([top["text"], *(node["text"] for node in top["children"])])
    if not KEY_HINT.search(texts):
        return None
    edits = [node for node in top["children"] if node["class"] == "Edit" and node["rect"]
             and not node["style"] & WS_DISABLED]
    return edits[0] if len(edits) == 1 else None


def visible_windows(env):
    """Titles of the visible X windows; cheap and independent of winedbg."""
    try:
        result = subprocess.run(["xdotool", "search", "--onlyvisible", "--name", "."], env=env,
                                capture_output=True, text=True, timeout=10)
        titles = []
        for window in result.stdout.split()[:20]:
            name = subprocess.run(["xdotool", "getwindowname", window], env=env, capture_output=True,
                                  text=True, errors="replace", timeout=10)
            if name.returncode == 0 and name.stdout.strip():
                titles.append(clean(name.stdout.strip()))
        return titles
    except (OSError, subprocess.SubprocessError):
        return []


def center(node):
    left, top, right, bottom = node["rect"]
    return str((left + right) // 2), str((top + bottom) // 2)


def click(env, node):
    subprocess.run(["xdotool", "mousemove", "--sync", *center(node), "click", "1"], env=env,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)


def type_key(env, node, key):
    click(env, node)
    subprocess.run(["xdotool", "key", "--clearmodifiers", "ctrl+a"], env=env,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    subprocess.run(["xdotool", "type", "--clearmodifiers", "--delay", "40", "--file", "-"], env=env,
                   input=key.encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)


# ---------------------------------------------------------------- screenshots

def xwd_to_png(data):
    """Convert a 24/32-bit ZPixmap XWD dump (as written by Xvfb) to PNG bytes."""
    fields = struct.unpack(">25I", data[:100])
    header_size, _, pixmap_format, _, width, height = fields[:6]
    byte_order, bytes_per_line = fields[7], fields[12]
    masks, ncolors = fields[14:17], fields[19]
    # Xvfb stores depth-24 pixels in 4 bytes even when bits_per_pixel says 24.
    if pixmap_format != 2 or bytes_per_line < width * 4 or masks != (0xFF0000, 0xFF00, 0xFF):
        raise ValueError("unsupported XWD layout")
    offset = header_size + 12 * ncolors
    red, green, blue = (2, 1, 0) if byte_order == 0 else (1, 2, 3)
    raw = bytearray()
    for row in range(height):
        line = data[offset + row * bytes_per_line: offset + row * bytes_per_line + width * 4]
        pixels = bytearray(width * 3)
        pixels[0::3], pixels[1::3], pixels[2::3] = line[red::4], line[green::4], line[blue::4]
        raw += b"\x00" + pixels

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b""))


class Screens:
    def __init__(self, env):
        self.env, self.count, self.failed = env, 0, False
        SCREENS.mkdir(parents=True, exist_ok=True)
        for old in SCREENS.glob("*.png"):
            old.unlink()

    def take(self, reason):
        try:
            dump = subprocess.run(["xwd", "-root", "-silent"], env=self.env, capture_output=True,
                                  timeout=30, check=True).stdout
            self.count += 1
            name = re.sub(r"[^A-Za-z0-9]+", "-", reason).strip("-")[:40] or "screen"
            (SCREENS / f"{self.count:04d}-{name}.png").write_bytes(xwd_to_png(dump))
            for old in sorted(SCREENS.glob("*.png"))[:-MAX_SCREENS]:
                old.unlink()
        except (OSError, ValueError, struct.error, subprocess.SubprocessError) as error:
            if not self.failed:
                self.failed = True
                print(f"Screenshot failed ({type(error).__name__}); continuing without screenshots.")


# ---------------------------------------------------------------- progress

def fingerprint():
    state = {}
    for name in ("FarmingSimulator2025.exe", "dedicatedServer.exe"):
        with suppress(OSError):
            info = (GAME / name).stat()
            state[name] = (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return state


def written(roots, since, skip=()):
    """Bytes of regular files created or rewritten since the given wall-clock time.

    ctime is used because installers often restore the original modification time.
    """
    total = 0
    for root in roots:
        for folder, directories, files in os.walk(root):
            directories[:] = [name for name in directories if Path(folder, name) not in skip]
            for name in files:
                with suppress(OSError):
                    info = os.lstat(os.path.join(folder, name))
                    if info.st_ctime >= since and not os.path.islink(os.path.join(folder, name)):
                        total += info.st_size
    return total


def size(value):
    return f"{value / GIB:.2f} GiB" if value >= GIB else f"{value / MIB:.0f} MiB"


def clean(title):
    return "".join(char if char.isprintable() else " " for char in title).strip()[:160]


# ---------------------------------------------------------------- driver

def drive(tag, env, before, key, stop, screens):
    since = time.time()
    began = last_activity = time.monotonic()
    shown, clicks, typed, agreed = {}, {}, set(), set()
    game_bytes = other_bytes = 0
    next_scan = began
    next_beat = began + 15
    unreadable = None
    others = [ROOT, Path("/tmp")]
    skip = {GAME, PROTON / "releases", SCREENS}
    while not stop():
        now = time.monotonic()
        if now - began > LIMIT:
            raise Failure("The FS25 updater did not finish within three hours.")

        try:
            current = dialogs(tag, env)
            unreadable = None
        except Unreadable as error:
            if unreadable != str(error):
                print(f"Could not read the updater dialogs: {error}. Retrying.")
            unreadable, current = str(error), None
        if now >= next_beat:
            next_beat = now + HEARTBEAT
            titles = visible_windows(env)
            print(f"Updater running for {int(now - began)} s; visible windows: "
                  + (", ".join(titles) if titles else "none"))
            screens.take("status")
        for top in current or []:
            handle = top["handle"]
            signature = describe(top)
            if shown.get(handle) != signature:
                shown[handle] = signature
                clicks.pop(handle, None)
                last_activity = now
                print(signature)
                screens.take(label(top["text"]) or top["class"])
            edit = key_field(top)
            if edit is not None and key and handle not in typed:
                type_key(env, edit, key)
                typed.add(handle)
                print("Product key entered in the updater.")
            for box in agree_controls(top):
                if (handle, box["handle"]) not in agreed:
                    click(env, box)
                    agreed.add((handle, box["handle"]))
                    print(f"Selected: {clean(label(box['text']))}")
            button = forward_button(top)
            count, last = clicks.get(handle, (0, -CLICK_AGAIN))
            if button is not None and count < MAX_CLICKS and now - last >= CLICK_AGAIN:
                click(env, button)
                clicks[handle] = (count + 1, now)
                print(f"Clicked: [{clean(label(button['text']))}]")
        if current is not None:
            for handle in set(shown) - {top["handle"] for top in current}:
                del shown[handle]

        if now >= next_scan:
            next_scan = now + SCAN_EVERY
            game_now = written([GAME], since)
            other_now = written(others, since, skip)
            if game_now + other_now - game_bytes - other_bytes >= MIB:
                last_activity = now
                print(f"Update progress: {size(other_now)} downloaded/unpacked, "
                      f"{size(game_now)} of game files written")
            game_bytes, other_bytes = game_now, other_now

        changed = fingerprint() != before or game_bytes >= MIB
        quiet = now - last_activity
        if changed and quiet >= SETTLE:
            return True
        if not changed and quiet >= IDLE:
            return False
        time.sleep(2)
    raise Failure("The update was interrupted.")


def update_game(tag, env, stop=lambda: False, version=None):
    before = fingerprint()
    print(f"Starting the FS25 updater (installed version {version or 'unknown'}). "
          "Dialogs and progress are shown here; do not stop the server while files are written. "
          f"Screenshots: {SCREENS.relative_to(ROOT)}/")
    with xvfb("1280x720x24") as display:
        gui = dict(env, DISPLAY=display)
        screens = Screens(gui)
        launcher = run_proton(tag, GAME / "FarmingSimulator2025.exe", env=gui, cwd=GAME,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            applied = drive(tag, gui, before, product_key(), stop, screens)
        finally:
            screens.take("end")
            terminate(launcher)
            stop_wine(tag, gui)
    if applied:
        print("FS25 updater finished and changed the game files. The new version is shown after the restart.")
    else:
        print("No FS25 update was applied: the game files did not change. "
              f"Check the dialogs above and the screenshots in {SCREENS.relative_to(ROOT)}/.")
    return applied
