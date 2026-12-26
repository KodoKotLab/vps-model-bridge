"""Small movable Claude quota meter, only for the separate Desktop profile."""
import ctypes as ct
from ctypes import wintypes as wt
import datetime as dt
from decimal import Decimal
import json
from contextlib import closing
from pathlib import Path
import queue
import sqlite3
import sys
import threading
import time
import tkinter as tk
import tomllib
import winreg

import win32api
import win32con as wc
import win32event
import win32gui as gui
import win32process as process


sys.path.insert(0, str(Path(__file__).resolve().parent))
from gateway import GatewayError, read_snapshot

ROOT = Path(__file__).resolve().parent / ".local"
PROFILE = ROOT / "profile"
DATA = ROOT / "runtime" / "limits"
MSK = dt.timezone(dt.timedelta(hours=3), "МСК")
WINDOWS = (("five_hour", "5 ч", "5 часов"), ("seven_day", "7 д", "7 дней"))
POLL_SECONDS = 300
QUOTA_TITLE = "Лимиты Claude"
STALE_SECONDS = 900
DASH = "—"
TRANS = "#010203"
DARK = dict(bg="#333333", hover="#404040", edge="#535353", panel="#292929",
            text="#f4f4f4", sub="#bdbdbd", track="#474747", blue="#9dcaff",
            green="#69d79b", yellow="#f9ca63", red="#ff837d", gray="#aaaeb5")
LIGHT = dict(bg="#ffffff", hover="#f4f5f6", edge="#dbdcdd", panel="#ffffff",
             text="#222327", sub="#60646a", track="#eaebed", blue="#096acf",
             green="#087947", yellow="#9e6400", red="#bf3232", gray="#727781")


def moscow_time(value):
    if type(value) is not int or not 0 < value <= 253402289000:
        return None
    try:
        return dt.datetime.fromtimestamp(value, MSK)
    except (OSError, OverflowError, ValueError):
        # Windows can reject dates within the protocol's numeric range.
        return None


def now_msk(unix, full=True):
    stamp = moscow_time(unix)
    return stamp.strftime("%d.%m.%Y %H:%M:%S" if full else "%d.%m %H:%M") if stamp else DASH


def valid_ts(value):
    return value if moscow_time(value) is not None else None


def normalize(data):
    if not isinstance(data, dict) or not any(k in data for k, _, _ in WINDOWS):
        raise ValueError("Invalid snapshot")
    result = {"updated_at": valid_ts(data.get("updated_at"))}
    for key, _, _ in WINDOWS:
        item = data.get(key)
        item = item if isinstance(item, dict) else {}
        number = item.get("used_percentage")
        if (type(number) not in (int, float, Decimal) or not Decimal(str(number)).is_finite()
                or not 0 <= number <= 100):
            used = None
        else:
            used = Decimal(str(number)).quantize(Decimal("0.01"))
        result[key] = (used, valid_ts(item.get("resets_at")))
    return result


def display_info(snapshot, now, problem=None):
    updated = snapshot.get("updated_at")
    if problem:
        state = problem
    elif not updated or updated > now + 60:
        state = "Время снимка неизвестно"
    elif now - updated > STALE_SECONDS:
        state = "Снимок устарел"
    else:
        state = ""
    items = []
    for key, short, name in WINDOWS:
        used, reset = snapshot.get(key, (None, None))
        if reset and reset <= now:
            used = None
            if not state:
                state = "Ожидается новый снимок"
        left = None if used is None else Decimal(100) - used
        tone = "gray" if left is None else "green" if left > 50 else "yellow" if left >= 20 else "red"
        items.append((short, name, used, left, reset, tone))
    return state, items


def percent(value):
    if value is None:
        return DASH
    return format(value, ".2f").rstrip("0").rstrip(".").replace(".", ",") + "%"


def countdown(reset, now):
    if not reset or reset <= now:
        return DASH
    days, sec = divmod(int(reset - now), 86400)
    hours, sec = divmod(sec, 3600)
    minutes, sec = divmod(sec, 60)
    return (f"{days} д " if days else "") + f"{hours:02}:{minutes:02}:{sec:02}"


def read_usage():
    try:
        return normalize(read_snapshot()), ""
    except GatewayError as error:
        return {}, str(error)


def completed_turns(database):
    # Only the numeric completion markers in this profile. No transcript or prompt is read.
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.15)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        return db.execute("SELECT COUNT(*), MAX(id), MAX(final_agent_ordinal) "
                          "FROM turns WHERE final_agent_ordinal IS NOT NULL").fetchone()


class Watcher:
    def __init__(self):
        self.observed = {}
        self.started = False

    def changed(self):
        try:
            files = set(PROFILE.glob("turn_metadata_*.sqlite"))
        except OSError:
            return False
        # A new database can coexist with the old one and reuse its turn IDs.
        for removed in self.observed.keys() - files:
            del self.observed[removed]
        changed = False
        for db in files:
            previous, marker = self.observed.get(db, (None, None))
            try:
                wal = db.with_name(db.name + "-wal")
                info = db.stat()
                log = wal.stat() if wal.exists() else None
            except OSError:
                continue
            identity = (info.st_dev, info.st_ino)
            stamp = (identity, info.st_mtime_ns, info.st_size, (log.st_mtime_ns, log.st_size) if log else None)
            if stamp == previous and marker is not None:
                continue
            try:
                current = completed_turns(db)
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", 0) & 0xff
                if not self.started and code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    # Retry a locked startup database even if its timestamp stays unchanged.
                    # A missing table is different: its first completed turn still counts.
                    self.observed[db] = stamp, None
                continue
            except (OSError, sqlite3.Error, ValueError):
                continue
            self.observed[db] = stamp, current
            if not self.started or not current[0] or (marker is None and stamp == previous):
                continue
            if previous is None or previous[0] != identity or current != marker:
                changed = True
        self.started = True
        return changed


def theme():
    try:
        with (PROFILE / "config.toml").open("rb") as f:
            setting = tomllib.load(f).get("desktop", {}).get("appearanceTheme")
        if setting in ("light", "dark"):
            return LIGHT if setting == "light" else DARK
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as h:
            return LIGHT if winreg.QueryValueEx(h, "AppsUseLightTheme")[0] else DARK
    except Exception:
        return DARK


def save(name, value):
    try:
        tmp = DATA / (name + ".new")
        tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        tmp.replace(DATA / name)
    except OSError:
        pass


def initial_offset():
    try:
        pair = json.loads((DATA / "position.json").read_text(encoding="utf-8"))
        if len(pair) == 2 and all(type(n) is int and abs(n) <= 8192 for n in pair):
            return tuple(pair)
    except (OSError, TypeError, ValueError):
        pass
    return 0, 0


def locate(rect, scale, size, offset):
    left, top, right, bottom = rect
    width, height = (right - left) / scale, (bottom - top) / scale
    # Match the centered composer and leave a margin to the left of the model name.
    sidebar = 318 if width >= 1100 else 0
    edge = min(width - 22, (width + sidebar) / 2 + 460)
    if width < 800:
        x = max(10, edge - size - 268)
        y = height - 90
    else:
        x = edge - size - 306
        y = height - 60
    x = max(8, min(width - size - 8, x + offset[0]))
    y = max(8, min(height - 35, y + offset[1]))
    return left + round(x * scale), top + round(y * scale)


class Meter:
    HEIGHT, WIDTH, PANEL, DETAILS = 28, 166, 344, 276

    def __init__(self, pid, handle):
        self.pid, self.handle = pid, handle
        self.win = w = tk.Tk()
        w.withdraw()
        w.title("VPS Model Bridge · Лимиты")
        w.overrideredirect(True)
        w.configure(background=TRANS)
        w.attributes("-transparentcolor", TRANS)
        w.attributes("-topmost", True)
        self.canvas = c = tk.Canvas(w, background=TRANS, highlightthickness=0, borderwidth=0)
        c.pack(fill="both", expand=True)
        for event, handler in (("<ButtonPress-1>", self.press), ("<B1-Motion>", self.drag),
                               ("<ButtonRelease-1>", self.release), ("<Button-3>", self.reset),
                               ("<Enter>", self.enter), ("<Leave>", self.leave)):
            c.bind(event, handler)
        self.offset = initial_offset()
        self.colors = theme()
        self.host = self.hwnd = self.bounds = self.pressed = self.stamp = None
        self.info = self.hover = self.moved = self.busy = False
        self.position = self.bar = self.card = (0, 0)
        self.scale = 1.0
        self.snapshot, self.problem, self.checked = {}, "Обновление…", None
        self.result = queue.SimpleQueue()
        self.next_query = self.next_watch = self.next_theme = self.hide_at = 0
        self.visible = False
        self.watcher = Watcher()
        self.watcher.changed()
        self.reason = "startup"
        self.last_error = 0
        self.win.report_callback_exception = self.on_error
        self.tick()

    def on_error(self, kind, value, tb):
        # Log only the class of an unexpected exception, never exception contents.
        self.last_error += 1
        save("status.json", {"state": "error", "kind": kind.__name__})
        if self.last_error >= 4:
            self.win.destroy()
        else:
            self.win.after(1200, self.tick)

    def start_fetch(self):
        if self.busy:
            return
        self.busy = True
        self.next_query = time.monotonic() + POLL_SECONDS
        self.stamp = None
        def fetch():
            try:
                payload, error = read_usage()
            except FileNotFoundError:
                payload, error = {}, "Нет переменной ключа"
            except Exception:
                payload, error = {}, "Сервер недоступен"
            self.result.put((payload, error))
        threading.Thread(target=fetch, daemon=True).start()

    def consume(self):
        try:
            payload, error = self.result.get_nowait()
        except queue.Empty:
            return
        self.busy = False
        self.problem, self.checked = error, int(time.time())
        if not error:
            self.snapshot = payload
        if error:
            self.next_query = min(self.next_query, time.monotonic() + 60)
        save("status.json", {"state": "retry" if error else "ok", "checked_at": self.checked,
                             "updated_at": self.snapshot.get("updated_at"), "trigger": self.reason,
                             "visible": self.visible, "profile_pid": self.pid})
        self.reason = "timer"
        self.stamp = None

    def frame(self):
        # Only the outer frame of the launcher process is used, never window text or controls.
        try:
            h = gui.GetForegroundWindow()
            if not h:
                return None
            if h == self.hwnd:
                h = self.host
            if not h or process.GetWindowThreadProcessId(h)[1] != self.pid:
                return None
            if not gui.IsWindowVisible(h) or gui.IsIconic(h) or gui.GetWindow(h, wc.GW_OWNER):
                return None
            a, b, x, y = gui.GetClientRect(h)
            scale = (ct.windll.user32.GetDpiForWindow(wt.HWND(h)) or 96) / 96.0
            if x < scale * 510 or y < scale * 390:
                return None
            self.host = h
            return (*gui.ClientToScreen(h, (a, b)), *gui.ClientToScreen(h, (x, y))), scale
        except (OSError, gui.error):
            return None

    def hide(self):
        if self.visible:
            self.win.withdraw()
            self.visible = self.info = self.hover = False
            self.pressed = self.bounds = self.stamp = None

    def place(self, rect):
        scale = self.scale
        x, y = locate(rect, scale, self.WIDTH, self.offset)
        self.position = (x, y)
        left, top = x, y
        bw, bh = self.px(self.WIDTH), self.px(self.HEIGHT)
        width, height = bw, bh
        if self.info:
            width, height = self.px(self.PANEL), bh + self.px(self.DETAILS + 7)
            left = max(rect[0] + self.px(5), min(x + bw - width, rect[2] - width - self.px(5)))
            if y - self.px(self.DETAILS + 7) > rect[1]:
                top = y - self.px(self.DETAILS + 7)
            self.card = (0, 0 if y != top else self.HEIGHT + 7)
        self.bar = (round((x - left) / scale), round((y - top) / scale))
        geometry = (left, top, width, height)
        if self.bounds == geometry and self.visible:
            return
        if self.bounds is None or self.bounds[2:] != geometry[2:] or not self.visible:
            self.win.geometry(f"{width}x{height}+{max(0,left)}+{max(0,top)}")
            self.win.update_idletasks()
            self.hwnd = gui.GetAncestor(self.win.winfo_id(), wc.GA_ROOT)
            style = gui.GetWindowLong(self.hwnd, wc.GWL_EXSTYLE)
            gui.SetWindowLong(self.hwnd, wc.GWL_EXSTYLE, style | wc.WS_EX_NOACTIVATE | wc.WS_EX_TOOLWINDOW)
            if not self.visible:
                self.win.deiconify()
                self.win.update_idletasks()
        gui.SetWindowPos(self.hwnd, wc.HWND_TOPMOST, left, top, width, height,
                         wc.SWP_NOACTIVATE | wc.SWP_SHOWWINDOW)
        self.bounds = geometry
        self.stamp = None
        self.visible = True

    def px(self, n):
        return round(n * self.scale)

    def box(self, x, y, w, h, r, color, outline=None):
        r = min(r, w/2, h/2)
        pts = [x+r,y, x+w-r,y, x+w,y, x+w,y+r, x+w,y+h-r, x+w,y+h,
               x+w-r,y+h, x+r,y+h, x,y+h, x,y+h-r, x,y+r, x,y]
        self.canvas.create_polygon(*[self.px(n) for n in pts], fill=color, outline=outline or "",
                                    smooth=True, splinesteps=20, width=1)

    def text(self, x, y, label, size=13, tone="text", bold=False, anchor="w"):
        self.canvas.create_text(self.px(x), self.px(y), text=label, anchor=anchor,
                                font=("Segoe UI Semibold" if bold else "Segoe UI", -self.px(size)),
                                fill=self.colors[tone])

    def draw(self, now):
        state, rows = display_info(self.snapshot, now, self.problem)
        stamp = (now if self.info else now // 20, state, self.info, self.hover, self.busy, self.bar, self.scale)
        if stamp == self.stamp:
            return
        self.stamp = stamp
        self.canvas.delete("all")
        p = self.colors
        x, y = self.bar
        self.box(x+0.5,y+0.5,self.WIDTH-1,self.HEIGHT-1,13,p["hover" if self.hover else "bg"],p["edge"])
        for i, (short, _, used, left, reset, tone) in enumerate(rows):
            col = x + 7 + i*82
            self.text(col+1, y+13.5, short, 12, "sub")
            self.text(col+68, y+13.5, percent(left), 13, tone, True, "e")
        self.text(x+82, y+13.5, "!" if state and not self.busy else "·", 15,
                  "yellow" if state else "gray", True, "center")
        if not self.info:
            return
        x, y = self.card
        self.box(x+.5,y+.5,self.PANEL-1,self.DETAILS-1,15,p["panel"],p["edge"])
        self.text(x+16, y+24, QUOTA_TITLE, 16, bold=True)
        self.box(x+232, y+9, 97, 30, 9, p["hover"], p["edge"])
        self.text(x+280, y+24, "Проверяю…" if self.busy else "Обновить", 13, "blue", True, "center")
        for i, (_, name, used, left, reset, tone) in enumerate(rows):
            yy = y+63+i*86
            self.text(x+16,yy,name,15,bold=True)
            self.text(x+328,yy,percent(left)+" осталось" if left is not None else "Нет данных",15,tone,True,"e")
            self.box(x+16,yy+16,312,5,2.5,p["track"])
            if left:
                self.box(x+16,yy+16,max(2,312*float(left)/100),5,2.5,p[tone])
            self.text(x+16,yy+36,"Использовано "+percent(used),12,"sub")
            self.text(x+328,yy+36,"Через "+countdown(reset,now) if reset and reset>now else DASH,12,"sub",False,"e")
            self.text(x+16,yy+54,"Сброс "+(now_msk(reset)+" МСК" if reset else DASH),12,"sub")
        self.box(x+16,y+221,312,1,0,p["edge"])
        self.text(x+16, y+238, "Снимок "+now_msk(self.snapshot.get("updated_at"),False)+" МСК", 12,"sub")
        self.text(x+328,y+238,state or "Актуально",12,"yellow" if state else "green",True,"e")
        self.text(x+16,y+259,"Перетащите для перемещения",11,"sub")
        self.text(x+328,y+259,"Вернуть на место",12,"blue",False,"e")

    def hit(self, event):
        x, y = event.x / self.scale, event.y / self.scale
        if self.bar[0] <= x < self.bar[0] + self.WIDTH and self.bar[1] <= y < self.bar[1] + self.HEIGHT:
            return "bar"
        if self.info:
            x, y = x - self.card[0], y - self.card[1]
            if 230 <= x <= 333 and 5 <= y <= 43:
                return "refresh"
            if 207 <= x <= 335 and 244 <= y <= 273:
                return "reset"
        return "panel"

    def press(self, event):
        self.pressed = (self.hit(event), win32api.GetCursorPos(), self.position)
        self.moved = False
        self.hide_at = 0

    def drag(self, event):
        if not self.pressed or self.pressed[0] != "bar":
            return
        (_, (sx, sy), (left, top)) = self.pressed
        x, y = win32api.GetCursorPos()
        dx, dy = x-sx, y-sy
        if not self.moved and abs(dx)+abs(dy) < self.px(4):
            return
        frame = self.frame()
        if not frame:
            return
        rect, scale = frame
        self.moved, self.info = True, False
        ax, ay = locate(rect, scale, self.WIDTH, (0,0))
        self.offset = (round((left+dx-ax)/scale), round((top+dy-ay)/scale))
        self.place(rect)
        self.draw(int(time.time()))

    def release(self, event):
        if not self.pressed:
            return
        part = self.pressed[0]
        self.pressed = None
        if self.moved:
            save("position.json", self.offset)
        elif self.hit(event) == part:
            if part == "bar":
                self.info = not self.info
            elif part == "refresh" and not self.busy:
                self.reason = "manual"
                self.start_fetch()
            elif part == "reset":
                self.reset(event)
        self.stamp = None

    def enter(self, event):
        self.hover = True
        self.hide_at = 0
        self.canvas.configure(cursor="hand2")

    def leave(self, event):
        self.hover = False
        self.hide_at = time.monotonic() + 0.6

    def reset(self, event):
        self.info = False
        self.offset = (0,0)
        save("position.json", self.offset)
        self.stamp = None

    def tick(self):
        if win32event.WaitForSingleObject(self.handle, 0) != win32event.WAIT_TIMEOUT:
            self.win.destroy()
            return
        t = time.monotonic()
        if t >= self.next_theme:
            self.colors = theme()
            self.next_theme = t + 15
            self.stamp = None
        if t >= self.next_watch:
            self.next_watch = t + 1.5
            if self.watcher.changed():
                self.reason = "turn"
                self.next_query = min(self.next_query, t + 0.8)
        self.consume()
        if not self.busy and t >= self.next_query:
            self.start_fetch()
        if self.info and self.hide_at and t > self.hide_at and not self.pressed and not self.hover:
            self.info = False
            self.hide_at = 0
        view = self.frame()
        if view:
            rect, self.scale = view
            self.place(rect)
            self.draw(int(time.time()))
        else:
            self.hide()
        self.last_error = 0
        self.win.after(95 if view else 280, self.tick)


def main(pid):
    DATA.mkdir(parents=True, exist_ok=True)
    guard = win32event.CreateMutex(None, False, "Local\\VPSModelBridgeMeter_" + str(pid))
    if win32api.GetLastError() == 183:
        return
    try:
        try:
            ct.windll.user32.SetProcessDpiAwarenessContext(ct.c_void_p(-4))
        except AttributeError:
            ct.windll.user32.SetProcessDPIAware()
        # A process handle stays tied to the same instance even when Windows later reuses its PID.
        handle = win32api.OpenProcess(wc.SYNCHRONIZE, False, pid)
        if win32event.WaitForSingleObject(handle, 0) != win32event.WAIT_TIMEOUT:
            return
        meter = Meter(pid, handle)
        meter.win.mainloop()
    except Exception as exc:
        save("status.json", {"state":"error", "kind":type(exc).__name__})
        raise
    finally:
        guard.Close()


if __name__ == "__main__":
    main(int(sys.argv[1]))
