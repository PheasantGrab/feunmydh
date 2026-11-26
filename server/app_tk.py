"""PC Bridge - native desktop app (tkinter, no browser).
Talks to the local panel API (127.0.0.1 + per-run key from logs/panel_url.txt).
Design: ui-ux-pro-max design system 'Dark Mode (OLED)' - slate background, green accent,
high contrast (>=4.5:1), visible focus, 44px targets, text labels instead of emoji icons."""
import json
import os
import subprocess
import sys
import threading
import tkinter as tk
import urllib.parse
import urllib.request
from pathlib import Path
from tkinter import ttk

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "logs"

# design tokens (ui-ux-pro-max: Dark Mode OLED, developer tool)
BG, CARD, MUTED, BORDER = "#0F172A", "#1B2336", "#272F42", "#475569"
FG, FG2 = "#F8FAFC", "#94A3B8"
ACCENT, ON_ACCENT, DANGER, WARN = "#22C55E", "#0F172A", "#EF4444", "#F59E0B"
FONT, MONO = "Segoe UI", "Consolas"


class Api:
    def __init__(self):
        self.base, self.key = "", ""

    def load(self) -> bool:
        try:
            u = urllib.parse.urlparse((LOGS / "panel_url.txt").read_text(encoding="utf-8").strip())
            self.base = f"{u.scheme}://{u.netloc}"
            self.key = urllib.parse.parse_qs(u.query).get("k", [""])[0]
            return bool(self.key)
        except OSError:
            return False

    def call(self, path: str, body=None):
        if not self.key and not self.load():
            raise ConnectionError("Мост не запущен")
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method="POST" if data else "GET",
                                     headers={"X-PCB-Panel": self.key, "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception:
            self.key = ""  # bridge restarted -> new key, reload next time
            raise


class App(tk.Tk):
    PAGES = (("overview", "Обзор"), ("modules", "Модули"), ("clients", "Подключения"), ("log", "Журнал"), ("tools", "Управление"))

    def __init__(self):
        super().__init__()
        self.api = Api()
        self.title("PC Bridge")
        self.geometry("1040x680")
        self.minsize(860, 560)
        self.configure(bg=BG)
        try:
            ico = ROOT / "server" / "icon.ico"
            if ico.exists():
                self.iconbitmap(str(ico))
        except tk.TclError:
            pass
        self.state_data, self.feed_pos, self.page = {}, -1, "overview"
        self._style()
        self._layout()
        self.show("overview")
        self.after(100, self.tick)

    # ---------- look ----------
    def _style(self):
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure("Treeview", background=CARD, fieldbackground=CARD, foreground=FG, rowheight=32,
                     borderwidth=0, font=(FONT, 10))
        st.configure("Treeview.Heading", background=MUTED, foreground=FG2, relief="flat", font=(FONT, 10, "bold"))
        st.map("Treeview", background=[("selected", MUTED)])
        st.configure("Vertical.TScrollbar", background=MUTED, troughcolor=CARD, borderwidth=0, arrowcolor=FG2)

    def button(self, parent, text, cmd, kind="normal"):
        bg, fg = {"primary": (ACCENT, ON_ACCENT), "danger": (DANGER, "#000000")}.get(kind, (MUTED, FG))
        b = tk.Label(parent, text=text, bg=bg, fg=fg, font=(FONT, 10, "bold"), padx=16, pady=10,
                     cursor="hand2", takefocus=1, highlightthickness=2, highlightbackground=bg, highlightcolor=FG)
        hover = BORDER if kind == "normal" else bg
        b.bind("<Enter>", lambda e: b.configure(bg=hover))
        b.bind("<Leave>", lambda e: b.configure(bg=bg))
        b.bind("<Button-1>", lambda e: cmd())
        b.bind("<Return>", lambda e: cmd())
        b.bind("<space>", lambda e: cmd())
        return b

    def card(self, parent, title=None):
        f = tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=MUTED, padx=20, pady=16)
        if title:
            tk.Label(f, text=title, bg=CARD, fg=FG2, font=(FONT, 10, "bold")).pack(anchor="w", pady=(0, 8))
        return f

    def _layout(self):
        side = tk.Frame(self, bg=CARD, width=210)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        tk.Label(side, text="PC Bridge", bg=CARD, fg=FG, font=(FONT, 16, "bold")).pack(anchor="w", padx=20, pady=(22, 2))
        self.ver = tk.Label(side, text="", bg=CARD, fg=FG2, font=(FONT, 9))
        self.ver.pack(anchor="w", padx=20, pady=(0, 18))
        self.nav = {}
        for key, name in self.PAGES:
            n = tk.Label(side, text=name, bg=CARD, fg=FG2, font=(FONT, 11), anchor="w", padx=20, pady=11,
                         cursor="hand2", takefocus=1)
            n.pack(fill="x")
            n.bind("<Button-1>", lambda e, k=key: self.show(k))
            n.bind("<Return>", lambda e, k=key: self.show(k))
            self.nav[key] = n
        foot = tk.Frame(side, bg=CARD)
        foot.pack(side="bottom", fill="x", padx=16, pady=16)
        self.start_btn = self.button(foot, "Запустить мост", lambda: self.bat("START.bat", "Мост запускается"), "primary")
        self.start_btn.pack(fill="x", pady=4)
        self.button(foot, "Настройки", lambda: self.bat("SETTINGS.bat", "Открыты настройки")).pack(fill="x", pady=4)
        self.button(foot, "Остановить мост", self.stop, "danger").pack(fill="x", pady=4)

        main = tk.Frame(self, bg=BG)
        main.pack(side="left", fill="both", expand=True)
        top = tk.Frame(main, bg=BG)
        top.pack(fill="x", padx=28, pady=(22, 10))
        self.dot = tk.Canvas(top, width=14, height=14, bg=BG, highlightthickness=0)
        self.dot.pack(side="left")
        self.dot_id = self.dot.create_oval(2, 2, 12, 12, fill=FG2, outline="")
        self.headline = tk.Label(top, text="Подключение к мосту...", bg=BG, fg=FG, font=(FONT, 15, "bold"))
        self.headline.pack(side="left", padx=10)
        self.toast = tk.Label(top, text="", bg=BG, fg=ACCENT, font=(FONT, 10))
        self.toast.pack(side="right")
        self.body = tk.Frame(main, bg=BG)
        self.body.pack(fill="both", expand=True, padx=28, pady=(0, 22))
        self.frames = {k: tk.Frame(self.body, bg=BG) for k, _ in self.PAGES}
        self._overview(self.frames["overview"])
        self._modules(self.frames["modules"])
        self._clients(self.frames["clients"])
        self._log(self.frames["log"])
        self._tools(self.frames["tools"])

    # ---------- pages ----------
    def _overview(self, p):
        c = self.card(p, "АДРЕС ДЛЯ NOTION")
        c.pack(fill="x")
        self.url = tk.Label(c, text="-", bg=CARD, fg=FG, font=(MONO, 11), anchor="w", wraplength=700, justify="left")
        self.url.pack(fill="x")
        row = tk.Frame(c, bg=CARD)
        row.pack(anchor="w", pady=(12, 0))
        self.button(row, "Копировать адрес", lambda: self.act("copy", what="url", ok="Адрес скопирован"), "primary").pack(side="left")
        self.button(row, "Копировать токен", lambda: self.act("copy", what="token", ok="Токен скопирован")).pack(side="left", padx=8)
        self.button(row, "Проверить связь", self.check).pack(side="left")

        g = tk.Frame(p, bg=BG)
        g.pack(fill="x", pady=14)
        self.stat = {}
        for i, (k, t) in enumerate((("server", "Сервер"), ("ngrok", "Туннель"), ("last", "Последний вызов"), ("running", "Выполняется"))):
            c = self.card(g, t.upper())
            c.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 10, 0))
            g.columnconfigure(i, weight=1)
            self.stat[k] = tk.Label(c, text="-", bg=CARD, fg=FG, font=(FONT, 13, "bold"), anchor="w")
            self.stat[k].pack(fill="x")

        c = self.card(p, "РЕЖИМЫ")
        c.pack(fill="x")
        self.toggles = {}
        for k, t, h in (("paused", "Пауза", "агент не может ничего делать"),
                        ("read_only", "Только чтение", "агент видит, но ничего не меняет"),
                        ("notifications", "Уведомления", "всплывающие сообщения о действиях"),
                        ("autostart", "Автозапуск", "мост стартует вместе с Windows")):
            r = tk.Frame(c, bg=CARD)
            r.pack(fill="x", pady=3)
            sw = tk.Label(r, text="", width=6, font=(FONT, 9, "bold"), pady=6, cursor="hand2", takefocus=1)
            sw.pack(side="left")
            do = {"paused": "pause", "read_only": "readonly"}.get(k, k)
            sw.bind("<Button-1>", lambda e, d=do: self.act(d))
            sw.bind("<space>", lambda e, d=do: self.act(d))
            tk.Label(r, text=t, bg=CARD, fg=FG, font=(FONT, 11)).pack(side="left", padx=12)
            tk.Label(r, text=h, bg=CARD, fg=FG2, font=(FONT, 10)).pack(side="left")
            self.toggles[k] = sw
        self.check_box = tk.Label(p, text="", bg=BG, fg=FG2, font=(FONT, 10), justify="left", anchor="w")
        self.check_box.pack(fill="x", pady=10)

    def _modules(self, p):
        tk.Label(p, text="Включение модуля перезапускает мост. Красным отмечены модули с повышенным риском.",
                 bg=BG, fg=FG2, font=(FONT, 10)).pack(anchor="w", pady=(0, 10))
        self.mod_box = tk.Frame(p, bg=BG)
        self.mod_box.pack(fill="both", expand=True)
        self.mod_sig = None

    def _tree(self, p, cols):
        wrap = tk.Frame(p, bg=CARD)
        wrap.pack(fill="both", expand=True)
        t = ttk.Treeview(wrap, columns=[c for c, _, _ in cols], show="headings")
        for c, h, w in cols:
            t.heading(c, text=h)
            t.column(c, width=w, anchor="w")
        sb = ttk.Scrollbar(wrap, orient="vertical", command=t.yview)
        t.configure(yscrollcommand=sb.set)
        t.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        t.tag_configure("active", foreground=ACCENT)
        t.tag_configure("bad", foreground=DANGER)
        return t

    def _clients(self, p):
        self.cl_warn = tk.Label(p, text="", bg=BG, fg=WARN, font=(FONT, 10, "bold"), anchor="w", justify="left")
        self.cl_warn.pack(fill="x", pady=(0, 8))
        self.cl = self._tree(p, (("ip", "IP-адрес", 150), ("via", "Через", 80), ("ok", "Токен", 80),
                                 ("count", "Запросов", 80), ("last", "Последний", 120), ("ua", "Клиент", 320)))

    def _log(self, p):
        wrap = tk.Frame(p, bg=CARD, highlightthickness=1, highlightbackground=MUTED)
        wrap.pack(fill="both", expand=True)
        self.logt = tk.Text(wrap, bg=CARD, fg=FG, insertbackground=FG, font=(MONO, 10), relief="flat",
                            padx=14, pady=10, wrap="word", state="disabled")
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.logt.yview)
        self.logt.configure(yscrollcommand=sb.set)
        self.logt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

    def _tools(self, p):
        groups = (
            ("МОСТ", (
                ("Запустить мост", "START.bat", "установка и запуск (START.bat)", "primary"),
                ("Перезапустить", "@restart", "если агент не видит ПК", "normal"),
                ("Остановить мост", "@stop", "агент потеряет доступ (STOP.bat)", "danger"),
            )),
            ("ДОСТУП", (
                ("Полный доступ", "@access:critical", "все модули, команды и весь диск без единого запроса", "primary"),
                ("Спрашивать всё", "@access:ask", "каждая команда требует подтверждения (как раньше)", "normal"),
            )),
            ("НАСТРОЙКА", (
                ("Настройки и модули", "SETTINGS.bat", "меню с галочками, ngrok, Unity, Roblox", "normal"),
                ("Консоль агента", "CONSOLE.bat", "ручной вызов инструментов", "normal"),
                ("Запустить тесты", "@tests", "для разработчика (RUN_TESTS.bat)", "normal"),
            )),
            ("ПАПКИ", (
                ("Рабочая папка", "#workspace", "здесь работает агент", "normal"),
                ("Логи", "#logs", "журналы и подключения", "normal"),
                ("Папка программы", "#root", str(ROOT), "normal"),
                ("Инструкция", "#readme", "README.txt", "normal"),
            )),
        )
        for title, items in groups:
            c = self.card(p, title)
            c.pack(fill="x", pady=(0, 12))
            row = tk.Frame(c, bg=CARD)
            row.pack(fill="x")
            for i, (label, target, hint, kind) in enumerate(items):
                cell = tk.Frame(row, bg=CARD)
                cell.grid(row=0, column=i, sticky="nw", padx=(0, 18))
                self.button(cell, label, lambda t=target: self.run_target(t), kind).pack(anchor="w")
                tk.Label(cell, text=hint, bg=CARD, fg=FG2, font=(FONT, 9), wraplength=200,
                         justify="left").pack(anchor="w", pady=(6, 0))

    def bat(self, name, ok=None):
        f = ROOT / name
        if not f.exists():
            return self.say(f"Нет файла {name}", DANGER)
        try:
            subprocess.Popen(["cmd", "/c", str(f)], cwd=str(ROOT), creationflags=0x00000010)  # new console
            self.say(ok or f"Запущен {name}")
        except OSError as e:
            self.say("Ошибка: " + str(e), DANGER)

    def open_path(self, key):
        ws = (self.state_data or {}).get("workspace") or str(ROOT / "workspace")
        t = {"workspace": ws, "logs": LOGS, "root": ROOT, "readme": ROOT / "README.txt"}[key]
        try:
            os.startfile(str(t))
        except OSError as e:
            self.say("Не удалось открыть: " + str(e), DANGER)

    def run_target(self, t):
        from tkinter import messagebox
        if t.startswith("#"):
            return self.open_path(t[1:])
        if t == "@stop":
            return self.stop()
        if t == "@restart":
            return self.act("restart", ok="Мост перезапускается")
        if t == "@tests":
            if messagebox.askyesno("PC Bridge", "Тесты могут показать окна подтверждения опасных команд — это проверка, нажимайте «Запретить». Запустить?"):
                self.bat("RUN_TESTS.bat")
        if t.startswith("@access:"):
            return self.set_access(t.split(":", 1)[1])
        self.bat(t)

    def set_access(self, mode):
        from tkinter import messagebox
        f = ROOT / "config.json"
        try:
            cfg = json.loads(f.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as e:
            return self.say("Не удалось прочитать config.json: " + str(e), DANGER)
        if mode == "critical":
            if not messagebox.askyesno("PC Bridge", "Полный доступ: агент сможет выполнять любые команды и менять файлы на всём диске без подтверждения,\n"
                                       "включая выключение ПК, форматирование и удаление любых папок.\n\nВключить?"):
                return
            for k in ("enable_internet", "enable_screen", "enable_input", "enable_desktop", "enable_shell", "full_disk"):
                cfg[k] = True
            cfg["read_only"] = False
        cfg["dangerous_commands"] = mode
        try:
            f.write_text(json.dumps(cfg, ensure_ascii=False, indent=4), encoding="utf-8")
        except OSError as e:
            return self.say("Не удалось сохранить: " + str(e), DANGER)
        self.act("restart", ok="Доступ сохранён, мост перезапускается")

    # ---------- behaviour ----------
    def show(self, key):
        self.page = key
        for k, f in self.frames.items():
            f.pack_forget()
            self.nav[k].configure(bg=MUTED if k == key else CARD, fg=FG if k == key else FG2)
        self.frames[key].pack(fill="both", expand=True)
        self.refresh_page()

    def bg(self, fn, done=None):
        def run():
            try:
                r = fn()
                err = None
            except Exception as e:
                r, err = None, e
            self.after(0, lambda: done(r, err) if done else None)
        threading.Thread(target=run, daemon=True).start()

    def say(self, text, color=ACCENT):
        self.toast.configure(text=text, fg=color)
        self.after(3500, lambda: self.toast.configure(text=""))

    def act(self, do, ok=None, **extra):
        def done(r, err):
            if err or (r or {}).get("error"):
                self.say("Ошибка: " + str(err or r.get("error")), DANGER)
            else:
                self.say(ok or "Готово")
                self.tick(once=True)
        self.bg(lambda: self.api.call("/api/action", dict(do=do, **extra)), done)

    def stop(self):
        from tkinter import messagebox
        if messagebox.askyesno("PC Bridge", "Остановить мост? Агент потеряет доступ к ПК."):
            def done(r, err):
                if err:
                    self.bat("STOP.bat", "Мост останавливается (STOP.bat)")
                else:
                    self.say("Мост останавливается")
            self.bg(lambda: self.api.call("/api/action", {"do": "stop"}), done)

    def check(self):
        self.check_box.configure(text="Проверяю: сервер, туннель, адрес из интернета, токен...", fg=FG2)
        def done(r, err):
            if err:
                return self.check_box.configure(text="Проверка не удалась: " + str(err), fg=DANGER)
            lines = [("OK   " if s["ok"] else "ОШИБКА  ") + s["name"] + " - " + str(s.get("detail", "")) +
                     ("" if s["ok"] else "\n      " + str(s.get("fix", ""))) for s in r.get("steps", [])]
            self.check_box.configure(text="\n".join(lines), fg=ACCENT if r.get("ok") else DANGER)
        self.bg(lambda: self.api.call("/api/check", {}), done)

    def tick(self, once=False):
        def done(r, err):
            if err:
                self.dot.itemconfigure(self.dot_id, fill=DANGER)
                self.headline.configure(text="Мост не запущен — нажмите «Запустить мост»")
                self.start_btn.configure(text="Запустить мост", bg=ACCENT, fg=ON_ACCENT)
            else:
                self.state_data = r
                self.start_btn.configure(text="Мост работает", bg=MUTED, fg=FG2)
                self.apply_state(r)
                self.refresh_page()
            if not once:
                self.after(2000, self.tick)
        self.bg(lambda: self.api.call("/api/state"), done)

    def apply_state(self, s):
        self.ver.configure(text="версия " + str(s.get("version", "")))
        self.dot.itemconfigure(self.dot_id, fill=s.get("color") or FG2)
        self.headline.configure(text=s.get("headline") or s.get("status") or "")
        self.url.configure(text=s.get("url") or "адрес появится, когда поднимется туннель")
        self.stat["server"].configure(text=str(s.get("server", "-")))
        self.stat["ngrok"].configure(text=str(s.get("ngrok", "-")), fg=DANGER if s.get("ngrok_error") else FG)
        self.stat["last"].configure(text=s.get("last_call_text") or "ещё не было")
        self.stat["running"].configure(text=f"{s.get('running', 0)}  {s.get('last_tool', '')}".strip())
        for k, sw in self.toggles.items():
            on = bool(s.get(k))
            sw.configure(text="ВКЛ" if on else "ВЫКЛ", bg=ACCENT if on else MUTED, fg=ON_ACCENT if on else FG2)

    def refresh_page(self):
        if self.page == "modules" and self.state_data:
            mods = self.state_data.get("modules", [])
            sig = json.dumps(mods)
            if sig != self.mod_sig:
                self.mod_sig = sig
                for w in self.mod_box.winfo_children():
                    w.destroy()
                for i, m in enumerate(mods):
                    c = self.card(self.mod_box)
                    c.grid(row=i // 3, column=i % 3, sticky="nsew", padx=(0, 10), pady=(0, 10))
                    self.mod_box.columnconfigure(i % 3, weight=1)
                    tk.Label(c, text=m["name"], bg=CARD, fg=DANGER if m.get("risky") else FG,
                             font=(FONT, 12, "bold")).pack(anchor="w")
                    tk.Label(c, text="включён" if m["on"] else "выключен", bg=CARD,
                             fg=ACCENT if m["on"] else FG2, font=(FONT, 10)).pack(anchor="w", pady=(2, 10))
                    self.button(c, "Выключить" if m["on"] else "Включить",
                                lambda m=m: self.act("module", key=m["key"], on=not m["on"], ok="Мост перезапускается"),
                                "normal" if m["on"] else "primary").pack(anchor="w")
        elif self.page == "clients":
            def done(r, err):
                if err or not r:
                    return
                rows = r.get("clients", [])
                self.cl.delete(*self.cl.get_children())
                for c in rows:
                    tag = "bad" if not c.get("ok") else ("active" if c.get("active") else "")
                    self.cl.insert("", "end", values=(c.get("ip"), c.get("via"), "верный" if c.get("ok") else "НЕТ",
                                                      c.get("count"), c.get("last_text"), c.get("ua")), tags=(tag,))
                ips = {c.get("ip") for c in rows if c.get("ok") and c.get("via") == "ngrok"}
                bad = [c for c in rows if not c.get("ok")]
                msg = []
                if len(ips) > 1:
                    msg.append(f"С верным токеном заходили с {len(ips)} разных IP. Если это не вы и не Notion - смените токен в Настройках.")
                if bad:
                    msg.append(f"Попыток без верного токена: {len(bad)} (отклонены).")
                self.cl_warn.configure(text="\n".join(msg) or "Посторонних подключений не видно.",
                                       fg=WARN if msg else ACCENT)
            self.bg(lambda: self.api.call("/api/clients"), done)
        elif self.page == "log":
            def done(r, err):
                if err or not r:
                    return
                self.logt.configure(state="normal")
                if r.get("reset"):
                    self.logt.delete("1.0", "end")
                if r.get("text"):
                    self.logt.insert("end", r["text"])
                    self.logt.see("end")
                self.logt.configure(state="disabled")
                self.feed_pos = r.get("pos", self.feed_pos)
            self.bg(lambda: self.api.call(f"/api/feed?pos={self.feed_pos}"), done)


def main():
    if "--selftest" in sys.argv:
        a = App()
        a.update()
        for k, _ in App.PAGES:
            a.show(k)
            a.update()
        a.destroy()
        print("APP SELFTEST OK")
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    App().mainloop()


if __name__ == "__main__":
    main()
