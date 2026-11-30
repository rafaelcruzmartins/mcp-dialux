"""Low-level UI Automation helpers for DIALux evo (pywinauto, backend "uia").

Rules: controls are found by AutomationId / name / control type only (never by
screen coordinates); every wait is a polled condition with a timeout.
"""
from __future__ import annotations

import logging
import os
import time
import warnings
from pathlib import Path
from typing import Callable, Iterable

warnings.filterwarnings("ignore", category=SyntaxWarning)  # pywinauto 0.6.9 on py3.12

from pywinauto import Application, Desktop  # noqa: E402
from pywinauto.base_wrapper import BaseWrapper  # noqa: E402

DIALUX_EXE = os.environ.get("DIALUX_EXE", r"C:\Program Files\DIAL GmbH\DIALux\DIALux_x64.exe")
MAIN_AID = "MainWindow"
LOG_DIR = Path(os.environ.get("DIALUX_MCP_LOG_DIR", Path.home() / ".dialux-mcp" / "logs"))

LOG_DIR.mkdir(parents=True, exist_ok=True)
log = logging.getLogger("dialux_mcp")
if not log.handlers:
    h = logging.FileHandler(LOG_DIR / "dialux-mcp.log", encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(h)
    log.setLevel(logging.INFO)
    log.propagate = False


class DialuxUIError(RuntimeError):
    """The DIALux UI is not in the expected state."""


def wait_until(cond: Callable[[], object], timeout: float, what: str, interval: float = 0.25):
    """Poll ``cond`` until truthy; raise DialuxUIError with ``what`` on timeout."""
    end = time.monotonic() + timeout
    last_exc: Exception | None = None
    while True:
        try:
            v = cond()
            if v:
                return v
        except Exception as e:  # noqa: BLE001 - UIA throws transient COM errors
            last_exc = e
        if time.monotonic() >= end:
            extra = f" (último erro: {last_exc})" if last_exc else ""
            raise DialuxUIError(f"Tempo esgotado ({timeout:.0f}s) esperando: {what}{extra}")
        time.sleep(interval)


def _process_ids() -> list[int]:
    import subprocess

    out = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq DIALux_x64.exe", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, creationflags=0x08000000,
    ).stdout
    pids = []
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) > 1 and parts[0].lower().startswith("dialux_x64"):
            pids.append(int(parts[1]))
    return pids


_main_hwnd: int | None = None


def _wrap_hwnd(hwnd: int) -> BaseWrapper:
    from pywinauto.controls.uiawrapper import UIAWrapper
    from pywinauto.uia_element_info import UIAElementInfo
    return UIAWrapper(UIAElementInfo(hwnd))


def main_window(timeout: float = 0) -> BaseWrapper:
    """Return the DIALux main window wrapper or raise (handle cached, revalidated on each call)."""
    import win32gui

    def find():
        global _main_hwnd
        if _main_hwnd and win32gui.IsWindow(_main_hwnd) and "DIALux" in win32gui.GetWindowText(_main_hwnd):
            return _wrap_hwnd(_main_hwnd)
        _main_hwnd = None
        for pid in _process_ids():
            for w in Desktop(backend="uia").windows(process=pid):
                if w.element_info.automation_id == MAIN_AID:
                    _main_hwnd = w.handle
                    return w
        return None

    if timeout <= 0:
        w = find()
        if w is None:
            raise DialuxUIError("DIALux evo não está aberto (janela principal não encontrada).")
        return w
    return wait_until(find, timeout, "janela principal do DIALux")


def session_locked() -> bool:
    """True when the Windows session is locked (input desktop is not the user's desktop).

    With a locked session UIA can still read and invoke, but keyboard focus cannot move, so WPF
    fields are never committed.
    """
    import ctypes

    user32 = ctypes.windll.user32
    DESKTOP_SWITCHDESKTOP = 0x0100
    h = user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
    if not h:
        return True
    try:
        return not user32.SwitchDesktop(h)
    finally:
        user32.CloseDesktop(h)


def ensure_restored() -> bool:
    """If the DIALux window is minimized, restore it without activating it (WPF does not lay out
    panels while minimized). Returns True when it had to restore."""
    import win32con
    import win32gui

    try:
        hwnd = main_window().handle
    except DialuxUIError:
        return False
    if win32gui.IsIconic(hwnd):
        log.info("janela do DIALux minimizada: restaurando sem ativar")
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
        wait_until(lambda: not win32gui.IsIconic(hwnd), 10, "restaurar janela do DIALux")
        time.sleep(1.0)
        return True
    return False


def app() -> Application:
    pids = _process_ids()
    if not pids:
        raise DialuxUIError("DIALux evo não está aberto.")
    return Application(backend="uia").connect(process=pids[0])


def find(parent: BaseWrapper, aid: str | None = None, name: str | None = None,
         ctype: str | None = None, cls: str | None = None, visible: bool | None = True) -> BaseWrapper | None:
    """First descendant matching all given criteria, or None."""
    for el in find_all(parent, aid=aid, name=name, ctype=ctype, cls=cls):
        try:
            if visible is None or el.is_visible() == visible:
                return el
        except Exception:  # noqa: BLE001
            continue
    return None


def walk(parent: BaseWrapper, max_nodes: int = 20000):
    """Breadth-first walk over children() (raw view; descendants() misses nodes in DIALux)."""
    queue = [parent]
    n = 0
    while queue and n < max_nodes:
        el = queue.pop(0)
        try:
            kids = el.children()
        except Exception:  # noqa: BLE001
            kids = []
        for k in kids:
            n += 1
            yield k
            queue.append(k)


def _native_find_all(parent: BaseWrapper, aid, name, ctype, cls) -> list[BaseWrapper] | None:
    """UIA FindAll on the raw tree with server-side property conditions (fast)."""
    from pywinauto.controls.uiawrapper import UIAWrapper
    from pywinauto.uia_defines import IUIA
    from pywinauto.uia_element_info import UIAElementInfo

    iuia = IUIA()
    conds = []
    if aid is not None:
        conds.append(iuia.iuia.CreatePropertyCondition(iuia.UIA_dll.UIA_AutomationIdPropertyId, aid))
    if name is not None:
        conds.append(iuia.iuia.CreatePropertyCondition(iuia.UIA_dll.UIA_NamePropertyId, name))
    if cls is not None:
        conds.append(iuia.iuia.CreatePropertyCondition(iuia.UIA_dll.UIA_ClassNamePropertyId, cls))
    if ctype is not None:
        conds.append(iuia.iuia.CreatePropertyCondition(iuia.UIA_dll.UIA_ControlTypePropertyId,
                                                       iuia.known_control_types[ctype]))
    if not conds:
        return None
    cond = conds[0]
    for c in conds[1:]:
        cond = iuia.iuia.CreateAndCondition(cond, c)
    arr = parent.element_info.element.FindAll(iuia.tree_scope["descendants"], cond)
    return [UIAWrapper(UIAElementInfo(arr.GetElement(i))) for i in range(arr.Length)]


def find_all(parent: BaseWrapper, aid: str | None = None, name: str | None = None,
             ctype: str | None = None, cls: str | None = None) -> list[BaseWrapper]:
    """All descendants matching the given criteria (exact match)."""
    try:
        fast = _native_find_all(parent, aid, name, ctype, cls)
        if fast is not None:
            return fast
    except Exception as e:  # noqa: BLE001
        log.warning("FindAll nativo falhou (%s); usando varredura", e)
    out = []
    for el in walk(parent):
        try:
            i = el.element_info
            if ctype is not None and i.control_type != ctype:
                continue
            if aid is not None and i.automation_id != aid:
                continue
            if name is not None and (i.name or "") != name:
                continue
            if cls is not None and i.class_name != cls:
                continue
        except Exception:  # noqa: BLE001
            continue
        out.append(el)
    return out


def wait_find(parent_fn: Callable[[], BaseWrapper], timeout: float, what: str, **crit) -> BaseWrapper:
    return wait_until(lambda: find(parent_fn(), **crit), timeout, what)


def invoke(el: BaseWrapper, what: str) -> None:
    """Invoke a button/menu item through UIA patterns (no mouse coordinates)."""
    log.info("invoke %s [aid=%s name=%s]", what, el.element_info.automation_id, el.element_info.name)
    if not el.is_enabled():
        raise DialuxUIError(f"Controle '{what}' está desabilitado.")
    iface = el.iface_invoke if _has(el, "iface_invoke") else None
    if iface is not None:
        iface.Invoke()
        return
    if _has(el, "iface_toggle"):
        el.iface_toggle.Toggle()
        return
    if _has(el, "iface_selection_item"):
        el.iface_selection_item.Select()
        return
    if _has(el, "iface_expand_collapse"):
        el.iface_expand_collapse.Expand()
        return
    raise DialuxUIError(f"Controle '{what}' não expõe padrão UIA de acionamento (Invoke/Toggle/Select).")


def _has(el: BaseWrapper, iface: str) -> bool:
    try:
        return getattr(el, iface) is not None
    except Exception:  # noqa: BLE001
        return False


def set_text(el: BaseWrapper, text: str, what: str) -> None:
    log.info("set_text %s = %r", what, text)
    if _has(el, "iface_value"):
        el.iface_value.SetValue(text)
    else:
        raise DialuxUIError(f"Campo '{what}' não aceita ValuePattern.")
    got = get_text(el)
    if got.strip() != text.strip():
        raise DialuxUIError(f"Campo '{what}': escrevi {text!r} mas li {got!r}.")


def set_text_win32(el: BaseWrapper, text: str, what: str) -> None:
    """Write into a native Win32 edit by messages sent to that control (no focus, no physical keyboard).

    The text is cleared with WM_SETTEXT and then sent as WM_CHAR messages: the Windows save dialog
    ignores a bare WM_SETTEXT (and ValuePattern) and would keep its default file name.
    """
    import win32con
    import win32gui

    hwnd = el.handle
    if not hwnd:
        raise DialuxUIError(f"Campo '{what}' não tem janela Win32 (mensagens indisponíveis).")
    EM_SETSEL = 0x00B1
    log.info("WM_CHAR %s = %r", what, text)

    def caret_end():
        n = len(get_text(el))
        win32gui.SendMessage(hwnd, EM_SETSEL, n, n)

    # Typing every character lets the dialog's autocomplete move the caret mid-way (seen: the text came out
    # rotated). So: set all but the last character at once, put the caret at the end and type only the last
    # character (this is what makes the save dialog take the name), then verify; one fallback variant.
    attempts = (
        lambda: (win32gui.SendMessage(hwnd, win32con.WM_SETTEXT, 0, text[:-1]), caret_end(),
                 win32gui.SendMessage(hwnd, win32con.WM_CHAR, ord(text[-1]), 0)),
        lambda: (win32gui.SendMessage(hwnd, win32con.WM_SETTEXT, 0, text + " "), caret_end(),
                 win32gui.SendMessage(hwnd, win32con.WM_CHAR, 8, 0)),  # type a space, then backspace
    )
    got = ""
    for attempt in attempts:
        attempt()
        time.sleep(0.3)
        got = get_text(el)  # GetWindowText does not read another process's edit content
        if got.strip() == text.strip():
            return
        log.warning("campo %s: escrevi %r e li %r; tentando outra forma", what, text, got)
    raise DialuxUIError(f"Campo '{what}': escrevi {text!r} mas li {got!r}.")


def get_text(el: BaseWrapper) -> str:
    if _has(el, "iface_value"):
        try:
            return el.iface_value.CurrentValue or ""
        except Exception:  # noqa: BLE001
            pass
    return el.window_text() or ""


def top_windows() -> list[BaseWrapper]:
    """Visible top-level windows of the DIALux process (fast, via EnumWindows); main window first."""
    import win32gui
    import win32process

    main = main_window()
    pid = main.process_id()
    hwnds = []

    def cb(h, _):
        if h != main.handle and win32gui.IsWindowVisible(h) and win32process.GetWindowThreadProcessId(h)[1] == pid:
            hwnds.append(h)

    win32gui.EnumWindows(cb, None)
    return [main] + [_wrap_hwnd(h) for h in hwnds]


def find_any(**crit) -> BaseWrapper | None:
    """find() over the main window and the other top-level windows of DIALux (popups may be either)."""
    for w in top_windows():
        el = find(w, **crit)
        if el is not None:
            return el
    return None


def find_all_any(**crit) -> list[BaseWrapper]:
    out = []
    for w in top_windows():
        out.extend(find_all(w, **crit))
    return out


def windows_of_dialux() -> list[BaseWrapper]:
    out = []
    for pid in _process_ids():
        out.extend(Desktop(backend="uia").windows(process=pid))
    return out


def dump(el: BaseWrapper, max_depth: int = 12) -> list[str]:
    lines: list[str] = []

    def walk(e, d):
        i = e.element_info
        lines.append(f"{'  ' * d}[{i.control_type}] name={(i.name or '')[:80]!r} aid={i.automation_id!r} "
                     f"cls={i.class_name!r} enabled={i.enabled}")
        if d < max_depth:
            try:
                for c in e.children():
                    walk(c, d + 1)
            except Exception:  # noqa: BLE001
                pass

    walk(el, 0)
    return lines


def texts(el: BaseWrapper) -> Iterable[str]:
    for t in find_all(el, ctype="Text"):
        n = t.element_info.name
        if n:
            yield n
