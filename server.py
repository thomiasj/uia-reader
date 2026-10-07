"""
uia-reader: an MCP server that reads Windows UI Automation trees instead of screenshots.

Why this exists: reading a native app's on-screen state via a screenshot requires a
vision model to infer text/labels/state from pixels -- slow, imprecise, and expensive.
Windows already tracks the real structured state of every window (control types, names,
text content, enabled/focused/checked state) via the UI Automation API. This server
exposes that directly as text, the same way a browser's accessibility tree beats
screenshotting a browser tab.

Meaningful-node filtering: pure layout containers (Pane/Group/Custom/etc. with no name)
are still traversed but not printed, so the output reflects real content structure
instead of the deep wrapper-div-style nesting these apps often have. Indentation tracks
printed depth, not raw tree depth, so filtered-out wrappers don't produce misleading
indentation.
"""

import json
import os
import re
import subprocess
import sys
import time
import unicodedata

# Windows console codepages (e.g. cp1252) can't encode characters some apps put in
# window titles (zero-width spaces, emoji, etc.) -- force UTF-8 so a stray character
# can't crash the server mid-response.
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from pywinauto import Desktop
from pywinauto import uia_defines as uia_defs
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("uia-reader")

# Control types worth printing on their own -- containers get traversed but not shown
# unless they have a name (e.g. a named region) or landmark role.
MEANINGFUL_TYPES = {
    "Button", "Text", "Edit", "MenuBar", "MenuItem", "ToolBar", "StatusBar",
    "CheckBox", "RadioButton", "ComboBox", "List", "ListItem", "Tab", "TabItem",
    "Hyperlink", "Image", "Slider", "ProgressBar", "Tree", "TreeItem", "Header",
    "HeaderItem", "Table", "DataGrid", "DataItem", "Document", "Calendar",
}

# Raised from 3000 -- real-world use found the default was silently insufficient for
# Chromium-based browser windows, where the toolbar/tab-strip subtree alone can contain
# thousands of nodes, exhausting the budget (traversal is depth-first) before ever
# reaching actual page content as a later sibling. This is a real budget increase, not
# just cosmetic -- see the max_depth fix below for the other half of this bug.
MAX_NODES = 8000


# For these control types, the accessible *name* is just a label ("Text editor") --
# the actual content lives in the control's value/text, which name never carries.
# Discovered 2026-08-24: a Notepad Document control's typed content was invisible to
# read_window until this was added, even though click/type actions worked correctly --
# the read and write paths were checking two different properties.
VALUE_BEARING_TYPES = {"Edit", "Document", "ComboBox"}


def _norm(s):
    """Collapse a control name to exactly the form the read tools print.

    Every tool here tells the caller to copy the name it displayed. That only holds if
    display and matching agree. They didn't: _dump printed names with newlines turned into
    spaces, while _find_elements matched the raw name -- so a control whose name wraps was
    shown one way and matchable only another, and an exact-match click on the printed name
    failed with "No element found". Found 2026-09-11 against Deskflow, whose radio button is
    really "Use this computer's keyboard and mouse\n(make this computer the server)". The
    tool was lying about its own output. Both paths now go through this.
    """
    return re.sub(r"\s+", " ", (s or "").replace("\n", " ")).strip()


# Ordinary window chrome. A tree containing nothing but these describes a window whose
# real content is not exposed to UI Automation -- which is NOT the same as an empty
# window, and reads identically to one. Reported 2026-09-11 from real use: ShareMouse's
# Monitor Manager returned only [Window]/[MenuBar]/Minimize/Maximize/Close while showing
# a full drag-and-drop display arrangement, and find_in_window returned "no matches" for
# navigation items plainly visible on screen. An absent signal read as a negative finding
# is the most expensive mistake this tool can cause, so it now says so out loud.
_CHROME_TYPES = {"Window", "TitleBar", "MenuBar"}
_CHROME_NAMES = {"minimize", "maximize", "close", "restore", "system", "application"}
_LINE_RE = re.compile(r"^\s*\[([A-Za-z]+)\]\s*(.*)$")

# Below this many non-chrome controls, a visually substantial window is almost certainly
# custom-drawn rather than genuinely empty.
SPARSE_CONTENT_THRESHOLD = 2
# Smaller than roughly 200x200 and a window can legitimately hold almost nothing.
SPARSE_MIN_AREA = 40000


def _content_node_count(lines):
    """Count emitted nodes that aren't ordinary window chrome."""
    n = 0
    for line in lines:
        m = _LINE_RE.match(line)
        if not m:
            continue
        ctrl_type, label = m.group(1), m.group(2).strip()
        if ctrl_type in _CHROME_TYPES:
            continue
        if label.lower() in _CHROME_NAMES:
            continue
        n += 1
    return n


def _sparse_tree_note(win, lines):
    """Flag a window that is visually substantial but exposes essentially nothing."""
    content = _content_node_count(lines)
    if content > SPARSE_CONTENT_THRESHOLD:
        return ""
    try:
        rect = win.rectangle()
        width, height = rect.width(), rect.height()
    except Exception:
        return ""
    if width * height < SPARSE_MIN_AREA:
        return ""
    return (
        f"\n\n[uia-reader note] This window is {width}x{height} but exposed only "
        f"{content} control(s) beyond window chrome. Read that as \"not exposed to UI "
        "Automation\", NOT as \"the window is empty\" -- the read succeeded and found "
        "nothing to report. Custom-drawn/owner-drawn surfaces (canvases, diagram and "
        "arrangement views, some custom navigation lists) are painted as pixels with no "
        "UIA representation at all. Fall back to a screenshot, plus zoom for detail, for "
        "this window. Note one window can mix both: standard controls elsewhere in it may "
        "still read perfectly, so a sparse result here doesn't condemn the whole app.\n"
        "Before concluding that, though, READ IT ONCE MORE. A window that normally exposes "
        "a full tree was observed collapsing to a single node exactly once in testing "
        "(2026-09-11, not reproducible across four further attempts) -- so a transient "
        "sparse read is possible, presumably mid-repaint or while the app is busy. A "
        "second read costs nothing and separates \"never exposed\" from \"not ready yet\"."
    )


def _dump(elem, printed_depth, lines, counter, max_depth):
    if counter[0] >= MAX_NODES:
        return
    counter[0] += 1

    try:
        info = elem.element_info
        name = _norm(info.name)
        ctrl_type = info.control_type
    except Exception as e:
        lines.append("  " * printed_depth + f"<error reading element: {e}>")
        return

    value = ""
    if ctrl_type in VALUE_BEARING_TYPES:
        try:
            value = _norm(elem.window_text())
        except Exception:
            pass

    is_meaningful = bool(name) or bool(value) or ctrl_type in MEANINGFUL_TYPES
    if is_meaningful:
        display_name = name[:300] if name else ""
        if value and value != name:
            display_name = f'{display_name}: "{value[:300]}"' if display_name else f'"{value[:300]}"'
        lines.append("  " * printed_depth + f"[{ctrl_type}] {display_name}")
        next_depth = printed_depth + 1
    else:
        next_depth = printed_depth

    # Cutoff is on STRUCTURAL (printed) depth, not raw tree depth -- matches what the
    # indentation in the output actually represents, and stops deep unnamed-wrapper
    # nesting (common in Chromium's internal tree) from burning through max_depth
    # before reaching any real content.
    if next_depth > max_depth:
        lines.append("  " * next_depth + f"... (truncated, max_depth={max_depth} hit)")
        return

    try:
        for child in elem.children():
            _dump(child, next_depth, lines, counter, max_depth)
            if counter[0] >= MAX_NODES:
                lines.append("  " * next_depth + "... (truncated, MAX_NODES hit)")
                return
    except Exception:
        pass


@mcp.tool()
def list_windows(only_visible: bool = True) -> str:
    """List top-level windows currently on screen, with title and control class.

    Use this first to find the exact window title to pass to read_window(). Titles
    are matched by case-insensitive substring, so any distinctive fragment works --
    no need to worry about a leading "*" or other unsaved-changes indicator.
    """
    desktop = Desktop(backend="uia")
    lines = []
    for w in desktop.windows():
        try:
            if only_visible and not w.is_visible():
                continue
            title = w.window_text().strip()
            if not title:
                continue
            lines.append(f"'{title}' | class={w.friendly_class_name()}")
        except Exception:
            continue
    return "\n".join(lines) if lines else "(no visible titled windows found)"


@mcp.tool()
def read_window(title: str, max_depth: int = 40) -> str:
    """Read a window's actual content as structured text via UI Automation.

    `title` matches anywhere in the window title, case-insensitively -- pass any
    distinctive fragment shown by list_windows. Returns each meaningful control's type
    and text/name, indented by structural depth -- this is the real rendered content
    (message text, button labels, live status), not an
    image. Use this instead of a screenshot whenever you need to know what a window
    actually says or what state its controls are in.

    Chromium-based browser windows nest real page content much deeper than native app
    windows typically do (their own toolbar/tab-strip chrome alone can be dozens of
    levels deep) -- the default here (40) was raised specifically for that; if a browser
    window's dump looks like it's missing content, try an even higher value before
    assuming the content isn't there.
    """
    win, err = _locate_window(title)
    if win is None:
        return err

    lines = []
    counter = [0]
    _dump(win, 0, lines, counter, max_depth)
    result = "\n".join(lines) if lines else "Window found but no readable content (may be empty or unsupported)."
    return result + _sparse_tree_note(win, lines) + _browser_warning(win.window_text())


def _find_elements(elem, name, control_type, exact_match, results, counter=None, seen=None):
    # counter has no depth/max_depth cap deliberately -- a match could legitimately be
    # very deep (e.g. inside a browser page), and unlike _dump this doesn't need to
    # bound *output size*, just total work. MAX_NODES alone (no depth cutoff) is the
    # right guard here.
    #
    # `seen` holds UIA runtime ids already visited. Without a depth cap, a tree that loops
    # back on itself (Chromium's can, transiently) would reach the same control again and
    # again until MAX_NODES. Real use hit "39 elements matched" on 2026-09-13 for a button
    # find_in_window showed exactly once; not reproducible at rest, so this guards the
    # plausible cause and the listing below shows ids so a repeat would be diagnosable.
    if counter is None:
        counter = [0]
    if seen is None:
        seen = set()
    if counter[0] >= MAX_NODES:
        return
    counter[0] += 1

    try:
        info = elem.element_info
        elem_name = _norm(info.name)
        elem_type = info.control_type
        rid = tuple(info.runtime_id or ())
    except Exception:
        return
    if rid:
        if rid in seen:
            return
        seen.add(rid)

    name_ok = True
    if name is not None:
        # Normalise the needle too -- a caller copying a wrapped name out of read_window
        # pastes the displayed (space-joined) form, and that must match.
        wanted = _norm(name)
        name_ok = (elem_name == wanted) if exact_match else (wanted.lower() in elem_name.lower())
    type_ok = control_type is None or elem_type == control_type

    if name_ok and type_ok and (name is not None or control_type is not None):
        results.append(elem)

    try:
        for child in elem.children():
            _find_elements(child, name, control_type, exact_match, results, counter, seen)
            if counter[0] >= MAX_NODES:
                return
    except Exception:
        pass


BROWSER_MARKERS = ("microsoft edge", "google chrome", "mozilla firefox")


def _browser_warning(win_title):
    """Flag a real, confirmed limitation: UIA reflects whichever tab is CURRENTLY
    ACTIVE in a browser window, with no way to target a specific background tab.
    Reproduced live 2026-08-30 (open tab A, background it, open+activate tab B in the
    same window -- the window's title and UIA content immediately follow tab B, not A)
    after this was hit in real use trying to verify a background tab's state.

    Not a bug in this server to "fix" -- it's an accurate reflection of what's actually
    on screen, same as a screenshot would show. The real fix is routing browser-tab
    reads to the dedicated browser tools (read_page/get_page_text, DevTools Protocol
    -based) instead, which don't depend on which tab happens to be visually active.
    """
    t = (win_title or "").lower().replace("​", "")
    if any(m in t for m in BROWSER_MARKERS):
        return (
            "\n\n[uia-reader note] This window is a browser. UI Automation reflects "
            "whichever tab is CURRENTLY ACTIVE/visible in this window -- there is no "
            "way to target a specific background tab, and what's shown here silently "
            "becomes the wrong tab's content the moment a different tab is active, "
            "with no error raised. For reading browser tab content, prefer the "
            "dedicated browser tools (e.g. read_page/get_page_text) instead -- they "
            "read via the browser's own APIs and work correctly regardless of which "
            "tab is visually active. Reproduced live 2026-08-30."
        )
    return ""


def _element_browser_warning(elem):
    try:
        return _browser_warning(elem.top_level_parent().window_text())
    except Exception:
        return ""


def _title_key(s):
    # Edge hides a U+200B in its window titles; format characters (category Cf) never match
    # what a caller types, so they're dropped along with case and repeated whitespace.
    return _norm("".join(ch for ch in (s or "") if unicodedata.category(ch) != "Cf")).lower()


def _locate_window(title):
    """Find exactly one top-level window by title. Returns (window, None) or (None, reason).

    An exact title wins. Otherwise a single substring match is used -- substring, not prefix,
    because titles gain leading indicators (Notepad's unsaved "*"). Several matches are
    listed, never guessed: this used to return the first substring match in z-order, so
    "MyGame" picked a chat window titled "MyGame research summary" over the game window
    titled exactly "MyGame" (found in real use). For read tools that silently reads
    the wrong window; for click/type it could act in one.
    """
    needle = _title_key(title)
    exact, partial = [], []
    for w in Desktop(backend="uia").windows():
        try:
            text = w.window_text()
        except Exception:
            continue
        key = _title_key(text)
        if key == needle:
            exact.append((w, text))
        elif needle in key:
            partial.append((w, text))
    pool = exact or partial
    if len(pool) == 1:
        return pool[0][0], None
    if not pool:
        return None, f"No window found matching title: {title!r}"
    listing = "\n".join(f"  - {_norm(t) or '(untitled)'}" for _, t in pool[:15])
    how = "have exactly that title" if exact else "contain that title"
    return None, (f"{len(pool)} windows {how} ({title!r}), so none was picked. Pass more of the "
                  f"title so it matches one:\n{listing}")


def _resolve_target(title, name, control_type, exact_match, index):
    """Shared lookup/disambiguation logic for click_element and type_into_element.

    Returns (element, None) on a clean unique match, or (None, error_message) --
    including the deliberate "ambiguous, here are your options" case, which is a
    result, not a failure.
    """
    win, err = _locate_window(title)
    if win is None:
        return None, err

    matches = []
    _find_elements(win, name, control_type, exact_match, matches)

    if not matches:
        return None, (
            f"No element found with name={name!r} control_type={control_type!r} "
            f"in window {title!r}. Try read_window() or find_in_window() first to "
            f"confirm the exact visible name."
        )

    if index is not None:
        if index < 0 or index >= len(matches):
            return None, f"index {index} out of range -- only {len(matches)} match(es) found."
        return matches[index], None

    if len(matches) > 1:
        def where(m):
            # Id and position tell "several different controls" apart from "one control
            # reached several ways" -- the names alone can be byte-identical either way.
            try:
                r = m.element_info.rectangle
                return f" id={'.'.join(map(str, m.element_info.runtime_id or ()))} at ({r.left},{r.top})"
            except Exception:
                return ""
        listing = "\n".join(
            f"  [{i}] {m.element_info.control_type} '{m.element_info.name}'{where(m)}"
            for i, m in enumerate(matches)
        )
        return None, (
            f"{len(matches)} elements matched name={name!r} -- nothing was clicked/typed "
            f"into, to avoid guessing wrong. Re-call with `index` set:\n{listing}"
        )

    return matches[0], None


# --- labelled ghost cursor ---------------------------------------------------------------

# Optional per-machine label map, kept OUT of the code on purpose: callers.json beside this
# file maps working-folder names to the short names their windows are titled with (and
# optional marker colours). It is private configuration -- a list of someone's projects --
# so it is gitignored in the public repo. Without it, the label is the folder name itself.
def _load_callers():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "callers.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return {k.lower(): v for k, v in (data.get("folders") or {}).items()}
    except Exception:
        return {}


_CALLER_BY_FOLDER = _load_callers()
_GHOST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ghost_cursor.py")
_GLIDE_SECONDS = 0.38  # matches the marker's glide, so it arrives before the action happens


def _caller_label(caller):
    if caller:
        return caller.strip()[:14]
    folder = os.path.basename(os.getcwd())
    return (_CALLER_BY_FOLDER.get(folder.lower()) or folder[:14] or "Claude")


def _caller_window_point(label):
    # EXACT title match, deliberately -- substring matching can't address one-letter titles
    # like "I" or "B" (they match any window containing that letter).
    try:
        for w in Desktop(backend="uia").windows():
            if w.window_text() == label:
                r = w.rectangle()
                return (r.left + (r.right - r.left) // 2, r.top + 60)
    except Exception:
        pass
    return None


def _show_ghost(target, label):
    """Launch the marker and return how long to wait for it to arrive (0 if not shown)."""
    try:
        r = target.rectangle()
        tx, ty = r.left + (r.right - r.left) // 2, r.top + (r.bottom - r.top) // 2
        start = _caller_window_point(label)
        args = [sys.executable, _GHOST, str(tx), str(ty), label,
                str(start[0]) if start else "-", str(start[1]) if start else "-", "1800"]
        # stdout/stderr MUST be detached: this server speaks MCP over stdout, and a child
        # inheriting it would corrupt every subsequent tool response.
        subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True,
                         creationflags=0x08000000 | 0x00000008)  # NO_WINDOW | DETACHED
        return _GLIDE_SECONDS if start else 0.12
    except Exception:
        return 0.0


# --- cursor-free activation ---------------------------------------------------------------

def _cursor_pos():
    import ctypes
    import ctypes.wintypes as W
    p = W.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
    return (p.x, p.y)


def _set_cursor_pos(xy):
    import ctypes
    ctypes.windll.user32.SetCursorPos(int(xy[0]), int(xy[1]))


# --- action scope ------------------------------------------------------------------------
#
# Reading is safe anywhere; acting is not. Before 2026-09-12 click/type could act in ANY
# window on the machine, and once clicks stopped moving the real mouse, the user no longer
# had even that cue that something was happening. So every action is scoped by default to
# the calling session's own window, with two explicit, separately-named opt-outs:
#
#   allow_other_window   -- an ordinary app window (Edge, a settings dialog, ...).
#   allow_other_session  -- another Claude window. Deliberately stricter: typing into or
#                           clicking in another session acts with THAT session's
#                           permissions, not yours -- cross-session permission laundering.
#                           Send that session a message instead.

def _process_exe(pid):
    import ctypes
    import ctypes.wintypes as W
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = W.HANDLE
    h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = W.DWORD(len(buf))
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
        return ""
    finally:
        k32.CloseHandle(h)


def _owning_window(target, title):
    try:
        top = target.top_level_parent()
        if top is not None:
            return top
    except Exception:
        pass
    return _locate_window(title)[0]


def _scope_refusal(target, title, who, allow_other_window, allow_other_session, verb):
    """Return a refusal message if this action is out of scope, else None."""
    win = _owning_window(target, title)
    try:
        win_title = win.window_text()
    except Exception:
        win_title = title
    if win_title == who:
        return None  # the caller's own window
    try:
        exe = _process_exe(win.element_info.process_id)
    except Exception:
        exe = ""
    if exe == "claude.exe":
        if allow_other_session:
            return None
        return (
            f"Refused: {win_title!r} is another Claude window, not {who!r}'s own. Nothing was "
            f"{verb}. Clicking or typing into another session acts with that session's "
            f"permissions rather than yours -- cross-session permission laundering. Send it a "
            f"message instead. Only pass allow_other_session=True when the user has asked for "
            f"that specific action in that specific session."
        )
    if allow_other_window:
        return None
    return (
        f"Refused: {win_title!r} is not {who!r}'s own window. Nothing was {verb}. Actions "
        f"outside the calling session's window need allow_other_window=True -- pass it when "
        f"the task genuinely requires this window (e.g. focusing a browser tab), so acting "
        f"elsewhere on the user's machine is always a deliberate choice."
    )


def _activate_without_mouse(target):
    """Activate a control WITHOUT the real pointer, pressing it AT MOST ONCE.

    Returns (method, verified) once a method has been sent, or None only if NO method could
    be sent at all. `verified` is True when the control's own state confirmed the change,
    False when it was sent but the state didn't move, there is no state to check, or the
    call reported an error.

    THE RULE: move on to the next method only when the current one could not be SENT --
    the control doesn't offer that pattern, so getting the interface failed. Once a press
    call has been made, stop, whatever happened next:

    - A slow effect is not a missing effect (2026-09-12: the old version gave up on a state
      check after 80ms and tried the next method).
    - An error from the press call is not proof it wasn't delivered (2026-09-14): an app can
      act on the press and then fail to answer. A stand-in that counts and then throws was
      pressed TWICE by the previous version -- invoke, then its default action -- which then
      reported "Nothing was clicked".

    A second press is not a retry; it acts on whatever the screen shows now. That matters
    here because a Claude session was archived at 17:32:46 on 2026-09-12 while this tool
    was being tested against its options menu (which contains Archive). What exactly pressed
    Archive is not established -- see the note in the README.
    """
    def wait_for(read, before, timeout=1.0):
        # Poll instead of one short sleep: effects can be asynchronous.
        end = time.time() + timeout
        while time.time() < end:
            try:
                if read() != before:
                    return True
            except Exception:
                return False
            time.sleep(0.05)
        return False

    def sent_but_errored(method, e):
        return (f"{method} (the call reported an error after it was made, so it may still have "
                f"taken effect: {type(e).__name__})", False)

    try:
        invoke = target.iface_invoke
    except Exception:
        invoke = None  # not offered: nothing sent
    if invoke is not None:
        try:
            invoke.Invoke()
        except Exception as e:
            return sent_but_errored("invoke", e)
        return ("invoke", False)  # no generic state to confirm against

    try:
        tg = target.iface_toggle
        before = tg.CurrentToggleState
    except Exception:
        tg = None
    if tg is not None:
        try:
            tg.Toggle()
        except Exception as e:
            return sent_but_errored("toggle", e)
        return ("toggle", wait_for(lambda: tg.CurrentToggleState, before))

    try:
        si = target.iface_selection_item
        was = si.CurrentIsSelected
    except Exception:
        si = None
    if si is not None:
        try:
            si.Select()
        except Exception as e:
            return sent_but_errored("select", e)
        return ("select", True if was else wait_for(lambda: si.CurrentIsSelected, False))

    try:
        ec = target.iface_expand_collapse
        state = ec.CurrentExpandCollapseState  # 0 collapsed, 1 expanded, 2 partial, 3 leaf
    except Exception:
        ec = None
    if ec is not None and state != 3:
        opening = state != 1
        method = "expand" if opening else "collapse"
        try:
            (ec.Expand if opening else ec.Collapse)()
        except Exception as e:
            return sent_but_errored(method, e)
        return (method, wait_for(lambda: ec.CurrentExpandCollapseState, state))

    # pywinauto 0.6.9 wrappers have no `iface_legacy_iaccessible` attribute, so until
    # 2026-09-14 this step raised AttributeError, was caught, and never ran for any control.
    # The pattern is only reachable through uia_defines. Edge's saved tab-group buttons are a
    # real case that needs it: ExpandCollapse + default action "Press", and when the button
    # reports itself as a leaf (state 3) the expand step above is skipped.
    try:
        la = uia_defs.get_elem_interface(target.element_info.element, "LegacyIAccessible")
        action = la.CurrentDefaultAction
    except Exception:
        la, action = None, None
    if la is not None and action:  # an empty default action means there is nothing to send
        try:
            la.DoDefaultAction()
        except Exception as e:
            return sent_but_errored(f"default action ({action})", e)
        return (f"default action ({action})", False)

    return None


@mcp.tool()
def click_element(
    title: str,
    name: str,
    control_type: str = None,
    exact_match: bool = True,
    index: int = None,
    allow_mouse: bool = False,
    show_cursor: bool = True,
    caller: str = None,
    allow_other_window: bool = False,
    allow_other_session: bool = False,
) -> str:
    """Click (activate) a control by its visible name -- WITHOUT moving the user's mouse.

    SCOPE: by default this only acts in the calling session's OWN window. Another app's
    window needs allow_other_window=True. Another Claude window needs
    allow_other_session=True -- deliberately separate, because acting in another session
    uses that session's permissions (send it a message instead). Refusals click nothing.

    This is a real action with real side effects -- it can press Send, Delete, Submit,
    whatever the target actually does. Requires an EXACT name match by default (set
    exact_match=False only if you've confirmed via read_window/find_in_window that a
    substring is safely unambiguous). If more than one element matches, nothing is
    clicked -- the response lists every match with its index so you can retry with
    that index rather than this tool guessing which one you meant.

    The user's mouse pointer is theirs. This tries every UI Automation method that
    activates a control directly -- invoke, toggle, select, expand/collapse, and the
    control's default action -- and never touches the real pointer unless you pass
    allow_mouse=True. Even then the pointer is put back where the user left it.

    A labelled marker shows which sibling is acting and where: it starts in the calling
    session's own window, glides to the target and fades, and cannot be clicked or take
    focus. `caller` overrides the label (defaults to the session's short name). Pass
    show_cursor=False to act without it.
    """
    target, err = _resolve_target(title, name, control_type, exact_match, index)
    if err:
        return err

    warning = _element_browser_warning(target)
    label = f"[{target.element_info.control_type}] '{target.element_info.name}'"
    who = _caller_label(caller)

    refusal = _scope_refusal(target, title, who, allow_other_window, allow_other_session,
                             "clicked")
    if refusal:
        return refusal

    if show_cursor:
        wait = _show_ghost(target, who)
        if wait:
            time.sleep(wait)

    done = _activate_without_mouse(target)
    if done:
        method, verified = done
        if verified:
            return (f"Activated {label} via {method} -- confirmed by the control's own state. "
                    f"Your mouse was not touched." + warning)
        return (f"Sent {method} to {label} ONCE, but its effect is NOT confirmed -- the "
                f"control's state didn't change within a second, or it has no state to check. "
                f"Your mouse was not touched. Verify with read_window() before assuming it "
                f"worked, and do NOT simply click again: if the effect was just slow, a second "
                f"press acts on whatever the screen shows now." + warning)

    if not allow_mouse:
        return (
            f"Found {label}, but it supports no cursor-free way to activate it (no invoke, "
            f"toggle, select, expand/collapse or default action). Nothing was clicked. "
            f"Re-call with allow_mouse=True to use the user's real mouse pointer -- it will "
            f"be moved for the click and then put back."
        ) + warning

    before = _cursor_pos()
    try:
        target.click_input()
        return (f"Clicked {label} with the real mouse (allow_mouse=True); pointer returned "
                f"to {before}." + warning)
    except Exception as e:
        return f"Found {label} but failed to click it even with the mouse: {e}"
    finally:
        _set_cursor_pos(before)

@mcp.tool()
def type_into_element(
    title: str,
    name: str,
    text: str,
    control_type: str = "Edit",
    exact_match: bool = True,
    index: int = None,
    show_cursor: bool = True,
    caller: str = None,
    allow_other_window: bool = False,
    allow_other_session: bool = False,
) -> str:
    """Type text into an editable control (text box, chat input, etc.) by its name.

    SCOPE: same as click_element -- the calling session's own window by default,
    allow_other_window=True for another app, allow_other_session=True for another Claude
    window. Typing into another session's chat box is the sharpest case of acting with
    permissions that aren't yours; send that session a message instead.

    Overwrites any existing content in the field. Same disambiguation rule as
    click_element: an exact name match is required by default, and an ambiguous match
    types nothing -- it lists candidates instead.

    `control_type` defaults to "Edit" since that's what most text inputs report as;
    pass None to search all control types if the target isn't a standard Edit control
    (e.g. a rich-text area often reports as "Document" instead).

    Never uses the mouse. Shows the same labelled marker as click_element so the user can
    see which sibling is typing where; pass show_cursor=False to skip it.
    """
    target, err = _resolve_target(title, name, control_type, exact_match, index)
    if err:
        return err

    warning = _element_browser_warning(target)
    label = f"[{target.element_info.control_type}] '{target.element_info.name}'"

    refusal = _scope_refusal(target, title, _caller_label(caller), allow_other_window,
                             allow_other_session, "typed")
    if refusal:
        return refusal

    if show_cursor:
        wait = _show_ghost(target, _caller_label(caller))
        if wait:
            time.sleep(wait)

    # Prefer atomic, pattern-based writes over simulated keystrokes -- keystroke
    # simulation (type_keys) was found live to occasionally corrupt input (observed:
    # "type" -> "yype") on at least one modern app, where SetValue/set_text write the
    # whole string in one call with no such risk. Try in order of reliability.
    try:
        target.set_text(text)
        return f"Set text on {label} (via set_text)." + warning
    except Exception:
        pass
    try:
        target.iface_value.SetValue(text)
        return f"Set text on {label} (via ValuePattern.SetValue)." + warning
    except Exception:
        pass
    try:
        target.set_focus()
        target.type_keys(text, with_spaces=True)
        return (
            f"Typed into {label} via simulated keystrokes (type_keys) -- this app "
            f"doesn't support the more reliable pattern-based write, so this fallback "
            f"carries a small risk of dropped/altered characters. Worth verifying with "
            f"read_window() or find_in_window()." + warning
        )
    except Exception as e:
        return f"Found {label} but failed to type into it: {e}"


@mcp.tool()
def find_in_window(title: str, query: str, max_depth: int = 40) -> str:
    """Search a window's UI Automation tree for elements whose text contains `query`.

    Faster than reading the whole tree when you just need to know whether/where a
    specific piece of text or a specific control (e.g. a button label) appears.
    Case-insensitive substring match. Returns matching lines with their control type.

    Chromium-based browser windows nest real page content much deeper than native app
    windows typically do -- the default here (40) was raised specifically for that.
    """
    win, err = _locate_window(title)
    if win is None:
        return err

    lines = []
    counter = [0]
    _dump(win, 0, lines, counter, max_depth)
    q = query.lower()
    matches = [l for l in lines if q in l.lower()]
    result = "\n".join(matches) if matches else f"No matches for {query!r} in window {title!r}."
    return result + _sparse_tree_note(win, lines) + _browser_warning(win.window_text())


# --- OCR: text from windows that expose nothing to UI Automation ---------------------------
#
# Added 2026-09-26 for a Unity game that paints everything as pixels:
# read_window returned only window chrome. Windows ships its own OCR engine
# (Windows.Media.Ocr), so this reads the pixels instead -- no cloud call, ~1s per window.
#
# Tested against that game's own screens before shipping. What held:
#   - Menu labels read correctly at 2x upscale ("Return to Title", "Save Data", ...).
#   - Its thin pixel-font DIGITS did not read at all in a plain pass, at any scale -- a
#     "Silver Coins 7900" panel came back as the label only. Thresholding the image to
#     black/white and thickening the strokes fixed the digits (7900, 5.27% exact) but
#     lost the labels. So there are two kinds of pass, merged by position: a plain pass,
#     then binarized passes that only ADD lines where nothing was read already.
#   - Misreads still happen ("Silver Coire", "601 d3hard" for "Goldshard"). The output
#     says so, and saves the captured image so a caller can check a value that matters.

_OCR_SCALE = 2
_OCR_BINARY_THRESHOLDS = (100, 60)  # dim game text sat at 100-105 grey on black
_OCR_DIR = os.path.join(os.environ.get("TEMP", "."), "uia-reader")


def _capture_window(hwnd):
    """Return (PIL image, method) for a window, or (None, reason).

    PrintWindow with PW_RENDERFULLCONTENT asks the window to render itself, so it works
    even when other windows cover it. Some GPU-drawn windows answer with a black frame; in
    that case fall back to copying the screen, which only shows what is actually visible.
    """
    import ctypes
    import ctypes.wintypes as W
    from PIL import Image, ImageGrab

    user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
    # Handles are pointer-sized; ctypes' default int return would truncate them on 64-bit.
    for fn in (user32.GetDC, gdi32.CreateCompatibleDC, gdi32.CreateCompatibleBitmap,
               gdi32.SelectObject):
        fn.restype = ctypes.c_void_p
    user32.PrintWindow.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint)
    user32.ReleaseDC.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    gdi32.CreateCompatibleDC.argtypes = (ctypes.c_void_p,)
    gdi32.CreateCompatibleBitmap.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_int)
    gdi32.SelectObject.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    gdi32.DeleteObject.argtypes = (ctypes.c_void_p,)
    gdi32.DeleteDC.argtypes = (ctypes.c_void_p,)
    gdi32.GetDIBits.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
                                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint)
    hwnd = ctypes.c_void_p(hwnd)
    if user32.IsIconic(hwnd):
        return None, "the window is minimized -- restore it first; a minimized window has no pixels to read"
    r = W.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    width, height = r.right - r.left, r.bottom - r.top
    if width <= 0 or height <= 0:
        return None, "the window has no size"

    img = None
    hdc_screen = user32.GetDC(0)
    hdc = gdi32.CreateCompatibleDC(hdc_screen)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, width, height)
    old = gdi32.SelectObject(hdc, hbmp)
    try:
        if user32.PrintWindow(hwnd, hdc, 2):  # PW_RENDERFULLCONTENT
            class BIH(ctypes.Structure):
                _fields_ = [("biSize", W.DWORD), ("biWidth", W.LONG), ("biHeight", W.LONG),
                            ("biPlanes", W.WORD), ("biBitCount", W.WORD),
                            ("biCompression", W.DWORD), ("biSizeImage", W.DWORD),
                            ("biXPelsPerMeter", W.LONG), ("biYPelsPerMeter", W.LONG),
                            ("biClrUsed", W.DWORD), ("biClrImportant", W.DWORD)]
            bih = BIH(ctypes.sizeof(BIH), width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
            buf = ctypes.create_string_buffer(width * height * 4)
            gdi32.SelectObject(hdc, old)
            if gdi32.GetDIBits(hdc, hbmp, 0, height, buf, ctypes.byref(bih), 0):
                img = Image.frombuffer("RGB", (width, height), buf.raw, "raw", "BGRX", 0, 1)
    finally:
        gdi32.SelectObject(hdc, old)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc)
        user32.ReleaseDC(0, hdc_screen)

    if img is not None and img.convert("L").getextrema()[1] > 16:
        return img, "PrintWindow (reads the window even if something covers it)"
    img = ImageGrab.grab(bbox=(r.left, r.top, r.right, r.bottom), all_screens=True)
    return img, ("screen copy -- this window did not render itself, so anything covering it "
                 "is in the image instead")


async def _ocr_lines(img, tag):
    from PIL import Image
    from winrt.windows.graphics.imaging import SoftwareBitmap, BitmapPixelFormat
    from winrt.windows.media.ocr import OcrEngine

    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        raise RuntimeError("no Windows OCR language is installed for this user profile")
    rgba = img.convert("RGBA")
    red, green, blue, alpha = rgba.split()
    bgra = Image.merge("RGBA", (blue, green, red, alpha)).tobytes()
    bitmap = SoftwareBitmap.create_copy_from_buffer(
        bgra, BitmapPixelFormat.BGRA8, rgba.width, rgba.height)
    result = await engine.recognize_async(bitmap)
    lines = []
    for line in result.lines:
        words = list(line.words)
        if not words:
            continue
        rects = [w.bounding_rect for w in words]
        lines.append({
            "x0": min(b.x for b in rects) / _OCR_SCALE,
            "y0": min(b.y for b in rects) / _OCR_SCALE,
            "x1": max(b.x + b.width for b in rects) / _OCR_SCALE,
            "y1": max(b.y + b.height for b in rects) / _OCR_SCALE,
            "text": line.text,
            "pass": tag,
        })
    return lines


def _boxes_overlap(a, b):
    ix = max(0.0, min(a["x1"], b["x1"]) - max(a["x0"], b["x0"]))
    iy = max(0.0, min(a["y1"], b["y1"]) - max(a["y0"], b["y0"]))
    smaller = min((a["x1"] - a["x0"]) * (a["y1"] - a["y0"]),
                  (b["x1"] - b["x0"]) * (b["y1"] - b["y0"])) or 1.0
    return ix * iy / smaller > 0.3


@mcp.tool()
async def ocr_window(title: str, region: list[int] = None, save_image: bool = True) -> str:
    """Read the TEXT in a window by OCR -- for windows that expose nothing to UI Automation.

    Use this when read_window says a window is "not exposed to UI Automation": games,
    canvases, custom-drawn apps. It captures the window's pixels and runs Windows' own
    built-in OCR engine on them (local, no network). Read-only: it never clicks or types.

    `title` is matched like every other tool here: an exact title wins, otherwise a single
    partial match is used, and if several windows match it lists them instead of picking.

    Each output line is `(x,y) text`, where x,y is the top-left of that text in window
    pixels -- the same pixels as the saved image, so a caller can crop/zoom the image at
    that spot to check a value. OCR can misread stylised fonts (letters as digits and back),
    so verify anything that matters against the image. Icons and pictures are not read at
    all: look at the image for those.

    `region` = [x0, y0, x1, y1] in window pixels reads and saves only that part of the
    window. Use it to look at a few numbers: a vision model's cost scales with image area,
    so a small crop costs a small fraction of the whole window. Coordinates in the output
    stay in whole-window pixels either way.

    Known weak spot, measured: pixel fonts with SLASHED ZEROS (e.g. one game's number
    panels) read 0 as 8, B or ø -- "862000" came back as "8688B". No preprocessing tried
    fixed it reliably. Treat digits in such fonts as unverified and check the image.
    """
    try:
        import PIL  # noqa: F401
        import winrt.windows.media.ocr  # noqa: F401
    except ImportError as e:
        return (f"OCR is unavailable: {e}. Install with: pip install pillow "
                f"winrt-runtime winrt-Windows.Media.Ocr winrt-Windows.Graphics.Imaging "
                f"winrt-Windows.Storage.Streams winrt-Windows.Globalization "
                f"winrt-Windows.Foundation winrt-Windows.Foundation.Collections")
    from PIL import Image, ImageFilter, ImageOps

    win, err = _locate_window(title)
    if win is None:
        return err
    win_title = win.window_text()
    img, method = _capture_window(win.handle)
    if img is None:
        return f"Could not capture {win_title!r}: {method}."
    offset = (0, 0)
    if region is not None:
        if len(region) != 4:
            return "region must be [x0, y0, x1, y1] in window pixels."
        x0, y0 = max(0, int(region[0])), max(0, int(region[1]))
        x1, y1 = min(img.width, int(region[2])), min(img.height, int(region[3]))
        if x1 <= x0 or y1 <= y0:
            return (f"region {region} is empty or outside the window, which is "
                    f"{img.width}x{img.height}.")
        img, offset = img.crop((x0, y0, x1, y1)), (x0, y0)

    started = time.time()
    size = (img.width * _OCR_SCALE, img.height * _OCR_SCALE)
    merged = await _ocr_lines(img.resize(size, Image.LANCZOS), "plain")
    grey = img.convert("L").resize(size, Image.NEAREST)
    for threshold in _OCR_BINARY_THRESHOLDS:
        binary = grey.point(lambda p, t=threshold: 255 if p > t else 0)
        binary = binary.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.GaussianBlur(1))
        for line in await _ocr_lines(ImageOps.invert(binary), f"binary{threshold}"):
            if not any(_boxes_overlap(line, kept) for kept in merged):
                merged.append(line)
    merged.sort(key=lambda l: (round(l["y0"] / 12), l["x0"]))
    elapsed = time.time() - started

    image_note = ""
    if save_image:
        os.makedirs(_OCR_DIR, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", win_title)[:40] or "window"
        suffix = f"-{offset[0]}_{offset[1]}" if region is not None else ""
        path = os.path.join(_OCR_DIR, f"ocr-{safe}{suffix}.png")
        img.save(path)
        image_note = f"\nImage: {path} (read it for icons, or to check a value)"

    area = f"region at ({offset[0]},{offset[1]}) " if region is not None else ""
    header = (f"OCR of {win_title!r}, {area}{img.width}x{img.height}, captured by {method}, "
              f"{len(merged)} line(s) in {elapsed:.1f}s.{image_note}")
    if not merged:
        return (header + "\n\nNo text recognised. That is not proof the window has none -- "
                "check the image.")
    body = "\n".join(f"({int(l['x0']) + offset[0]},{int(l['y0']) + offset[1]}) {l['text']}"
                     for l in merged)
    return (header + "\n\n" + body + "\n\n[uia-reader note] OCR text, not UI Automation: "
            "stylised fonts can misread, and background art can produce stray fragments. "
            "Verify any value that matters against the image.")


# --- reading numbers in a game's own font -------------------------------------------------
#
# Windows OCR is built for ordinary text. On a pixel font it misreads exactly what matters:
# "+38%" came back as "+383:", "+50" was missed, and slashed zeros read as 8 or 0 at random
# (a Unity game, 2026-09-26 to 09-29). A game draws each digit identically every time, so
# matching glyph shapes against ones seen before is far more reliable: learn_digits stores
# what each character looks like, read_digits compares against that. It never guesses: a
# glyph that doesn't clearly match one character comes back as "?".

_FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
_MAX_SAMPLES = 12


def _font_path(font):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", font or ""):
        raise ValueError("font must be 1-40 letters, digits, - or _")
    return os.path.join(_FONT_DIR, font + ".json")


def _load_font(font):
    try:
        with open(_font_path(font), encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {"chars": {}}


def _ink_mask(crop, ink=None, tol=60):
    """Boolean array: True where the region has ink.

    ink=None: ink is whatever differs strongly from the background, taken as the median colour
    of the region's border, so draw the region with a little margin around the number.
    ink=[r, g, b]: ink is anything within `tol` of that colour, for numbers over busy art.
    """
    import numpy as np
    a = np.asarray(crop.convert("RGB")).astype(int)
    if ink:
        return np.abs(a - np.array(ink[:3])).max(axis=2) <= tol
    border = np.concatenate([a[0], a[-1], a[:, 0], a[:, -1]])
    bg = np.median(border, axis=0)
    return np.abs(a - bg).max(axis=2) > tol


def _segment_glyphs(mask, min_ink=3, min_w=3):
    """[(x0, x1, y0, y1)] of each glyph, left to right: runs of columns that contain ink.

    Runs narrower than min_w are dropped: the edge of an icon next to the number (a flame
    beside a percentage, 2026-09-30) otherwise reads as an extra character. The exception is a
    narrow run that is plainly a stroke of the number itself: a "1" drawn 2 px wide used to
    vanish with no "?", so 41 read as 4 and 17 as 7 (2026-10-05). Such a run is kept when it is
    as tall as the digits, sits on their top and bottom rows, is mostly solid, and isn't cut by
    the left or right edge of the region. A run much wider than the others is two or more
    characters touching ("85" came out as one 21-px blob), so it is cut at its emptiest columns.
    """
    cols = mask.any(axis=0)
    runs, start = [], None
    for x, on in enumerate(list(cols) + [False]):
        if on and start is None:
            start = x
        elif not on and start is not None:
            runs.append((start, x))
            start = None

    def rows_of(x0, x1):
        r = mask[:, x0:x1].any(axis=1).nonzero()[0]
        return (int(r[0]), int(r[-1]) + 1) if len(r) else (0, 0)

    wide = [(x0, x1) for x0, x1 in runs if x1 - x0 >= min_w and mask[:, x0:x1].sum() >= min_ink]
    spans = [rows_of(x0, x1) for x0, x1 in wide]
    if spans:
        # the tallest wide run stands for the digits: a "%" or "+" beside them is shorter
        ref_top, ref_bot = max(spans, key=lambda s: s[1] - s[0])
    kept = []
    for x0, x1 in runs:
        if (x0, x1) in wide:
            # Art above or below the number (the corner of a skill icon over a uses count) is not
            # part of it: drop a run that lies mostly outside the digits' rows. A "%", "+" or
            # comma shares those rows, so it stays.
            top, bot = rows_of(x0, x1)
            inside = min(bot, ref_bot) - max(top, ref_top)
            if inside >= 0.4 * (bot - top):
                kept.append((x0, x1))
            continue
        if x1 - x0 >= min_w or x0 == 0 or x1 == mask.shape[1]:
            continue                                      # too little ink, or cut by the region's edge
        top, bot = rows_of(x0, x1)
        h = bot - top
        solid = mask[top:bot, x0:x1].any(axis=1).sum() >= 0.8 * h
        if spans:
            stroke = abs(top - ref_top) <= 1 and abs(bot - ref_bot) <= 1
        else:
            stroke = h >= 8                               # a number that is only "1": nothing to compare with
        if h and solid and stroke:
            kept.append((x0, x1))
    runs = kept
    height = mask.any(axis=1).sum() or 1
    widths = sorted(x1 - x0 for x0, x1 in runs if 0.3 * height <= x1 - x0 <= 0.9 * height)
    typ = widths[-1] if widths else None   # the widest normal glyph: narrow 1s mustn't make a 4 look double
    split = []
    for x0, x1 in runs:
        w = x1 - x0
        if typ and w > 1.6 * typ:
            k = max(2, round(w / typ))
            ink = mask[:, x0:x1].sum(axis=0)
            cuts, prev = [], 0
            for j in range(1, k):
                aim = round(j * w / k)
                lo, hi = max(prev + 2, aim - 2), min(w - 2, aim + 3)
                c = min(range(lo, hi), key=lambda c: ink[c]) if lo < hi else aim
                cuts.append(c)
                prev = c
            edges = [0] + cuts + [w]
            split += [(x0 + edges[i], x0 + edges[i + 1]) for i in range(k)]
        else:
            split.append((x0, x1))
    out = []
    for x0, x1 in split:
        rows = mask[:, x0:x1].any(axis=1).nonzero()[0]
        if len(rows):
            out.append((x0, x1, int(rows[0]), int(rows[-1]) + 1))
    return out


def _glyph_bits(mask, box):
    x0, x1, y0, y1 = box
    return ["".join("1" if v else "0" for v in row) for row in mask[y0:y1, x0:x1]]


def _overlap(a, b):
    """Best pixel overlap (intersection over union) of two glyph bitmaps, allowing a 1-pixel
    shift either way. Only pixels with ink count, so the few pixels that separate an 8 from a
    slashed 0 aren't drowned out by background the two share (the first version compared
    every pixel and could not tell them apart)."""
    import numpy as np
    A0 = np.array([[c == "1" for c in r] for r in a], bool)
    B0 = np.array([[c == "1" for c in r] for r in b], bool)
    if abs(A0.shape[0] - B0.shape[0]) > 2 or abs(A0.shape[1] - B0.shape[1]) > 2:
        return 0.0
    H, W = max(A0.shape[0], B0.shape[0]) + 2, max(A0.shape[1], B0.shape[1]) + 2
    A = np.zeros((H, W), bool)
    A[1:1 + A0.shape[0], 1:1 + A0.shape[1]] = A0
    best = 0.0
    for dy in range(H - B0.shape[0] + 1):
        for dx in range(W - B0.shape[1] + 1):
            B = np.zeros((H, W), bool)
            B[dy:dy + B0.shape[0], dx:dx + B0.shape[1]] = B0
            u = (A | B).sum()
            best = max(best, (A & B).sum() / u if u else 0.0)
    return float(best)


def _classify_glyph(bits, font, cutoff, margin):
    """(char, score, runner-up char, runner-up score); char is "?" unless the best match is
    at least `cutoff` AND beats every other character by at least `margin`."""
    best = {ch: max(_overlap(bits, s["bits"]) for s in samples)
            for ch, samples in font["chars"].items() if samples}
    ranked = sorted(best.items(), key=lambda kv: -kv[1])
    if not ranked:
        return "?", 0.0, None, 0.0
    ch, sc = ranked[0]
    ch2, sc2 = ranked[1] if len(ranked) > 1 else (None, 0.0)
    if sc < cutoff or sc - sc2 < margin:
        return "?", sc, ch, sc2
    return ch, sc, ch2, sc2


def _digits_learn_image(img, region, text, font, ink=None):
    x0, y0, x1, y1 = [int(v) for v in region]
    crop = img.crop((x0, y0, x1, y1))
    mask = _ink_mask(crop, ink)
    boxes = _segment_glyphs(mask)
    chars = [c for c in text if not c.isspace()]
    if len(boxes) != len(chars):
        return False, (f"Found {len(boxes)} glyphs but {text!r} has {len(chars)} characters, so nothing "
                       f"was learned. Adjust the region (a small margin around the number, nothing "
                       f"else inside), or pass ink=[r,g,b] if the background is busy.")
    data = _load_font(font)
    for ch, b in zip(chars, boxes):
        samples = data["chars"].setdefault(ch, [])
        samples.append({"bits": _glyph_bits(mask, b)})
        del samples[:-_MAX_SAMPLES]            # keep the most recent samples of each character
    os.makedirs(_FONT_DIR, exist_ok=True)
    with open(_font_path(font), "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    return True, (f"Learned {len(chars)} glyphs ({''.join(chars)}) into font {font!r}. It now knows: "
                  f"{''.join(sorted(data['chars']))}.")


def _digits_read_image(img, region, font, ink=None, cutoff=None, margin=0.05):
    """(text, [(char, score, runner-up, runner-up score, box)]) -- '?' for any unclear glyph.

    cutoff=None uses the font's own "cutoff" (0.7 when it has none). A font whose characters
    are close needs a stricter one: in one game's font a 5 and a 6 share their whole lower half
    and overlap at 0.71, while a true match never scored under 0.90 on held-out pictures, so
    that font carries "cutoff": 0.8 in its JSON (2026-10-07)."""
    x0, y0, x1, y1 = [int(v) for v in region]
    data = _load_font(font)
    if cutoff is None:
        cutoff = float(data.get("cutoff", 0.7))
    mask = _ink_mask(img.crop((x0, y0, x1, y1)), ink)
    boxes = _segment_glyphs(mask)
    heights = sorted(b[3] - b[2] for b in boxes) or [1]
    gap_space = 0.5 * heights[len(heights) // 2]
    # A thin "1" is a 2-px stroke in the middle of a cell as wide as any other digit, so the
    # empty columns either side of it are part of the character, not a space: "19" came out as
    # "1 9" (gap 7 px against a limit of 6), and a caller taking the last group would read 9.
    # For measuring gaps only, a narrow glyph counts as wide as the widest one, centred.
    typ_w = max((b[1] - b[0] for b in boxes), default=0)
    text, detail, prev_x1 = "", [], None
    for b in boxes:
        pad = (typ_w - (b[1] - b[0])) / 2 if b[1] - b[0] < 0.6 * typ_w else 0
        if prev_x1 is not None and (b[0] - pad) - prev_x1 > gap_space:
            text += " "
        ch, sc, ch2, sc2 = _classify_glyph(_glyph_bits(mask, b), data, cutoff, margin)
        text += ch
        detail.append((ch, sc, ch2, sc2, (b[0] + x0, b[2] + y0, b[1] + x0, b[3] + y0)))
        prev_x1 = b[1] + pad
    return text, detail


@mcp.tool()
def learn_digits(title: str, region: list[int], text: str, font: str = "default",
                 ink: list[int] = None) -> str:
    """Teach read_digits what a font's characters look like, from a number on screen whose
    value you KNOW (read it yourself from the saved image, don't trust OCR for it).

    region: [x0, y0, x1, y1] in window pixels (the frame ocr_window uses), a small margin
    around the number and nothing else. text: exactly what it shows, e.g. "2100", "+38%",
    "3F / 8F" (spaces are ignored). font: a name for this font, e.g. "mygame_header"; learned
    shapes are saved in fonts/<font>.json next to this server. ink: [r,g,b] of the number's
    colour when the background behind it is busy.

    Teach each character at least once, ideally from two or three different screens. It
    refuses if the number of shapes found doesn't match the text, rather than mislabel them.
    Read-only on the window.
    """
    win, err = _locate_window(title)
    if win is None:
        return err
    img, how = _capture_window(win.handle)
    if img is None:
        return f"Could not capture {win.window_text()!r} ({how})."
    try:
        ok, msg = _digits_learn_image(img, region, text, font, ink)
    except ValueError as e:
        return str(e)
    return msg


@mcp.tool()
def read_digits(title: str, region: list[int], font: str = "default", ink: list[int] = None) -> str:
    """Read a number in a game's own font by matching each character against shapes taught
    with learn_digits -- far more reliable than OCR on pixel fonts. Read-only.

    Any character that doesn't clearly match one learned shape comes back as "?" with its two
    closest candidates, so a misread can't slip through as a real number. When you see "?",
    check the saved image and teach that character with learn_digits.
    """
    win, err = _locate_window(title)
    if win is None:
        return err
    img, how = _capture_window(win.handle)
    if img is None:
        return f"Could not capture {win.window_text()!r} ({how})."
    try:
        data = _load_font(font)
    except ValueError as e:
        return str(e)
    if not data["chars"]:
        return f"Font {font!r} knows no characters yet. Teach it with learn_digits first."
    text, detail = _digits_read_image(img, region, font, ink)
    if not detail:
        return f"No characters found in {region}. Check the region, or pass ink=[r,g,b]."
    unsure = [f"#{i + 1} at {d[4][:2]}: closest {d[2]!r} ({d[1]:.2f}), too close to or too far from the rest"
              for i, d in enumerate(detail) if d[0] == "?"]
    lowest = min(d[1] for d in detail if d[0] != "?") if len(unsure) < len(detail) else 0
    out = f"{text!r} ({len(detail)} characters, lowest match {lowest:.2f})"
    if unsure:
        out += ". NOT SURE of " + "; ".join(unsure) + ". Don't act on this number as read."
    return out


# --- acting in windows with no UI Automation controls (games, canvases) ------------------
#
# Built on 2026-09-29 with a Claude session playing a Unity game in the background:
#  - Keys and clicks sent as window messages are IGNORED until the window is told it is
#    active (WM_NCACTIVATE / WM_ACTIVATEAPP / WM_ACTIVATE / WM_SETFOCUS, sent, not by making
#    it the foreground window). After that, keys and ordinary buttons respond.
#  - Items inside that game's scrolling lists ignored message clicks every way tried (posted,
#    sent, hover first, arrow keys): it reads the real cursor there. method="mouse" covers
#    that by borrowing the pointer for ~0.1 s and putting it back.
#  - A bottom-right "?" whose key hint was "End" ended the player's run: in a game, read the
#    label (ocr_window) before pressing anything.

_VK = {"space": 0x20, "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B, "tab": 0x09,
       "backspace": 0x08, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
       "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "delete": 0x2E,
       **{str(i): 0x30 + i for i in range(10)},
       **{c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz"},
       **{f"f{i}": 0x6F + i for i in range(1, 13)}}


def _tell_active(hwnd):
    import ctypes
    u = ctypes.windll.user32
    u.SendMessageW.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)
    for msg, wp in ((0x0086, 1), (0x001C, 1), (0x0006, 1), (0x0007, 0)):
        u.SendMessageW(hwnd, msg, wp, 0)
    time.sleep(0.15)


def _client_offset(hwnd):
    """Window-pixel position of the client area's top-left (title bar + border)."""
    import ctypes
    import ctypes.wintypes as W
    u = ctypes.windll.user32
    r, p = W.RECT(), W.POINT(0, 0)
    u.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(r))
    u.ClientToScreen(ctypes.c_void_p(hwnd), ctypes.byref(p))
    return p.x - r.left, p.y - r.top, r.left, r.top


def _change_map(a, b, thresh):
    """1-bit-ish 'L' image: 255 where any colour channel moved by more than `thresh`."""
    from PIL import ImageChops
    r, g, bl = ImageChops.difference(a.convert("RGB"), b.convert("RGB")).split()
    return ImageChops.lighter(ImageChops.lighter(r, g), bl).point(lambda v: 255 if v > thresh else 0)


def _baseline(hwnd, before):
    """A mask of what was already moving before the action, from a second capture ~0.1 s on.

    Games animate while idle. One Unity game's screen pulses by 25-45 levels over ~25,000
    pixels about once a second (measured 2026-09-30), which the old whole-window average came
    close to calling a change. Anything moving here is ignored when checking for a change.
    """
    from PIL import ImageFilter
    time.sleep(0.1)
    again, _ = _capture_window(hwnd)
    if again is None or again.size != before.size:
        return None
    return _change_map(before, again, 24).filter(ImageFilter.MaxFilter(9))


def _wait_for_change(hwnd, before, box, timeout=1.5, noise=None):
    """Poll until the window visibly changes. Returns (pixels changed, bbox) or None.

    Counts only strong changes (a channel moved by more than 60 of 255) outside `noise`, so a
    slow pulse or fade doesn't count; that is measured at no more than ~350 pixels in the game
    above. A change is confirmed by either:
      - size: max(300, 0.1% of the window) such pixels anywhere, or 150 inside `box` (the
        area around the action); or
      - persistence: at least 60 changed pixels that hold still across three looks in a row
        (~0.3 s). A digit changing in a counter is ~110 pixels, too small for the size rule,
        but it stays; the game's idle flicker peaked at ~130 pixels and never held.
    Measured on the idle game, 36 trials of 1.5 s: each rule fired once, on the same trial.
    Biased towards "not confirmed": a false "changed" would hide a missed click, a false "not
    confirmed" only costs a look.
    """
    from PIL import ImageChops
    area = before.width * before.height
    need = max(300, area // 1000)
    prev, held = None, 0
    end = time.time() + timeout
    while time.time() < end:
        time.sleep(0.15)
        after, _ = _capture_window(hwnd)
        if after is None or after.size != before.size:
            continue
        m = _change_map(before, after, 60)
        if noise is not None:
            m = ImageChops.subtract(m, noise)
        total = m.histogram()[255]
        local = m.crop(box).histogram()[255] if box else 0
        if total >= need or local >= 150:
            return total, m.getbbox()
        if prev is not None:
            prev_m, prev_after = prev
            # changed now AND last time, and the same between the two looks
            steady = ImageChops.subtract(ImageChops.multiply(m, prev_m), _change_map(prev_after, after, 24))
            held = held + 1 if steady.histogram()[255] >= 60 else 0
            if held >= 2:
                return steady.histogram()[255], steady.getbbox()
        prev = (m, after)
    return None


def _change_note(change):
    n, (l, t, r, b) = change
    return f"the screen changed ({n} pixels, within ({l},{t})-({r},{b}))"


def _window_at_screen_point(sx, sy):
    """The top-level window a real click at screen point (sx, sy) would land in, or None.

    A real click goes to whatever is on top at that spot, not to the window it was aimed at.
    Hit testing skips click-through windows, so the ghost marker doesn't count.
    """
    import ctypes
    import ctypes.wintypes as W
    u = ctypes.windll.user32
    u.WindowFromPoint.restype = W.HWND
    u.WindowFromPoint.argtypes = (W.POINT,)
    u.GetAncestor.restype = W.HWND
    u.GetAncestor.argtypes = (W.HWND, W.UINT)
    hit = u.WindowFromPoint(W.POINT(int(sx), int(sy)))
    return u.GetAncestor(hit, 2) if hit else None  # GA_ROOT


def _mouse_idle(still=0.3, timeout=3.0):
    """True once the pointer has stayed put, with no button held, for `still` seconds."""
    import ctypes
    u = ctypes.windll.user32
    end = time.time() + timeout
    last, since = _cursor_pos(), time.time()
    while time.time() < end:
        time.sleep(0.05)
        pos = _cursor_pos()
        held = u.GetAsyncKeyState(0x01) & 0x8000 or u.GetAsyncKeyState(0x02) & 0x8000
        if pos != last or held:
            last, since = pos, time.time()
        elif time.time() - since >= still:
            return True
    return False


def _real_mouse_refusal(win, hwnd, points, wl, wt, verb):
    """Why a real-pointer action at these window points would land somewhere else, or None.

    A real click goes to whatever is on top at that spot. If anything covers the target there
    (the Claude app, a browser with a bank open), refuse rather than act in it.
    """
    import ctypes
    if ctypes.windll.user32.IsIconic(ctypes.c_void_p(hwnd)):
        return f"{win.window_text()!r} is minimized, so nothing was {verb}."
    for x, y in points:
        on_top = _window_at_screen_point(wl + int(x), wt + int(y))
        if on_top and int(on_top) == int(hwnd):
            continue
        try:
            cover = Desktop(backend="uia").window(handle=on_top).window_text() if on_top else ""
        except Exception:
            cover = ""
        return (f"Another window ({cover!r}) covers {win.window_text()!r} at ({x},{y}), so the real "
                f"mouse would land in it. Nothing was {verb} and your mouse was not moved. "
                f"Uncover the spot, or use method=\"message\" where the tool offers it.")
    return None


class _PointTarget:
    """Just enough of a pywinauto wrapper for the ghost marker to point at a screen spot."""
    def __init__(self, sx, sy):
        import types
        self._r = types.SimpleNamespace(left=sx - 1, right=sx + 1, top=sy - 1, bottom=sy + 1)

    def rectangle(self):
        return self._r


@mcp.tool()
def click_window_point(
    title: str,
    x: int,
    y: int,
    method: str = "message",
    show_cursor: bool = True,
    wake: bool = True,
    caller: str = None,
    allow_other_window: bool = False,
    allow_other_session: bool = False,
) -> str:
    """Click at a POINT in a window that exposes no controls (games, canvases) -- by default
    WITHOUT the user's mouse.

    x, y are WINDOW pixels: the same frame as ocr_window's output and saved image, so read the
    screen with ocr_window, find the button's label, and click at its position. Read labels
    first: in a game there is no undo (a "?" button hinted "End" ended a run, 2026-09-29).

    method="message" (default): tells the window it is active (window messages only -- nothing
    is brought to the front) and sends the click as window messages. The user's pointer and
    foreground window are untouched. Works for keys and ordinary buttons in a Unity game.
    method="mouse": borrows the real pointer for ~0.1 s -- moves it to the point, clicks, puts
    it back, and restores the window the user was in. For controls that read the real cursor
    (that game's scrolling-list items ignored every message-based click).

    wake=True (default): before either kind of click, tell the window it is active (window
    messages only, nothing brought to the front). A Unity game ignored REAL mouse clicks while
    it thought it was in the background: four in a row missed until this was sent, then the
    next one landed (a Unity game, 2026-09-30). Set False only for a window that misbehaves
    when told it is active.

    The click is sent EXACTLY ONCE, then the window is re-captured to see whether the screen
    changed; the result says how much changed and where, so you can tell whether it was the
    effect you expected. Animation already running before the click is ignored. "Not
    confirmed" does not mean it failed -- a click can land with no visible change -- so check
    with ocr_window before choosing to click again or switch method.

    Same scope rules as click_element: another app's window needs allow_other_window=True,
    another Claude window allow_other_session=True.
    """
    import ctypes
    win, err = _locate_window(title)
    if win is None:
        return err
    who = _caller_label(caller)
    refusal = _scope_refusal(win, title, who, allow_other_window, allow_other_session, "clicked")
    if refusal:
        return refusal
    if method not in ("message", "mouse"):
        return 'method must be "message" or "mouse". Nothing was clicked.'

    hwnd = win.handle
    before, how = _capture_window(hwnd)
    if before is None:
        return f"Could not capture {win.window_text()!r} ({how}). Nothing was clicked."
    if not (0 <= x < before.width and 0 <= y < before.height):
        return (f"({x},{y}) is outside the window, which is {before.width}x{before.height} "
                f"window pixels. Nothing was clicked.")
    cx0, cy0, wl, wt = _client_offset(hwnd)
    cx, cy = int(x) - cx0, int(y) - cy0
    noise = _baseline(hwnd, before)
    if show_cursor:
        wait = _show_ghost(_PointTarget(wl + int(x), wt + int(y)), who)
        if wait:
            time.sleep(wait)

    u = ctypes.windll.user32
    u.PostMessageW.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)
    if method == "message":
        if wake:
            _tell_active(hwnd)
        lp = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)
        u.PostMessageW(hwnd, 0x0200, 0, lp)   # WM_MOUSEMOVE
        time.sleep(0.05)
        u.PostMessageW(hwnd, 0x0201, 1, lp)   # WM_LBUTTONDOWN
        time.sleep(0.08)
        u.PostMessageW(hwnd, 0x0202, 0, lp)   # WM_LBUTTONUP
        note = "Your mouse was not touched."
    else:
        # Checked before waiting for the mouse, and again just before the click.
        def blocked():
            return _real_mouse_refusal(win, hwnd, [(x, y)], wl, wt, "clicked")
        reason = blocked()
        if reason:
            return reason
        # Borrow the pointer only while the user isn't using it: a borrow that landed mid-way
        # through the user's own click scrolled a game's board away (2026-09-29).
        if not _mouse_idle():
            return (f"The mouse is in use (it moved or a button was held within the last 3 s), so "
                    f"nothing was clicked at ({x},{y}) in {win.window_text()!r}. Try again when "
                    f"the user's hand is off the mouse, or use method=\"message\".")
        reason = blocked()
        if reason:
            return reason
        if wake:
            _tell_active(hwnd)
        prev_pos, prev_fg = _cursor_pos(), u.GetForegroundWindow()
        try:
            _set_cursor_pos((wl + int(x), wt + int(y)))
            time.sleep(0.03)
            u.mouse_event(0x0002, 0, 0, 0, 0)  # left down
            time.sleep(0.05)
            u.mouse_event(0x0004, 0, 0, 0, 0)  # left up
            time.sleep(0.03)
        finally:
            _set_cursor_pos(prev_pos)
            if prev_fg and prev_fg != hwnd:
                u.SetForegroundWindow(prev_fg)
        note = f"Your pointer was borrowed for ~0.1 s and returned to {prev_pos}."

    box = (max(0, x - 80), max(0, y - 80), min(before.width, x + 80), min(before.height, y + 80))
    change = _wait_for_change(hwnd, before, box, noise=noise)
    if change:
        return f"Clicked ({x},{y}) in {win.window_text()!r} via {method} -- {_change_note(change)}. {note}"
    return (f"Sent ONE {method} click at ({x},{y}) in {win.window_text()!r}, but the screen did not "
            f"visibly change within 1.5 s. {note} Check with ocr_window before clicking again: a "
            f"click can land with no visible change. If this is a control that reads the real "
            f"cursor (e.g. a game's scrolling-list item), method=\"mouse\" is the fallback.")


@mcp.tool()
def drag_window_point(
    title: str,
    x: int,
    y: int,
    dx: int,
    dy: int,
    steps: int = 12,
    wake: bool = True,
    show_cursor: bool = True,
    caller: str = None,
    allow_other_window: bool = False,
    allow_other_session: bool = False,
) -> str:
    """Drag with the REAL mouse from window point (x, y) by (dx, dy) -- for scrolling lists and
    maps in windows with no controls (games, canvases). A negative dy drags content up, which
    scrolls a list down. x, y are window pixels, the same frame as ocr_window and
    click_window_point.

    There is no message-only drag: the game lists this was built for ignored message input
    and the mouse wheel alike. So this borrows the pointer, with the same protections as
    click_window_point's method="mouse": it waits until the user's hand is off the mouse,
    refuses if another window covers the start, middle or end of the path, tells the window
    it is active first (wake=True), and always puts the pointer and the foreground window back.

    If the user moves the mouse DURING the drag, the button is released at once and the drag
    stops part-way; the result says so. It is never retried: a partial drag has already moved
    things, so read the screen before doing anything else.

    The drag is done ONCE, then the window is re-captured to report whether (and where) the
    screen changed, ignoring animation that was already running.
    """
    import ctypes
    win, err = _locate_window(title)
    if win is None:
        return err
    who = _caller_label(caller)
    refusal = _scope_refusal(win, title, who, allow_other_window, allow_other_session, "dragged")
    if refusal:
        return refusal
    steps = max(1, min(int(steps), 200))
    hwnd = win.handle
    before, how = _capture_window(hwnd)
    if before is None:
        return f"Could not capture {win.window_text()!r} ({how}). Nothing was dragged."
    x, y, dx, dy = int(x), int(y), int(dx), int(dy)
    ex, ey = x + dx, y + dy
    for px, py in ((x, y), (ex, ey)):
        if not (0 <= px < before.width and 0 <= py < before.height):
            return (f"The drag from ({x},{y}) to ({ex},{ey}) leaves the window, which is "
                    f"{before.width}x{before.height} window pixels. Nothing was dragged.")
    _, _, wl, wt = _client_offset(hwnd)
    path = [(x, y), (x + dx // 2, y + dy // 2), (ex, ey)]

    def blocked():
        return _real_mouse_refusal(win, hwnd, path, wl, wt, "dragged")
    reason = blocked()
    if reason:
        return reason
    noise = _baseline(hwnd, before)
    if show_cursor:
        wait = _show_ghost(_PointTarget(wl + x, wt + y), who)
        if wait:
            time.sleep(wait)
    if not _mouse_idle():
        return (f"The mouse is in use (it moved or a button was held within the last 3 s), so "
                f"nothing was dragged in {win.window_text()!r}. Try again when the user's hand "
                f"is off the mouse.")
    reason = blocked()
    if reason:
        return reason
    if wake:
        _tell_active(hwnd)

    u = ctypes.windll.user32
    prev_pos, prev_fg = _cursor_pos(), u.GetForegroundWindow()
    down, stopped_at = False, None
    try:
        _set_cursor_pos((wl + x, wt + y))
        time.sleep(0.03)
        u.mouse_event(0x0002, 0, 0, 0, 0)  # left down
        down = True
        for i in range(1, steps + 1):
            time.sleep(0.015)
            want = (wl + x + dx * i // steps, wt + y + dy * i // steps)
            _set_cursor_pos(want)
            got = _cursor_pos()
            if got != want:        # the user moved the mouse: give it back now
                stopped_at = i
                break
        if stopped_at is None:
            time.sleep(0.12)       # hold still before release, so a list doesn't fling
    finally:
        if down:
            u.mouse_event(0x0004, 0, 0, 0, 0)  # left up
            time.sleep(0.03)
        _set_cursor_pos(prev_pos)
        if prev_fg and prev_fg != hwnd:
            u.SetForegroundWindow(prev_fg)
    note = f"Your pointer was borrowed for ~{0.2 + steps * 0.015:.1f} s and returned to {prev_pos}."
    if stopped_at is not None:
        return (f"STOPPED PART-WAY: the mouse moved during the drag, so the button was released at "
                f"step {stopped_at} of {steps} (from ({x},{y}) towards ({ex},{ey})) in "
                f"{win.window_text()!r}. {note} Something may already have moved -- read the "
                f"screen with ocr_window before doing anything else. Not retried.")
    change = _wait_for_change(hwnd, before, None, noise=noise)
    if change:
        return (f"Dragged ({x},{y}) -> ({ex},{ey}) in {win.window_text()!r} -- "
                f"{_change_note(change)}. {note}")
    return (f"Dragged ONCE from ({x},{y}) to ({ex},{ey}) in {win.window_text()!r}, but the screen "
            f"did not visibly change within 1.5 s. {note} The list may already be at its end, or "
            f"the drag missed -- check with ocr_window before dragging again.")


@mcp.tool()
def press_key(
    title: str,
    key: str,
    caller: str = None,
    allow_other_window: bool = False,
    allow_other_session: bool = False,
) -> str:
    """Press ONE key in a window WITHOUT focusing it or touching the user's keyboard focus --
    for games and other windows with no UI Automation controls. Many games print a key hint
    on each button (Space, 1-5, A/D...); this presses those in the background.

    key: space, enter, esc, tab, backspace, home, end, pageup, pagedown, left/up/right/down,
    delete, 0-9, a-z, f1-f12. The window is told it is active first (window messages only);
    without that, a Unity game ignored every key. Same scope rules as click_element.
    """
    import ctypes
    vk = _VK.get((key or "").strip().lower())
    if vk is None:
        return f"Unknown key {key!r}. Known: {', '.join(sorted(_VK))}. Nothing was pressed."
    win, err = _locate_window(title)
    if win is None:
        return err
    who = _caller_label(caller)
    refusal = _scope_refusal(win, title, who, allow_other_window, allow_other_session, "pressed")
    if refusal:
        return refusal
    hwnd = win.handle
    before, _ = _capture_window(hwnd)
    noise = _baseline(hwnd, before) if before is not None else None
    u = ctypes.windll.user32
    u.PostMessageW.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)
    _tell_active(hwnd)
    u.PostMessageW(hwnd, 0x0100, vk, 0)            # WM_KEYDOWN
    time.sleep(0.06)
    u.PostMessageW(hwnd, 0x0101, vk, 0xC0000001)   # WM_KEYUP
    change = _wait_for_change(hwnd, before, None, noise=noise) if before is not None else None
    return (f"Pressed {key!r} in {win.window_text()!r} "
            f"({_change_note(change) if change else 'no visible change within 1.5 s -- check with ocr_window'}). "
            f"The user's keyboard focus was not touched.")


if __name__ == "__main__":
    mcp.run()
