#!/usr/bin/env python3
"""Server 1 Chạm — giao diện hiện đại vẽ trực tiếp trên Canvas.

Vì sao dùng Canvas thay vì tạo hàng chục widget con?
Trên XWayland (GNOME Wayland), mỗi widget Tk/CustomTkinter mới là một cửa sổ X
và việc tạo/di chuyển chúng rất chậm (hàng trăm ms mỗi widget), gây cảnh
"lúc mất lúc hiện". Canvas chỉ là một cửa sổ X duy nhất; mọi thẻ, nút, chữ,
icon đều là item vẽ bên trong nên khởi động nhanh, cập nhật tức thì và không
bao giờ nhấp nháy.

Chạy: python3 app_ctk.py
Lõi quản lý tiến trình dùng chung với app.py, cấu hình giữ nguyên.
"""
import math
import os
import queue
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox

import app as core
from app import (ProcessManager, ServerCard, load_cards, save_cards,
                 port_in_use, guess_command, fmt_uptime, ERROR_RE,
                 MAX_LOG_LINES, UiBridge, validate_card_form,
                 filter_sort_cards, import_cards, export_cards)

# Bảng màu: nền sâu, thẻ nổi nhẹ, điểm nhấn xanh, trạng thái rõ ràng
BG = "#171c26"
PANEL = "#1e2431"
CARD = "#262f42"
CARD_SEL = "#1e3a5f"
BORDER = "#333d52"
TEXT = "#fafafa"
MUTED = "#9aa7bd"
GREEN = "#22c55e"
GREEN_H = "#16a34a"
RED = "#ef4444"
RED_H = "#dc2626"
GREY = "#475069"
ACCENT = "#fafafa"
ACCENT_H = "#e4e4e7"
YELLOW = "#f59e0b"
LOG_BG = "#12161f"
FONT = "DejaVu Sans"
MONO = "DejaVu Sans Mono"
STATUS = {
    "running": ("● Đang chạy", GREEN),
    "crashed": ("● Đã chết / lỗi", RED),
    "stopped": ("● Đã dừng", MUTED),
}
SEARCH_PH = "Tìm kiếm server..."


def _rr_points(x0, y0, x1, y1, r, n=8):
    """Điểm của hình chữ nhật bo góc."""
    if r <= 0:
        return [x0, y0, x1, y0, x1, y1, x0, y1]
    r = min(r, abs(x1 - x0) / 2.0, abs(y1 - y0) / 2.0)
    pts = []
    corners = ((x1 - r, y0 + r, -90), (x1 - r, y1 - r, 0),
               (x0 + r, y1 - r, 90), (x0 + r, y0 + r, 180))
    for cx, cy, a0 in corners:
        for i in range(n + 1):
            a = math.radians(a0 + 90 * i / n)
            pts.extend((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def _rr(canvas, x0, y0, x1, y1, r, **kw):
    return canvas.create_polygon(
        _rr_points(x0, y0, x1, y1, r), **kw)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Server 1 Chạm")
        self.geometry("1120x720")
        self.minsize(920, 580)
        self.configure(bg=BG)
        self.pm = ProcessManager()
        self.cards = load_cards()
        warning = core.last_load_warning
        self.selected = self.cards[0].id if self.cards else None
        self.search = ""
        self.tick = 0
        self.ui = UiBridge()
        self._closing = False
        self._closed = False
        self._photos = {}
        self._fonts = {}
        self._list_items = {}
        self._detail_uptime = None
        self._list_sig = None
        self._detail_sig = None
        self._last_statuses = {}
        self._W = 1120
        self._H = 720
        self._list_w = 330
        self._list_h = 500
        self._scroll = 0
        self._search_ph = False
        self._dlg = None
        self._dialog_open = False
        self._poll_id = None

        self.canvas = tk.Canvas(self, bg=BG, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)

        self.search_var = tk.StringVar(value="")
        self.search_entry = tk.Entry(
            self.canvas, textvariable=self.search_var, bg=LOG_BG, fg=TEXT,
            insertbackground=TEXT, relief="flat", bd=0, highlightthickness=0,
            font=(FONT, 13))
        self.search_entry.bind("<FocusIn>", self._search_focus_in)
        self.search_entry.bind("<FocusOut>", self._search_focus_out)
        self._search_win = self.canvas.create_window(
            44, 122, window=self.search_entry, width=302, height=30,
            anchor="nw")

        self.list_canvas = tk.Canvas(
            self.canvas, bg=PANEL, highlightthickness=0, bd=0)
        self._list_win = self.canvas.create_window(
            30, 166, window=self.list_canvas, width=330, height=500,
            anchor="nw")

        self.log_text = tk.Text(
            self.canvas, bg=LOG_BG, fg="#c9d1d9", insertbackground=TEXT,
            relief="flat", bd=0, highlightthickness=0, wrap="none",
            font=(MONO, 11), padx=10, pady=8, state="disabled",
            selectbackground="#334155", selectforeground=TEXT)
        self.log_text.tag_config("err", foreground="#ff7b72")
        self.log_text.tag_config("app", foreground="#79b8ff")
        self._log_win = self.canvas.create_window(
            414, 360, window=self.log_text, width=680, height=230,
            anchor="nw")

        self.search_var.trace_add("write", self._on_search_var)
        self._show_search_placeholder()

        self.canvas.bind("<Configure>", self._on_configure)
        self.bind_all("<MouseWheel>", self._on_mousewheel, add="+")
        self.bind_all("<Button-4>", self._on_mousewheel, add="+")
        self.bind_all("<Button-5>", self._on_mousewheel, add="+")
        self.protocol("WM_DELETE_WINDOW", self.on_close)

        self.refresh(force=True)
        if self.selected:
            self.show_log(self.selected)
        self._poll_id = self.after(250, self.poll)
        if warning:
            self.after(300, lambda: self._warn("Cấu hình", warning))

    # ---------------------------------------------------------- tiện ích vẽ
    def _font(self, family, size, weight="normal"):
        key = (family, size, weight)
        f = self._fonts.get(key)
        if f is None:
            f = tkfont.Font(family=family, size=size, weight=weight)
            self._fonts[key] = f
        return f

    def _text_w(self, text, size=13, weight="normal", family=FONT):
        return self._font(family, size, weight).measure(text)

    def _fit_text(self, text, maxw, size=13, weight="normal", family=FONT):
        f = self._font(family, size, weight)
        if f.measure(text) <= maxw:
            return text
        ell = "…"
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if f.measure(text[:mid] + ell) <= maxw:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo] + ell

    def _icon(self, name, size=16):
        key = (name, size)
        if key in self._photos:
            return self._photos[key]
        photo = None
        path = Path(__file__).parent / "icons" / f"{name}.png"
        try:
            from PIL import Image, ImageTk
            if path.exists():
                im = Image.open(path).convert("RGBA")
                resample = getattr(Image, "Resampling", Image).LANCZOS
                im = im.resize((size, size), resample)
                photo = ImageTk.PhotoImage(im)
        except Exception:
            photo = None  # thiếu Pillow thì bỏ icon, app vẫn chạy
        self._photos[key] = photo
        return photo

    def _warn(self, title, message):
        messagebox.showwarning(title, message, parent=self)

    # ---------------------------------------------------------- tìm kiếm
    def _show_search_placeholder(self):
        self._search_ph = True
        self.search_entry.configure(fg=MUTED)
        self.search_var.set(SEARCH_PH)

    def _search_focus_in(self, _e=None):
        if self._search_ph:
            self._search_ph = False
            self.search_entry.configure(fg=TEXT)
            self.search_var.set("")

    def _search_focus_out(self, _e=None):
        if not self.search_var.get():
            self._show_search_placeholder()

    def _on_search_var(self, *_a):
        if self._search_ph and self.search_var.get() == SEARCH_PH:
            return
        if self._search_ph:
            self._search_ph = False
            self.search_entry.configure(fg=TEXT)
        self.search = self.search_var.get()
        self.refresh()

    # ---------------------------------------------------------- bố cục & vẽ
    def _on_configure(self, event):
        if event.width < 100 or event.height < 100:
            return
        if event.width != self._W or event.height != self._H:
            self._W = event.width
            self._H = event.height
            self.refresh(force=True)

    def _layout_windows(self):
        W, H = self._W, self._H
        self._list_w = 330
        self._list_h = max(80, H - 30 - 166)
        self.canvas.coords(self._search_win, 44, 122)
        self.canvas.itemconfigure(self._search_win, width=302, height=30)
        self.canvas.coords(self._list_win, 30, 166)
        self.canvas.itemconfigure(
            self._list_win, width=self._list_w, height=self._list_h)

    def _on_mousewheel(self, event):
        try:
            w = self.winfo_containing(event.x_root, event.y_root)
        except Exception:
            w = None
        num = getattr(event, "num", None)
        if num == 4:
            step = -1
        elif num == 5:
            step = 1
        else:
            d = getattr(event, "delta", 0)
            step = -1 if d > 0 else (1 if d < 0 else 0)
        if step == 0:
            return None
        if w is self.list_canvas:
            self._scroll_by(step)
            return "break"
        if w is self.log_text:
            return None  # để Text tự cuộn theo binding mặc định
        return None

    def _max_scroll(self):
        n = len(self.sorted_cards())
        content = 98 * n + 2 if n else 0
        return max(0, content - self._list_h)

    def _scroll_by(self, step):
        new = max(0, min(self._max_scroll(), self._scroll + step * 45))
        if new != self._scroll:
            self._scroll = new
            self._draw_list(self._last_statuses)

    def _button_on(self, c, tag, x0, y0, x1, y1, label, bg, hover, fg, cmd,
                   icon=None, icon_size=16, font_size=13, radius=8,
                   enabled=True, outline="", width=1, base_tags=("ui",),
                   weight="bold"):
        t = f"btn_{tag}"
        tags = tuple(base_tags) + (t,)
        poly = _rr(c, x0, y0, x1, y1, radius, fill=bg,
                   outline=outline or "",
                   width=width if outline else 0, tags=tags)

        def on_click(_e, en=enabled, cb=cmd):
            if en:
                cb()
            return "break"

        def on_enter(_e, en=enabled, pid=poly, h=hover, cv=c):
            if en:
                cv.itemconfigure(pid, fill=h)
                cv.configure(cursor="hand2")

        def on_leave(_e, en=enabled, pid=poly, b=bg, cv=c):
            if en:
                cv.itemconfigure(pid, fill=b)
                cv.configure(cursor="")

        c.tag_bind(t, "<Button-1>", on_click)
        c.tag_bind(t, "<Enter>", on_enter)
        c.tag_bind(t, "<Leave>", on_leave)

        cy = (y0 + y1) / 2.0
        cx = (x0 + x1) / 2.0
        tw = self._text_w(label, font_size, weight)
        photo = self._icon(icon, icon_size) if icon else None
        font_spec = (FONT, font_size, weight)
        if photo is not None:
            content_w = icon_size + 6 + tw
            left = cx - content_w / 2.0
            c.create_image(left + icon_size / 2.0, cy, image=photo, tags=tags)
            c.create_text(left + icon_size + 6, cy, text=label, fill=fg,
                          font=font_spec, anchor="w", tags=tags)
        else:
            c.create_text(cx, cy, text=label, fill=fg, font=font_spec,
                          anchor="center", tags=tags)
        return poly

    def _open_url(self, url):
        webbrowser.open(url)
        return "break"

    def _redraw_main(self, statuses):
        c = self.canvas
        c.delete("ui")
        c.configure(cursor="")
        self._detail_uptime = None
        W, H = self._W, self._H

        # Header
        photo = self._icon("server", 34)
        if photo is not None:
            c.create_image(37, 38, image=photo, tags=("ui",))
        c.create_text(66, 30, text="Server 1 Chạm", fill=TEXT,
                      font=(FONT, 22, "bold"), anchor="w", tags=("ui",))
        c.create_text(66, 54, text="bấm là chạy, khỏi cd, khỏi gõ lệnh",
                      fill=MUTED, font=(FONT, 13), anchor="w", tags=("ui",))
        x1 = W - 20
        add_x0 = x1 - 148
        self._button_on(c, "add", add_x0, 18, x1, 56, "Thêm server",
                        ACCENT, ACCENT_H, "#18181b",
                        lambda: self.edit_dialog(None), icon="plus")
        x1 = add_x0 - 8
        imp_x0 = x1 - 102
        self._button_on(c, "import", imp_x0, 18, x1, 56, "Nhập",
                        CARD, CARD_SEL, TEXT, self.do_import,
                        icon="download", outline=BORDER)
        x1 = imp_x0 - 8
        exp_x0 = x1 - 102
        self._button_on(c, "export", exp_x0, 18, x1, 56, "Xuất",
                        CARD, CARD_SEL, TEXT, self.do_export,
                        icon="upload", outline=BORDER)

        # Panels
        _rr(c, 20, 80, 370, H - 20, 10, fill=PANEL, outline=BORDER,
            width=1, tags=("ui",))
        rx0, ry0, rx1, ry1 = 384, 80, W - 20, H - 20
        _rr(c, rx0, ry0, rx1, ry1, 10, fill=PANEL, outline=BORDER,
            width=1, tags=("ui",))
        c.create_text(38, 104, text="SERVER CỦA TÔI", fill=MUTED,
                      font=(FONT, 11, "bold"), anchor="w", tags=("ui",))
        _rr(c, 36, 118, 354, 158, 8, fill=LOG_BG, outline=BORDER,
            width=1, tags=("ui",))

        card = self.selected_card()
        if not card:
            c.create_text(rx0 + 20, ry0 + 34, text="Chưa có server nào",
                          fill=TEXT, font=(FONT, 24, "bold"), anchor="w",
                          tags=("ui",))
            c.create_text(rx0 + 20, ry0 + 78,
                          text="Bấm ＋ Thêm server để tạo thẻ đầu tiên.",
                          fill=MUTED, font=(FONT, 13), anchor="w",
                          tags=("ui",))
            bottom_y = ry0 + 100
        else:
            st = statuses.get(card.id) if statuses else None
            if st is None:
                st = self.pm.status(card)
            rs = self.pm.get(card)
            bottom_y = self._draw_detail(card, st, rs, rx0, ry0, rx1, ry1)
        self._draw_log_area(rx0, rx1, ry1, bottom_y, bool(card))

    def _draw_detail(self, card, st, rs, rx0, ry0, rx1, ry1):
        c = self.canvas
        label, color = STATUS[st]
        badge_bg = {"running": "#14532d", "crashed": "#450a0a",
                    "stopped": "#2a3247"}[st]
        badge_fg = {"running": "#4ade80", "crashed": "#f87171",
                    "stopped": "#9aa7bd"}[st]
        badge_w = self._text_w(label, 12, "bold") + 24
        del_x0, del_x1 = rx1 - 20 - 110, rx1 - 20
        title_max = (del_x0 - 16) - (rx0 + 20) - (badge_w + 14)
        title = self._fit_text(card.name, max(60, title_max), 24, "bold")
        c.create_text(rx0 + 20, ry0 + 34, text=title, fill=TEXT,
                      font=(FONT, 24, "bold"), anchor="w", tags=("ui",))
        tw = self._text_w(title, 24, "bold")
        bx0 = rx0 + 20 + tw + 16
        bx1 = bx0 + badge_w
        _rr(c, bx0, ry0 + 20, bx1, ry0 + 48, 12, fill=badge_bg,
            outline="", width=0, tags=("ui",))
        c.create_text((bx0 + bx1) / 2, ry0 + 34, text=label, fill=badge_fg,
                      font=(FONT, 12, "bold"), anchor="center", tags=("ui",))
        self._button_on(c, "delete", del_x0, ry0 + 18, del_x1, ry0 + 52,
                        "Xóa thẻ", "#3a2027", "#4a2731", "#f87171",
                        self.do_delete, icon="trash", icon_size=14,
                        font_size=12, outline="#7f1d1d")

        rows = [("Lệnh chạy:", card.command, True),
                ("Thư mục:", card.cwd, True)]
        if card.port or card.url:
            rows.append(("Cổng:", str(card.port or "—"), False))
        if card.stop_command:
            rows.append(("Lệnh tắt:", card.stop_command, True))
        if st == "running":
            extra = []
            if rs.pid:
                extra.append(f"pid {rs.pid}")
            if rs.started_at:
                extra.append("đã chạy " +
                             fmt_uptime(time.time() - rs.started_at))
            if extra:
                rows.append(("Đang chạy:", " · ".join(extra), False))
        if card.auto_restart:
            rows.append(("Tự bật lại:", "bật (tối đa 5 lần)", False))

        val_x = rx0 + 152
        avail = max(80, (rx1 - 20) - val_x)
        y = ry0 + 74
        lh = self._font(FONT, 13).metrics("linespace")
        for k, v, mono in rows:
            c.create_text(rx0 + 20, y, text="•  " + k, fill=MUTED,
                          font=(FONT, 13), anchor="nw", tags=("ui",))
            fam = MONO if mono else FONT
            tid = c.create_text(val_x, y, text=v, fill="#f4f4f5",
                                font=(fam, 13), anchor="nw", width=avail,
                                tags=("ui",))
            if k == "Đang chạy:" and rs.started_at:
                self._detail_uptime = {
                    "item": tid,
                    "pid_part": f"pid {rs.pid}" if rs.pid else "",
                    "started_at": rs.started_at,
                    "last": v,
                }
            bb = c.bbox(tid)
            bottom = bb[3] if bb else y + lh
            if k == "Cổng:" and card.url:
                link_text = card.url + "  ↗"
                lw = self._text_w(link_text, 13)
                vw = self._text_w(v, 13)
                lx = val_x + vw + 18
                ly = y
                if lx + lw > rx1 - 20:
                    lx = val_x
                    ly = bottom + 4
                c.create_text(lx, ly, text=link_text, fill="#60a5fa",
                              font=(FONT, 13), anchor="nw",
                              tags=("ui", "detail_link"))
                lbb = c.bbox("detail_link")
                if lbb:
                    bottom = max(bottom, lbb[3])
                u = card.url
                c.tag_bind("detail_link", "<Button-1>",
                           lambda e, u=u: self._open_url(u))
                c.tag_bind("detail_link", "<Enter>",
                           lambda e: c.configure(cursor="hand2"))
                c.tag_bind("detail_link", "<Leave>",
                           lambda e: c.configure(cursor=""))
            y = max(y + lh, bottom) + 10

        acts1 = [
            ("start", "BẬT", GREEN if st != "running" else GREY,
             GREEN_H if st != "running" else GREY, "#ffffff", "play",
             self.do_start, st != "running", 150, 46, 15, ""),
            ("stop", "TẮT", RED if st == "running" else GREY,
             RED_H if st == "running" else GREY, "#ffffff", "stop",
             self.do_stop, st == "running", 150, 46, 15, ""),
            ("restart", "Khởi động lại", CARD, CARD_SEL, TEXT, "restart",
             self.do_restart, True, None, 46, 13, BORDER),
            ("open", "Mở trình duyệt", CARD, CARD_SEL, TEXT, "external",
             self.do_open, True, None, 46, 13, BORDER),
        ]
        acts2 = [
            ("edit", "Sửa thẻ", CARD, CARD_SEL, TEXT, "edit",
             lambda: self.edit_dialog(self.selected_card()), True,
             None, 40, 13, BORDER),
            ("pin", "Bỏ ghim" if card.pinned else "Ghim", CARD, CARD_SEL,
             TEXT, "pin", self.do_pin, True, None, 40, 13, BORDER),
            ("folder", "Mở thư mục", CARD, CARD_SEL, TEXT, "folder",
             self.do_open_folder, True, None, 40, 13, BORDER),
        ]

        x = rx0 + 20
        max_x = rx1 - 20
        cur_y = y + 4
        row_h = 46
        for tag, text, bg, hov, fg, icon, cmd, en, fixed, h, fs, ol in acts1:
            w = fixed or max(
                112, self._text_w(text, fs, "bold") + 16 + 6 + 14)
            if x + w > max_x and x > rx0 + 20:
                x = rx0 + 20
                cur_y += row_h + 10
            self._button_on(c, tag, x, cur_y, x + w, cur_y + h, text,
                            bg, hov, fg, cmd, icon=icon, font_size=fs,
                            enabled=en, outline=ol)
            x += w + 6
        actions_bottom = cur_y + row_h
        x = rx0 + 20
        cur_y = actions_bottom + 10
        row_h = 40
        for tag, text, bg, hov, fg, icon, cmd, en, fixed, h, fs, ol in acts2:
            w = fixed or max(
                112, self._text_w(text, fs, "bold") + 16 + 6 + 14)
            if x + w > max_x and x > rx0 + 20:
                x = rx0 + 20
                cur_y += row_h + 10
            self._button_on(c, tag, x, cur_y, x + w, cur_y + h, text,
                            bg, hov, fg, cmd, icon=icon, font_size=fs,
                            enabled=en, outline=ol)
            x += w + 6
        return cur_y + row_h

    def _draw_log_area(self, rx0, rx1, ry1, bottom_y, has_card):
        c = self.canvas
        header_y = bottom_y + 28
        c.create_text(rx0 + 20, header_y, text="LOG", fill=MUTED,
                      font=(FONT, 11, "bold"), anchor="w", tags=("ui",))
        copy_w, clear_w = 122, 104
        x1 = rx1 - 20
        copy_x0 = x1 - copy_w
        self._button_on(c, "copy_log", copy_x0, header_y - 16, x1,
                        header_y + 16, "Sao chép log", CARD, CARD_SEL,
                        TEXT if has_card else MUTED, self.do_copy_log,
                        font_size=12, enabled=has_card, outline=BORDER)
        x1 = copy_x0 - 8
        clear_x0 = x1 - clear_w
        self._button_on(c, "clear_log", clear_x0, header_y - 16, x1,
                        header_y + 16, "Xóa log", CARD, CARD_SEL,
                        TEXT if has_card else MUTED, self.do_clear_log,
                        icon="trash", icon_size=14, font_size=12,
                        enabled=has_card, outline=BORDER)
        log_top = header_y + 24
        log_bottom = ry1 - 20
        if log_bottom - log_top < 50:
            log_top = max(bottom_y + 8, log_bottom - 50)
        rx_l, rx_r = rx0 + 20, rx1 - 20
        _rr(c, rx_l, log_top, rx_r, log_bottom, 10, fill=LOG_BG,
            outline=BORDER, width=1, tags=("ui",))
        ix, iy = rx_l + 4, log_top + 4
        iw = max(20, rx_r - 4 - ix)
        ih = max(20, log_bottom - 4 - iy)
        c.coords(self._log_win, ix, iy)
        c.itemconfigure(self._log_win, width=iw, height=ih)

    # ---------------------------------------------------------- dữ liệu
    def sorted_cards(self):
        return filter_sort_cards(self.cards, self.search)

    def selected_card(self):
        for c in self.cards:
            if c.id == self.selected:
                return c
        return self.cards[0] if self.cards else None

    # ---------------------------------------------------------- danh sách thẻ
    def _draw_list(self, statuses=None):
        lc = self.list_canvas
        lc.delete("all")
        lc.configure(cursor="")
        self._list_items = {}
        statuses = statuses or {}
        cards_now = self.sorted_cards()
        w, h = self._list_w, self._list_h
        if not cards_now:
            lc.create_text(w / 2, h / 2, text="Chưa có server", fill=MUTED,
                           font=(FONT, 13), anchor="center")
            return
        self._scroll = max(0, min(self._scroll, self._max_scroll()))
        x0, x1 = 6, w - 14
        for i, card in enumerate(cards_now):
            y0 = 6 + i * 98 - self._scroll
            y1 = y0 + 88
            if y1 < 0 or y0 > h:
                continue
            st = statuses.get(card.id) if statuses else None
            if st is None:
                st = self.pm.status(card)
            rs = self.pm.get(card)
            label, color = STATUS[st]
            sel = card.id == self.selected
            cid = card.id
            ctag = f"card_{cid}"
            tags_card = ("ui", ctag)
            _rr(lc, x0, y0, x1, y1, 10,
                fill=CARD_SEL if sel else CARD,
                outline="#3b82f6" if sel else BORDER, width=1,
                tags=tags_card)
            has_err = rs.has_new_error and not sel
            badge = "   · lỗi mới" if has_err else ""
            pin = "📌 " if card.pinned else ""
            name_color = YELLOW if has_err else TEXT
            name_text = self._fit_text(
                f"{pin}{card.name}{badge}", 222, 15, "bold")
            lc.create_text(x0 + 16, y0 + 27, text=name_text,
                           fill=name_color, font=(FONT, 15, "bold"),
                           anchor="w", tags=tags_card)
            base_sub = label + (f"   ·   :{card.port}" if card.port else "")
            sub = base_sub
            if st == "running" and rs.started_at:
                sub += "   ·   " + fmt_uptime(time.time() - rs.started_at)
            sub_disp = self._fit_text(sub, 222, 12)
            sid = lc.create_text(x0 + 16, y0 + 57, text=sub_disp,
                                 fill=color, font=(FONT, 12), anchor="w",
                                 tags=tags_card)
            self._list_items[cid] = {
                "sub_item": sid, "base": base_sub, "st": st,
                "started_at": rs.started_at, "last": sub_disp,
                "maxw": 222,
            }
            ax1 = x1 - 14
            ax0 = ax1 - 44
            ay0 = y0 + 22
            ay1 = ay0 + 44
            atag = f"act_{cid}"
            tags_act = ("ui", atag)
            running = st == "running"
            fill = RED if running else GREEN
            hover = RED_H if running else GREEN_H
            poly = _rr(lc, ax0, ay0, ax1, ay1, 22, fill=fill,
                       outline="", width=0, tags=tags_act)
            photo = self._icon("stop" if running else "play", 18)
            acx, acy = (ax0 + ax1) / 2.0, (ay0 + ay1) / 2.0
            if photo is not None:
                lc.create_image(acx, acy, image=photo, tags=tags_act)
            else:
                lc.create_text(acx, acy, text="■" if running else "▶",
                               fill="#ffffff", font=(FONT, 14, "bold"),
                               anchor="center", tags=tags_act)

            def on_act(_e, c=card, run=running):
                if not self._closing:
                    if run:
                        self.act_stop(c)
                    else:
                        self.act_start(c)
                return "break"

            def on_act_enter(_e, pid=poly, hv=hover):
                lc.itemconfigure(pid, fill=hv)
                lc.configure(cursor="hand2")

            def on_act_leave(_e, pid=poly, bf=fill):
                lc.itemconfigure(pid, fill=bf)
                lc.configure(cursor="")

            lc.tag_bind(atag, "<Button-1>", on_act)
            lc.tag_bind(atag, "<Enter>", on_act_enter)
            lc.tag_bind(atag, "<Leave>", on_act_leave)

            def on_card(_e, cid=cid):
                if not self._closing:
                    self.select(cid)
                return "break"

            def on_card_enter(_e):
                lc.configure(cursor="hand2")

            def on_card_leave(_e):
                lc.configure(cursor="")

            lc.tag_bind(ctag, "<Button-1>", on_card)
            lc.tag_bind(ctag, "<Enter>", on_card_enter)
            lc.tag_bind(ctag, "<Leave>", on_card_leave)

        content = 98 * len(cards_now) + 2
        if content > h:
            track_x0, track_x1 = w - 9, w - 5
            _rr(lc, track_x0, 6, track_x1, h - 6, 2, fill="#1a2130",
                outline="", width=0, tags=("ui",))
            max_sc = self._max_scroll()
            thumb_h = max(28.0, (h - 12) * h / content)
            avail = max(1.0, h - 12 - thumb_h)
            thumb_y = 6 + (self._scroll / max_sc) * avail if max_sc else 6
            _rr(lc, track_x0, thumb_y, track_x1, thumb_y + thumb_h, 2,
                fill=CARD_SEL, outline="", width=0, tags=("ui",))

    def _update_list_uptimes(self, statuses):
        if not self._list_items:
            return
        lc = self.list_canvas
        for cid, info in self._list_items.items():
            if info["st"] != "running" or not info["started_at"]:
                continue
            new = info["base"] + "   ·   " + fmt_uptime(
                time.time() - info["started_at"])
            disp = self._fit_text(new, info["maxw"], 12)
            if disp != info["last"]:
                lc.itemconfigure(info["sub_item"], text=disp)
                info["last"] = disp

    def _update_detail_uptime(self, _statuses):
        d = self._detail_uptime
        if not d:
            return
        parts = []
        if d["pid_part"]:
            parts.append(d["pid_part"])
        if d["started_at"]:
            parts.append("đã chạy " +
                         fmt_uptime(time.time() - d["started_at"]))
        new = " · ".join(parts)
        if new != d["last"]:
            self.canvas.itemconfigure(d["item"], text=new)
            d["last"] = new

    def _list_signature(self, cards_now, statuses):
        parts = []
        for card in cards_now:
            st = statuses.get(card.id) if statuses else None
            if st is None:
                st = self.pm.status(card)
            rs = self.pm.get(card)
            parts.append((card.id, card.name, card.pinned, card.port, st,
                          rs.has_new_error, rs.started_at))
        return (self.selected, self.search, self._list_w,
                self._list_h, tuple(parts))

    def _detail_signature(self, card, st, rs):
        if not card:
            return ("empty", self._W, self._H)
        return (card.id, card.name, card.cwd, card.command, card.port,
                card.url, card.stop_command, card.pinned,
                card.auto_restart, st, rs.pid, rs.started_at,
                self._W, self._H)

    def refresh(self, force=False, statuses=None):
        self._layout_windows()
        if statuses is None:
            statuses = {c.id: self.pm.status(c) for c in self.cards}
        self._last_statuses = statuses
        cards_now = self.sorted_cards()
        self._scroll = max(0, min(self._scroll, self._max_scroll()))
        list_sig = self._list_signature(cards_now, statuses)
        card = self.selected_card()
        if card:
            st = statuses.get(card.id)
            if st is None:
                st = self.pm.status(card)
            rs = self.pm.get(card)
            d_sig = self._detail_signature(card, st, rs)
        else:
            d_sig = ("empty", self._W, self._H)
        if force or list_sig != self._list_sig:
            self._draw_list(statuses)
            self._list_sig = list_sig
        else:
            self._update_list_uptimes(statuses)
        if force or d_sig != self._detail_sig:
            self._redraw_main(statuses)
            self._detail_sig = d_sig
        else:
            self._update_detail_uptime(statuses)

    def _on_card_click(self, card_id):
        if not self._closing:
            self.select(card_id)

    # ---------------------------------------------------------- log & chọn thẻ
    def _append_line(self, line):
        tag = "app" if line.startswith("[app]") else \
            "err" if ERROR_RE.search(line) else None
        self.log_text.insert("end", line + "\n", tag or ())

    def show_log(self, card_id):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        card = self.selected_card()
        if card and card.id == card_id:
            rs = self.pm.get(card)
            self.pm.ack_errors(card.id)
            for line in rs.log:
                self._append_line(line)
        self.log_text.configure(state="disabled")
        self.log_text.see("end")

    def select(self, card_id):
        if self._closing:
            return
        self.selected = card_id
        self.show_log(card_id)
        self.refresh(force=True)

    # ---------------------------------------------------------- hành động
    def _after_action(self, card_id, err=None, title="Không bật được"):
        if err:
            messagebox.showerror(title, err, parent=self)
        if self._closing:
            return
        self.refresh(force=True)
        if self.selected == card_id:
            self.show_log(card_id)

    def act_start(self, card):
        if self._closing:
            return
        self.selected = card.id
        if card.port and port_in_use(card.port) \
                and self.pm.status(card) != "running":
            if not messagebox.askyesno(
                    "Cổng đang bị chiếm",
                    f"Cổng {card.port} đã có chương trình khác đang nghe.\n"
                    f"Vẫn bật {card.name} chứ? (thường sẽ lỗi trùng cổng)",
                    parent=self):
                self.show_log(card.id)
                self.refresh(force=True)
                return
        err = self.pm.start(card)
        self._after_action(card.id, err, "Không bật được")

    def act_stop(self, card):
        if self._closing:
            return
        self.selected = card.id
        self.show_log(card.id)
        self.refresh(force=True)

        def work():
            self.pm.stop(card)
            self.ui.post(lambda cid=card.id: self._after_action(cid))

        threading.Thread(target=work, daemon=True).start()

    def do_start(self):
        c = self.selected_card()
        if c:
            self.act_start(c)

    def do_stop(self):
        c = self.selected_card()
        if c:
            self.act_stop(c)

    def do_restart(self):
        c = self.selected_card()
        if not c or self._closing:
            return

        def work():
            err = self.pm.restart(c)

            def done():
                self._after_action(c.id, err, "Không khởi động lại được")
            self.ui.post(done)

        threading.Thread(target=work, daemon=True).start()

    def do_open(self):
        c = self.selected_card()
        if c and c.url:
            webbrowser.open(c.url)
        elif c:
            messagebox.showinfo("Chưa có URL", "Thẻ này chưa điền URL.",
                                parent=self)

    def do_open_folder(self):
        c = self.selected_card()
        if c:
            path = os.path.expanduser(c.cwd)
            if os.path.isdir(path):
                subprocess.Popen(["xdg-open", path])
            else:
                messagebox.showerror("Không có thư mục", path, parent=self)

    def do_pin(self):
        c = self.selected_card()
        if c:
            c.pinned = not c.pinned
            save_cards(self.cards)
            self.refresh(force=True)

    def do_delete(self):
        c = self.selected_card()
        if not c:
            return
        if self.pm.status(c) == "running":
            messagebox.showwarning("Đang chạy", "Tắt server trước khi xóa thẻ.",
                                   parent=self)
            return
        if messagebox.askyesno("Xóa thẻ", f"Xóa thẻ '{c.name}'?",
                               parent=self):
            self.pm.forget(c)
            self.cards.remove(c)
            save_cards(self.cards)
            self.selected = self.cards[0].id if self.cards else None
            if self.selected:
                self.show_log(self.selected)
            else:
                self.log_text.configure(state="normal")
                self.log_text.delete("1.0", "end")
                self.log_text.configure(state="disabled")
            self.refresh(force=True)

    def do_clear_log(self):
        c = self.selected_card()
        if c:
            self.pm.get(c).log.clear()
            self.show_log(c.id)

    def do_copy_log(self):
        c = self.selected_card()
        if c:
            self.clipboard_clear()
            self.clipboard_append("\n".join(self.pm.get(c).log))
            self.update()
            messagebox.showinfo("Đã sao chép", "Log đã vào clipboard.",
                                parent=self)

    def do_export(self):
        path = filedialog.asksaveasfilename(
            parent=self, defaultextension=".json",
            filetypes=[("JSON", "*.json")], initialfile="servers.json")
        if path:
            try:
                export_cards(path, self.cards)
                messagebox.showinfo("Đã xuất", path, parent=self)
            except Exception as e:
                messagebox.showerror("Xuất lỗi", str(e), parent=self)

    def do_import(self):
        path = filedialog.askopenfilename(
            parent=self, filetypes=[("JSON", "*.json")])
        if not path:
            return
        try:
            added, skipped = import_cards(path, self.cards)
            if added:
                save_cards(self.cards)
            if self.selected is None and self.cards:
                self.selected = self.cards[0].id
            if self.selected:
                self.show_log(self.selected)
            self.refresh(force=True)
            msg = f"Thêm {added} thẻ mới."
            if skipped:
                msg += f" Bỏ qua {skipped} mục trùng tên hoặc không hợp lệ."
            messagebox.showinfo("Đã nhập", msg, parent=self)
        except Exception as e:
            messagebox.showerror("Nhập lỗi", str(e), parent=self)

    # ---------------------------------------------------------- form sửa/thêm
    def _build_dialog(self):
        top = tk.Toplevel(self)
        top.withdraw()
        top.title("Thêm server")
        top.geometry("600x680")
        top.configure(bg=PANEL)
        top.resizable(False, False)
        top.transient(self)
        top.protocol("WM_DELETE_WINDOW", self._close_dialog)
        top.bind("<Escape>", lambda e: self._close_dialog())
        dc = tk.Canvas(top, bg=PANEL, highlightthickness=0, bd=0)
        dc.pack(fill="both", expand=True)

        fields = [
            ("Tên server *", "name", "vd: API Backend"),
            ("Thư mục làm việc *", "cwd",
             "vd: ~/projects/my-app"),
            ("Lệnh chạy *", "command",
             "vd: npm run dev  hoặc  python3 server.py"),
            ("Cổng (để trống nếu không rõ)", "port", "vd: 3000"),
            ("URL mở trình duyệt", "url",
             "vd: http://localhost:3000"),
            ("Lệnh tắt riêng (nếu có)", "stop_command",
             "vd: docker compose down  hoặc  bash stop.sh"),
        ]
        auto_keys = ("name", "command", "port", "url")
        entries = {}
        y = 10
        for label, key, hint in fields:
            dc.create_text(20, y, text=label, fill=TEXT,
                           font=(FONT, 13, "bold"), anchor="nw")
            y0, y1 = y + 20, y + 54
            ctl_x1 = 462 if key == "cwd" else 580
            _rr(dc, 20, y0, ctl_x1, y1, 8, fill=LOG_BG, outline=BORDER,
                width=1)
            e = tk.Entry(dc, bg=LOG_BG, fg=TEXT, insertbackground=TEXT,
                         relief="flat", bd=0, highlightthickness=0,
                         font=(MONO, 13))
            dc.create_window(24, y0 + 4, window=e, anchor="nw",
                             width=ctl_x1 - 28, height=26)
            entries[key] = e
            if key in auto_keys:
                e.bind("<KeyRelease>", lambda ev, k=key:
                       self._dlg["auto_filled"].__setitem__(k, False))
            if key == "cwd":
                self._button_on(dc, "dlg_pick", 470, y0, 580, y1, "Chọn…",
                                CARD, CARD_SEL, TEXT,
                                self._dialog_pick, font_size=12,
                                radius=8, base_tags=())
            dc.create_text(20, y + 57, text=hint, fill=MUTED,
                           font=(FONT, 10), anchor="nw")
            y += 76

        # Biến môi trường (nhiều dòng)
        dc.create_text(20, 466, text="Biến môi trường (mỗi dòng KEY=VALUE)",
                       fill=TEXT, font=(FONT, 13, "bold"), anchor="nw")
        _rr(dc, 20, 486, 580, 546, 8, fill=LOG_BG, outline=BORDER, width=1)
        env_text = tk.Text(
            dc, bg=LOG_BG, fg=TEXT, insertbackground=TEXT, relief="flat",
            bd=0, highlightthickness=0, font=(MONO, 12), wrap="none",
            padx=4, pady=4)
        dc.create_window(24, 490, window=env_text, anchor="nw",
                         width=552, height=52)
        dc.create_text(20, 549, text="vd: PORT=3000", fill=MUTED,
                       font=(FONT, 10), anchor="nw")

        # Checkbox tự bật lại
        box = _rr(dc, 20, 574, 38, 592, 4, fill=CARD, outline=BORDER,
                  width=1, tags=("dlg_check",))
        mark = dc.create_text(29, 583, text="", fill="#09090b",
                              font=(FONT, 11, "bold"), anchor="center",
                              tags=("dlg_check",))
        dc.create_text(
            46, 583, text="Tự bật lại khi server crash (tối đa 5 lần)",
            fill=TEXT, font=(FONT, 13), anchor="w", tags=("dlg_check",))
        dc.tag_bind("dlg_check", "<Button-1>", self._dialog_toggle_check)
        dc.tag_bind("dlg_check", "<Enter>",
                    lambda e: dc.configure(cursor="hand2"))
        dc.tag_bind("dlg_check", "<Leave>",
                    lambda e: dc.configure(cursor=""))

        err_item = dc.create_text(20, 592, text="", fill=RED,
                                  font=(FONT, 10, "bold"), anchor="nw",
                                  width=560)
        self._button_on(dc, "dlg_save", 470, 636, 580, 674, "Lưu",
                        ACCENT, ACCENT_H, "#09090b", self._dialog_save,
                        font_size=14, radius=8, base_tags=())
        self._button_on(dc, "dlg_cancel", 350, 636, 460, 674, "Hủy",
                        CARD, CARD_SEL, TEXT, self._close_dialog,
                        font_size=14, radius=8, base_tags=())

        self._dlg = {
            "top": top, "canvas": dc, "entries": entries,
            "env_text": env_text, "auto_filled": {}, "auto": False,
            "card": None, "err": err_item, "check_box": box,
            "check_mark": mark,
        }

    def _update_dialog_check(self):
        d = self._dlg
        if not d:
            return
        dc = d["canvas"]
        if d["auto"]:
            dc.itemconfigure(d["check_box"], fill=GREEN, outline=GREEN)
            dc.itemconfigure(d["check_mark"], text="✓", fill="#09090b")
        else:
            dc.itemconfigure(d["check_box"], fill=CARD, outline=BORDER)
            dc.itemconfigure(d["check_mark"], text="", fill="#09090b")

    def _dialog_toggle_check(self, _e=None):
        d = self._dlg
        if d and self._dialog_open:
            d["auto"] = not d["auto"]
            self._update_dialog_check()
        return "break"

    def _close_dialog(self):
        d = self._dlg
        if not d:
            return
        try:
            d["top"].grab_release()
        except Exception:
            pass
        d["top"].withdraw()
        self._dialog_open = False
        try:
            self.canvas.focus_set()
        except Exception:
            pass

    def _dialog_pick(self):
        d = self._dlg
        if not d or not self._dialog_open:
            return
        top = d["top"]
        entries = d["entries"]
        auto_filled = d["auto_filled"]
        entry = entries["cwd"]
        start_dir = os.path.expanduser(entry.get().strip() or "~")
        if not os.path.isdir(start_dir):
            start_dir = str(Path.home())
        chosen = filedialog.askdirectory(
            parent=top, initialdir=start_dir,
            title="Chọn thư mục làm việc")
        if chosen:
            entry.delete(0, "end")
            entry.insert(0, chosen)
            cmd, port, url = guess_command(chosen)
            guesses = {"command": cmd,
                       "port": str(port) if port else "",
                       "url": url}
            for k, val in guesses.items():
                ent = entries[k]
                if auto_filled[k] or not ent.get().strip():
                    ent.delete(0, "end")
                    if val:
                        ent.insert(0, val)
                        auto_filled[k] = True
                    else:
                        auto_filled[k] = False
            if auto_filled["name"] or not entries["name"].get().strip():
                entries["name"].delete(0, "end")
                entries["name"].insert(0, Path(chosen).name or "Server")
                auto_filled["name"] = True

    def _dialog_save(self):
        d = self._dlg
        if not d or not self._dialog_open:
            return
        card = d["card"]
        entries = d["entries"]
        vals = {k: e.get().strip() for k, e in entries.items()}
        vals["env"] = d["env_text"].get("1.0", "end-1c").strip()
        clean, problems = validate_card_form(vals, self.cards, card)
        if problems:
            d["canvas"].itemconfigure(
                d["err"], text="⚠ " + "; ".join(problems))
            return
        if card is None:
            new = ServerCard(
                port=clean["port"],
                auto_restart=bool(d["auto"]),
                **{k: clean[k] for k in clean if k != "port"})
            self.cards.append(new)
            self.selected = new.id
        else:
            for k, v in clean.items():
                if k != "port":
                    setattr(card, k, v)
            card.port = clean["port"]
            card.auto_restart = bool(d["auto"])
            self.selected = card.id
        save_cards(self.cards)
        self._close_dialog()
        self.show_log(self.selected)
        self.refresh(force=True)

    def edit_dialog(self, card):
        if self._closing:
            return
        if self._dlg is None:
            self._build_dialog()
        d = self._dlg
        top = d["top"]
        is_new = card is None
        top.title("Thêm server" if is_new else f"Sửa: {card.name}")
        d["card"] = card
        d["auto"] = bool(card.auto_restart) if card else False
        d["auto_filled"] = {k: False for k in
                            ("name", "command", "port", "url")}
        for key, e in d["entries"].items():
            e.delete(0, "end")
            if card:
                v = getattr(card, key)
                e.insert(0, "" if v in (0, "") else str(v))
        env_text = d["env_text"]
        env_text.delete("1.0", "end")
        if card and card.env:
            env_text.insert("1.0", card.env)
        d["canvas"].itemconfigure(d["err"], text="")
        self._update_dialog_check()
        self._dialog_open = True
        top.deiconify()
        top.lift()
        top.geometry("600x680")
        top.transient(self)
        try:
            top.grab_set()
        except Exception:
            pass
        top.after(30, lambda: d["entries"]["name"].focus_set())

    # ---------------------------------------------------------- vòng lặp
    def poll(self):
        if self._closed:
            return
        try:
            while True:
                cid, line = self.pm.events.get_nowait()
                if cid == self.selected:
                    self.log_text.configure(state="normal")
                    self._append_line(line)
                    lines = int(
                        self.log_text.index("end-1c").split(".")[0])
                    if lines > MAX_LOG_LINES:
                        self.log_text.delete(
                            "1.0", f"{lines - MAX_LOG_LINES}.0")
                    self.log_text.configure(state="disabled")
                    self.log_text.see("end")
                    self.pm.ack_errors(cid)
        except queue.Empty:
            pass
        self.ui.drain()
        if self._closed:
            return
        statuses = {c.id: self.pm.status(c) for c in self.cards}
        self.tick += 1
        self.refresh(statuses=statuses)
        if not self._closed:
            self._poll_id = self.after(250, self.poll)

    def _cancel_poll(self):
        if self._poll_id is not None:
            try:
                self.after_cancel(self._poll_id)
            except Exception:
                pass
            self._poll_id = None

    def on_close(self):
        if self._closing:
            return
        if self.pm.any_running(self.cards):
            ans = messagebox.askyesnocancel(
                "Server đang chạy",
                "Có server đang chạy.\n\n"
                "Yes = tắt hết rồi đóng app\n"
                "No = đóng app, để server chạy nền "
                "(mở lại app sẽ nhận lại được)\n"
                "Cancel = không đóng nữa",
                parent=self)
            if ans is None:
                return
            if ans:
                self._closing = True
                self.title("Server 1 Chạm — đang tắt server…")

                def finish_close():
                    self._closed = True
                    self._cancel_poll()
                    if self._dialog_open:
                        self._close_dialog()
                    try:
                        self.destroy()
                    except Exception:
                        pass

                def work():
                    try:
                        self.pm.stop_all(self.cards)
                    finally:
                        self.ui.post(finish_close)

                threading.Thread(target=work, daemon=True).start()
                return
        self._closed = True
        self._cancel_poll()
        if self._dialog_open:
            self._close_dialog()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()





