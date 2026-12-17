"""app.py —— 视频提取器 GUI（tkinter，零外部 UI 依赖）

粘链接 → 自动识别平台 → 选画质 → 下载。抖音走浏览器拦截，长尾站点走媒体流嗅探。
"""
from __future__ import annotations

import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from tkinter import filedialog, ttk

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import core  # noqa: E402
import transcribe  # noqa: E402

# 默认保存目录，按以下顺序取（都不满足就落到程序目录下的 downloads）：
#   1. 环境变量 VIDEO_EXTRACT_OUT
#   2. 程序目录下 local_config.json 的 {"out_dir": "..."}（该文件不入库，用于本机自定义）
#   3. <程序目录>/downloads
def _default_out() -> str:
    env = os.environ.get("VIDEO_EXTRACT_OUT", "").strip()
    if env:
        return env
    cfg = os.path.join(HERE, "local_config.json")
    if os.path.isfile(cfg):
        try:
            with open(cfg, "r", encoding="utf-8") as fh:
                out = (json.load(fh) or {}).get("out_dir", "").strip()
            if out:
                return out
        except Exception:
            pass
    return os.path.join(HERE, "downloads")


DEFAULT_OUT = _default_out()
os.makedirs(DEFAULT_OUT, exist_ok=True)

try:
    from ctypes import windll
    windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    pass

BG, PANEL, PANEL2 = "#14161c", "#1b1e26", "#222634"
FG, FG2, ACC = "#e8eaef", "#9aa3b5", "#4f8cff"
GREEN, RED, YELLOW = "#3ddc97", "#ff5d5d", "#f0c674"
FONT = "Microsoft YaHei UI"


class Job:
    _seq = 0

    def __init__(self, url: str):
        Job._seq += 1
        self.n = Job._seq
        self.url = url
        self.site = "本地文件" if os.path.isfile(url) else core.detect_site(url)
        self.title = url if len(url) < 70 else url[:67] + "…"
        self.status = "等待中"
        self.pct = 0.0
        self.path = ""
        self.iid = ""
        self.text = ""      # 讲稿全文（仅「提取文字」模式）
        self.source = ""    # 字幕 / 语音转写
        self.nchars = 0
        self.is_text = False


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.msgs: queue.Queue = queue.Queue()
        self.pool: ThreadPoolExecutor | None = None
        self.jobs: dict[str, Job] = {}
        self.running = 0
        self.done = 0
        self.failed = 0
        self.cookies_file = ""
        self.batch: list[Job] = []
        self.cur_speed = ""
        self.cur_eta = ""
        self._build()

    # ── UI ────────────────────────────────────────────────────────
    def _build(self):
        r = self.root
        r.title("视频提取器  ·  抖音 / B站 / YouTube / 快手 / 小红书 …")
        w, h = 1150, 820
        # 窄屏保护：屏幕放不下时按可用宽度收缩（参数行右侧按钮优先保位）
        try:
            sw0, sh0 = r.winfo_screenwidth(), r.winfo_screenheight()
            w = min(w, max(880, sw0 - 40))
            h = min(h, max(640, sh0 - 80))
        except Exception:
            pass
        r.update_idletasks()
        sw, sh = r.winfo_screenwidth(), r.winfo_screenheight()
        r.geometry(f"{w}x{h}+{max(0,(sw-w)//2)}+{max(0,(sh-h)//2-40)}")
        r.minsize(880, 640)
        r.configure(bg=BG)

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL,
                        foreground=FG, rowheight=27, borderwidth=0, font=(FONT, 9))
        style.configure("Treeview.Heading", background=PANEL2, foreground=FG2,
                        relief="flat", font=(FONT, 9, "bold"))
        style.map("Treeview", background=[("selected", "#2b3550")],
                  foreground=[("selected", "#ffffff")])
        style.configure("TCombobox", fieldbackground=PANEL2, background=PANEL2,
                        foreground=FG, arrowcolor=FG2, borderwidth=0)
        style.map("TCombobox",
                  fieldbackground=[("readonly", PANEL2), ("!disabled", PANEL2)],
                  foreground=[("readonly", FG), ("!disabled", FG)],
                  selectbackground=[("readonly", PANEL2)],
                  selectforeground=[("readonly", FG)],
                  background=[("active", PANEL2)])
        r.option_add("*TCombobox*Listbox.background", PANEL2)
        r.option_add("*TCombobox*Listbox.foreground", FG)
        r.option_add("*TCombobox*Listbox.selectBackground", "#2b3550")
        r.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        style.configure("Vertical.TScrollbar", background=PANEL2, troughcolor=PANEL,
                        borderwidth=0, arrowcolor=FG2)
        style.configure("TProgressbar", background=ACC, troughcolor=PANEL2,
                        borderwidth=0, thickness=11, lightcolor=ACC, darkcolor=ACC)

        # 标题
        head = tk.Frame(r, bg=BG)
        head.pack(fill="x", padx=18, pady=(14, 6))
        tk.Label(head, text="视频提取器", bg=BG, fg=FG, font=(FONT, 16, "bold")).pack(side="left")
        tk.Label(head, text="  粘贴链接，自动识别平台，选画质直接存盘", bg=BG, fg=FG2,
                 font=(FONT, 9)).pack(side="left", pady=(6, 0))
        self.lbl_ff = tk.Label(head, text="", bg=BG, fg=FG2, font=(FONT, 8))
        self.lbl_ff.pack(side="right")

        # 输入区
        box = tk.Frame(r, bg=PANEL)
        box.pack(fill="x", padx=18, pady=4)
        self.txt = tk.Text(box, height=4, bg=PANEL, fg=FG, insertbackground=FG,
                           relief="flat", font=(FONT, 10), padx=10, pady=8, wrap="word",
                           selectbackground="#2b3550")
        self.txt.pack(fill="x", side="left", expand=True)
        self.txt.insert("1.0", "")
        sb = tk.Scrollbar(box, command=self.txt.yview, bg=PANEL2, troughcolor=PANEL,
                          relief="flat", width=10)
        sb.pack(side="right", fill="y")
        self.txt.configure(yscrollcommand=sb.set)

        btns = tk.Frame(r, bg=BG)
        btns.pack(fill="x", padx=18, pady=6)
        self._btn(btns, "📋 读剪贴板", self.paste_clip, PANEL2).pack(side="left")
        self._btn(btns, "清空", self.clear_input, PANEL2).pack(side="left", padx=6)
        self._btn(btns, "📁 选本地文件", self.pick_files, PANEL2).pack(side="left")
        self.btn_start = self._btn(btns, "⬇  开始下载", self.start, ACC, fg="#ffffff", bold=True)
        self.btn_start.pack(side="right")
        tk.Label(btns, text="每行一个链接；抖音分享口令直接粘也能识别", bg=BG, fg=FG2,
                 font=(FONT, 8)).pack(side="right", padx=12)

        # 参数行 1：保存目录
        opt1 = tk.Frame(r, bg=BG)
        opt1.pack(fill="x", padx=18, pady=(2, 2))
        tk.Label(opt1, text="保存到", bg=BG, fg=FG2, font=(FONT, 9)).pack(side="left")
        self.var_out = tk.StringVar(value=DEFAULT_OUT)
        e = tk.Entry(opt1, textvariable=self.var_out, bg=PANEL, fg=FG, relief="flat",
                     insertbackground=FG, font=(FONT, 9), width=44)
        e.pack(side="left", padx=6, ipady=4)
        self._btn(opt1, "浏览", self.pick_dir, PANEL2).pack(side="left")
        self._btn(opt1, "打开", lambda: self.open_path(self.var_out.get()), PANEL2).pack(side="left", padx=4)
        tk.Label(opt1, text="线程", bg=BG, fg=FG2, font=(FONT, 9)).pack(side="left", padx=(14, 0))
        self.var_th = tk.StringVar(value="16")
        ttk.Spinbox(opt1, from_=1, to=32, width=3, textvariable=self.var_th,
                    font=(FONT, 9)).pack(side="left", padx=4)
        tk.Label(opt1, text="（分段同时下，1=关闭）", bg=BG, fg=FG2,
                 font=(FONT, 8)).pack(side="left")
        self._btn(opt1, "🍪 Cookies", self.pick_cookies, PANEL2).pack(side="right")
        self._btn(opt1, "抖音授权", self.douyin_login, PANEL2).pack(side="right", padx=4)

        # 参数行 2：模式 / 画质 / 模型 / 代理 / 并发
        opt = tk.Frame(r, bg=BG)
        opt.pack(fill="x", padx=18, pady=(0, 8))
        tk.Label(opt, text="模式", bg=BG, fg=FG2, font=(FONT, 9)).pack(side="left")
        self.var_mode = tk.StringVar(value="下载视频")
        self.cb_mode = ttk.Combobox(opt, textvariable=self.var_mode, width=13, state="readonly",
                                    values=["下载视频", "提取文字（讲稿）"], font=(FONT, 9))
        self.cb_mode.pack(side="left", padx=6)

        tk.Label(opt, text="画质", bg=BG, fg=FG2, font=(FONT, 9)).pack(side="left", padx=(10, 0))
        self.var_q = tk.StringVar(value="最高画质")
        self.cb_q = ttk.Combobox(opt, textvariable=self.var_q, width=11, state="readonly",
                                 values=[v[1] for v in core.QUALITY_FORMATS.values()], font=(FONT, 9))
        self.cb_q.pack(side="left", padx=6)

        tk.Label(opt, text="模型", bg=BG, fg=FG2, font=(FONT, 9)).pack(side="left", padx=(6, 0))
        self.var_m = tk.StringVar(value="精准（medium，推荐）")
        self.cb_m = ttk.Combobox(opt, textvariable=self.var_m, width=17, state="readonly",
                                 values=[v[1] for v in transcribe.MODELS.values()], font=(FONT, 9))
        self.cb_m.pack(side="left", padx=6)
        self.var_mode.trace_add("write", lambda *_: self._sync_mode())

        tk.Label(opt, text="代理", bg=BG, fg=FG2, font=(FONT, 9)).pack(side="left", padx=(14, 0))
        self.var_proxy = tk.StringVar(value="自动")
        ttk.Combobox(opt, textvariable=self.var_proxy, width=7, state="readonly",
                     values=["自动", "始终走", "不走"], font=(FONT, 9)).pack(side="left", padx=6)

        tk.Label(opt, text="并发", bg=BG, fg=FG2, font=(FONT, 9)).pack(side="left", padx=(8, 0))
        self.var_n = tk.StringVar(value="2")
        ttk.Spinbox(opt, from_=1, to=5, width=3, textvariable=self.var_n,
                    font=(FONT, 9)).pack(side="left", padx=6)

        self.lbl_ck = tk.Label(opt, text="B站1080P+/会员内容需登录 cookies", bg=BG, fg=FG2,
                               font=(FONT, 8))
        self.lbl_ck.pack(side="right")

        # 队列
        wrap = tk.Frame(r, bg=BG)
        wrap.pack(fill="both", expand=True, padx=18, pady=(0, 6))
        cols = ("n", "site", "title", "status", "pct")
        self.tv = ttk.Treeview(wrap, columns=cols, show="headings", selectmode="browse")
        for c, t, w, anc in (("n", "#", 44, "center"), ("site", "平台", 84, "center"),
                             ("title", "标题 / 链接", 520, "w"),
                             ("status", "状态", 200, "w"), ("pct", "进度", 148, "center")):
            self.tv.heading(c, text=t, anchor=anc)
            self.tv.column(c, width=w, anchor=anc, stretch=(c == "title"))
        self.tv.tag_configure("ok", foreground=GREEN)
        self.tv.tag_configure("err", foreground=RED)
        self.tv.tag_configure("run", foreground=YELLOW)
        vs = ttk.Scrollbar(wrap, orient="vertical", command=self.tv.yview)
        self.tv.configure(yscrollcommand=vs.set)
        self.tv.pack(side="left", fill="both", expand=True)
        vs.pack(side="right", fill="y")
        self.tv.bind("<Double-1>", self.on_double)

        # 总进度条
        pbf = tk.Frame(r, bg=BG)
        pbf.pack(fill="x", padx=18, pady=(0, 6))
        self.pb = ttk.Progressbar(pbf, mode="determinate", maximum=100.0)
        self.pb.pack(side="left", fill="x", expand=True, ipady=3)
        self.lbl_pb = tk.Label(pbf, text="0%", bg=BG, fg=FG, width=5, anchor="e",
                               font=(FONT, 10, "bold"))
        self.lbl_pb.pack(side="left", padx=(10, 8))
        self.lbl_pb2 = tk.Label(pbf, text="等待开始", bg=BG, fg=FG2,
                                font=(FONT, 8), anchor="w", width=30)
        self.lbl_pb2.pack(side="left")

        # 日志
        self.logbox = tk.Text(r, height=3, bg="#0f1116", fg=FG2, relief="flat",
                              font=("Consolas", 9), padx=10, pady=6, wrap="word")
        self.logbox.pack(fill="x", padx=18, pady=(0, 4))
        self.logbox.configure(state="disabled")

        # 状态栏
        bar = tk.Frame(r, bg=BG)
        bar.pack(fill="x", padx=18, pady=(0, 10))
        self.lbl_stat = tk.Label(bar, text="就绪", bg=BG, fg=FG2, font=(FONT, 9))
        self.lbl_stat.pack(side="left")
        self._btn(bar, "打开下载目录", lambda: self.open_path(self.var_out.get()), PANEL2).pack(side="right")
        self._btn(bar, "📄 打开讲稿", self.open_transcript, PANEL2).pack(side="right", padx=6)
        self._btn(bar, "📋 复制总结提示词+全文", self.copy_summary, ACC, fg="#ffffff", bold=True).pack(side="right")
        self._sync_mode()

        self.lbl_ff.configure(text=("ffmpeg ✓" if core.FFMPEG_DIR else "⚠ 未找到 ffmpeg（合并/转MP3不可用）"))
        self.log("就绪。支持 YouTube / B站 / 抖音 / TikTok / 快手 / 小红书 / 微博 / X …")
        if not core.FFMPEG_DIR:
            self.log("⚠ 没找到 ffmpeg：高画质音视频合并和 MP3 会失败")
        if core.proxy_alive():
            self.log("✓ 检测到本地代理 127.0.0.1:7897（境外站点自动走代理）")

    def _btn(self, parent, text, cmd, bg, fg=None, bold=False):
        return tk.Button(parent, text=text, command=cmd, bg=bg, fg=fg or FG,
                         activebackground="#2b3550", activeforeground="#fff",
                         relief="flat", bd=0, padx=12, pady=5, cursor="hand2",
                         font=(FONT, 9, "bold" if bold else "normal"))

    # ── 小工具 ────────────────────────────────────────────────────
    def _sync_mode(self):
        """「提取文字」模式下画质没用、模型才有用，反之亦然。"""
        is_text = self.var_mode.get().startswith("提取文字")
        try:
            self.cb_q.configure(state="disabled" if is_text else "readonly")
            self.cb_m.configure(state="readonly" if is_text else "disabled")
        except Exception:
            pass
        if hasattr(self, "lbl_ck"):
            self.lbl_ck.configure(text=("有字幕直接出稿；没字幕走本地转写；已下好的文件可直接贴路径"
                                       if is_text else "B站1080P+/会员内容需登录 cookies"))
        if hasattr(self, "btn_start"):
            self.btn_start.configure(text="📝  开始提取文字" if is_text else "⬇  开始下载")

    def model_key(self) -> str:
        label = self.var_m.get()
        for k, (_n, lab) in transcribe.MODELS.items():
            if lab == label:
                return k
        return "accurate"

    def _text_job(self) -> Job | None:
        sel = self.tv.selection()
        if sel:
            j = self.jobs.get(sel[0])
            if j and j.text:
                return j
            if j:
                self.log("这一行还没有讲稿（要先用「提取文字」模式跑完）")
                return None
        for j in reversed(self.batch):
            if j.text:
                return j
        self.log("还没有讲稿。先把模式切到「提取文字（讲稿）」跑一条")
        return None

    def open_transcript(self):
        j = self._text_job()
        if j and j.path and os.path.exists(j.path):
            os.startfile(j.path)  # noqa: S606
        elif j:
            self.log("讲稿文件不见了：" + j.path)

    def copy_summary(self):
        j = self._text_job()
        if not j:
            return
        prompt = transcribe.build_summary_prompt(j.title, j.url, j.text, j.source)
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(prompt)
            self.root.update()
        except Exception as e:
            self.log(f"复制失败：{e}")
            return
        tip = f"已复制「总结提示词 + 全文」共 {len(prompt)} 字，去粘给 AI 就行"
        if len(prompt) > 40000:
            tip += "；全文偏长，AI 报错的话直接把 txt 文件拖给它"
        self.log(tip)

    def log(self, s: str):
        self.logbox.configure(state="normal")
        self.logbox.insert("end", s.rstrip() + "\n")
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def open_path(self, p: str):
        if p and os.path.exists(p):
            os.startfile(p)  # noqa: S606
        else:
            self.log(f"路径不存在：{p}")

    def paste_clip(self):
        try:
            s = self.root.clipboard_get()
        except Exception:
            self.log("剪贴板是空的")
            return
        if s.strip():
            if self.txt.get("1.0", "end").strip():
                self.txt.insert("end", "\n")
            self.txt.insert("end", s.strip())
            self.log(f"已从剪贴板读入 {len(core.extract_urls(s))} 条链接")

    def clear_input(self):
        self.txt.delete("1.0", "end")

    def pick_files(self):
        """选已下载好的视频/音频，直接出讲稿（不用再下一遍）。"""
        fs = filedialog.askopenfilenames(
            title="选择视频 / 音频文件（可多选）",
            initialdir=self.var_out.get() or HERE,
            filetypes=[("视频 / 音频",
                        "*.mp4 *.mkv *.flv *.mov *.webm *.avi *.ts *.m4a *.mp3 "
                        "*.wav *.aac *.flac *.ogg *.opus *.weba"),
                       ("所有文件", "*.*")])
        if not fs:
            return
        if self.txt.get("1.0", "end").strip():
            self.txt.insert("end", "\n")
        self.txt.insert("end", "\n".join(fs))
        self.log(f"已加入 {len(fs)} 个本地文件，模式选「提取文字」就能直接出讲稿")

    def pick_dir(self):
        d = filedialog.askdirectory(initialdir=self.var_out.get() or HERE)
        if d:
            self.var_out.set(d)

    def pick_cookies(self):
        f = filedialog.askopenfilename(title="选择 cookies.txt（Netscape 格式）",
                                       filetypes=[("cookies", "*.txt"), ("所有文件", "*.*")])
        if f:
            self.cookies_file = f
            self.lbl_ck.configure(text=os.path.basename(f), fg=GREEN)
            self.log(f"已载入 cookies：{f}")

    def douyin_login(self):
        py = os.path.join(HERE, "venv", "Scripts", "python.exe")
        if not os.path.exists(py):
            py = sys.executable
        self.log("正在打开 Edge 窗口：请登录抖音（扫码/手机号）并过掉滑块验证，"
                 "登录后窗口会自动关闭（只需一次）")
        try:
            subprocess.Popen([py, os.path.join(HERE, "douyin.py"), "--login"],
                             creationflags=0x00000008)  # DETACHED_PROCESS
            self.lbl_ck.configure(text="抖音授权中…", fg=YELLOW)
        except Exception as e:
            self.log(f"打开失败：{e}")

    def on_double(self, _e):
        sel = self.tv.selection()
        if not sel:
            return
        job = self.jobs.get(sel[0])
        if job and job.path and os.path.exists(job.path):
            os.startfile(job.path)  # noqa: S606
        else:
            self.log("还没有落盘文件")

    # ── 进度可视化 ────────────────────────────────────────────────
    @staticmethod
    def fmt_bar(pct: float, slots: int = 8) -> str:
        pct = max(0.0, min(100.0, pct))
        n = int(round(pct / 100 * slots))
        return "█" * n + "░" * (slots - n)

    def refresh_total(self):
        if not self.batch:
            return
        total = sum(j.pct for j in self.batch) / len(self.batch)
        self.pb["value"] = total
        self.lbl_pb.configure(text=f"{total:.0f}%")
        fin = sum(1 for j in self.batch if j.status.startswith("✓"))
        bad = sum(1 for j in self.batch if j.status.startswith("✗"))
        finished = (fin + bad) == len(self.batch)
        bits = [f"{fin + bad}/{len(self.batch)}"]
        if finished:
            self.cur_speed = self.cur_eta = ""
            bits.append("全部完成" if not bad else f"失败 {bad} 个")
        else:
            if self.cur_speed:
                bits.append(self.cur_speed)
            if self.cur_eta:
                bits.append("剩 " + self.cur_eta)
        self.lbl_pb2.configure(text="   ".join(bits))

    # ── 开始下载 ──────────────────────────────────────────────────
    def quality_key(self) -> str:
        label = self.var_q.get()
        for k, (_f, lab) in core.QUALITY_FORMATS.items():
            if lab == label:
                return k
        return "best"

    def proxy_mode(self) -> str:
        return {"自动": "auto", "始终走": "on", "不走": "off"}[self.var_proxy.get()]

    def start(self):
        raw = self.txt.get("1.0", "end")
        urls = core.extract_urls(raw)
        # 允许直接粘本地视频/音频路径（提取文字时尤其有用：已经下好的文件不用再下一遍）
        for line in raw.splitlines():
            s = line.strip().strip('"').strip("'")
            if s.lower().startswith("file:///"):
                s = s[8:]
            elif s.lower().startswith("file://"):
                s = s[7:]
            if s and os.path.isfile(s) and s not in urls:
                urls.append(s)
        if not urls:
            self.log("没识别到链接。把视频页面的 URL 或分享口令贴进来（本地文件也可以直接贴路径）")
            return
        outdir = self.var_out.get().strip() or DEFAULT_OUT
        os.makedirs(outdir, exist_ok=True)
        n = max(1, min(5, int(self.var_n.get() or 2)))
        if self.pool:
            self.pool.shutdown(wait=False)
        self.pool = ThreadPoolExecutor(max_workers=n)
        q = self.quality_key()
        is_text = self.var_mode.get().startswith("提取文字")
        mk = self.model_key()
        try:
            th = max(1, min(32, int(self.var_th.get() or 16)))
        except ValueError:
            th = 16

        self.done = self.failed = 0
        self.batch = []
        self.cur_speed = self.cur_eta = ""
        self.pb["value"] = 0
        self.lbl_pb.configure(text="0%")
        self.lbl_pb2.configure(text=f"0/{len(urls)}")

        for u in urls:
            job = Job(u)
            job.is_text = is_text
            job.iid = self.tv.insert("", "end", values=(job.n, job.site, job.title, "排队…",
                                                       self.fmt_bar(0) + "   0%"))
            self.jobs[job.iid] = job
            self.batch.append(job)
            # 注意：tkinter 变量只能在主线程读，worker 里绝不能碰 self.var_*
            if is_text:
                self.pool.submit(self._worker_text, job, outdir, mk, self.proxy_mode(),
                                 self.cookies_file, th)
            else:
                self.pool.submit(self._worker, job, outdir, q, self.proxy_mode(),
                                 self.cookies_file, th)
        self.running = len(urls)
        if is_text:
            self.log(f"开始提取文字：{len(urls)} 条，模型 {self.var_m.get()}，"
                     f"线程 {th}，存到 {outdir}")
        else:
            self.log(f"开始：{len(urls)} 条，画质 {self.var_q.get()}，并发 {n}，"
                     f"线程 {th}，存到 {outdir}")
        self.lbl_stat.configure(text=f"进行中 0/{len(urls)}")
        self._pump()

    def _worker(self, job: Job, outdir: str, q: str, pmode: str, cookies: str, th: int = 16):
        self.msgs.put(("status", job.iid, "解析中…"))
        proxy = core.proxy_for(job.site, pmode)
        # 进度节流：yt-dlp 每秒回调几十次，全塞队列会把主线程刷爆
        last = [0.0]

        def prog(p, s, e):
            now = time.time()
            if now - last[0] >= 0.3 or p >= 99.9:
                last[0] = now
                self.msgs.put(("prog", job.iid, p, s, e))

        try:
            res = core.download(
                job.url, outdir, quality=q, proxy=proxy, cookies_file=(cookies or None),
                threads=th, on_progress=prog,
                on_log=lambda m: self.msgs.put(("log", m)))
        except Exception as e:  # 引擎崩了也别让线程静默死
            res = core.Result(ok=False, error=f"{e.__class__.__name__}: {e}")
        self.msgs.put(("done", job.iid, res))

    def _worker_text(self, job: Job, outdir: str, model_key: str, pmode: str, cookies: str,
                     th: int = 16):
        """「提取文字」模式：字幕优先，没字幕就下载音频做本地语音转写。"""
        self.msgs.put(("status", job.iid, "找字幕…"))
        proxy = core.proxy_for(job.site, pmode)
        last = [0.0]

        def prog(p, s, e):
            now = time.time()
            if now - last[0] >= 0.3 or p >= 99.9:
                last[0] = now
                self.msgs.put(("prog", job.iid, p, s, e))

        try:
            tr = transcribe.transcribe(
                job.url, outdir, model_key=model_key, device="auto",
                proxy=proxy, cookies_file=(cookies or None), threads=th,
                on_progress=prog,
                on_log=lambda m: self.msgs.put(("log", m)),
            )
        except Exception as e:
            tr = transcribe.Transcript(ok=False, error=f"{e.__class__.__name__}: {e}")
        self.msgs.put(("tdone", job.iid, tr))

    def _pump(self):
        handled = 0
        try:
            while handled < 400:
                m = self.msgs.get_nowait()
                handled += 1
                kind = m[0]
                if kind == "status":
                    iid, s = m[1], m[2]
                    j = self.jobs.get(iid)
                    if j:
                        j.status = s
                        self.tv.item(iid, values=(j.n, j.site, j.title, s,
                                                  self.fmt_bar(j.pct) + f" {j.pct:3.0f}%"),
                                     tags=("run",))
                        self.refresh_total()
                elif kind == "prog":
                    iid, pct, spd, eta = m[1], m[2], m[3], m[4]
                    j = self.jobs.get(iid)
                    if j:
                        j.pct = pct
                        if spd:
                            self.cur_speed = spd
                        if eta:
                            self.cur_eta = eta
                        tail = " ".join(x for x in (spd, (f"剩{eta}" if eta else "")) if x)
                        label = (tail or "处理中…") if getattr(j, "is_text", False) \
                            else f"下载中 {tail}".strip()
                        self.tv.item(iid, values=(j.n, j.site, j.title, label,
                                                  self.fmt_bar(pct) + f" {pct:3.0f}%"),
                                     tags=("run",))
                        self.refresh_total()
                elif kind == "log":
                    self.log(m[1])
                elif kind == "done":
                    iid, res = m[1], m[2]
                    j = self.jobs.get(iid)
                    if not j:
                        continue
                    self.running -= 1
                    if res.ok:
                        self.done += 1
                        j.status, j.path, j.pct = "✓ 完成", res.path, 100.0
                        if res.title:
                            j.title = res.title
                        self.tv.item(iid, values=(j.n, j.site, j.title[:90], "✓ 完成",
                                                  self.fmt_bar(100) + " 100%"), tags=("ok",))
                        self.log(f"✓ {os.path.basename(res.path)}")
                    else:
                        self.failed += 1
                        j.status, j.error = "✗ 失败", res.error
                        self.tv.item(iid, values=(j.n, j.site, j.title[:90],
                                                  "✗ " + (res.error or "失败")[:60], "—"),
                                     tags=("err",))
                        self.log(f"✗ {j.url} → {res.error}")
                    self.refresh_total()
                    total = self.done + self.failed
                    self.lbl_stat.configure(text=f"完成 {self.done} / 失败 {self.failed}"
                                                 + (f" / 进行中 {self.running}" if self.running else ""))
                elif kind == "tdone":
                    iid, tr = m[1], m[2]
                    j = self.jobs.get(iid)
                    if not j:
                        continue
                    self.running -= 1
                    if tr.ok:
                        self.done += 1
                        j.status, j.path, j.pct = "✓ 讲稿完成", tr.path, 100.0
                        j.text, j.source = tr.text, tr.source
                        j.nchars = len(tr.text)
                        if tr.title:
                            j.title = tr.title
                        self.tv.item(iid, values=(j.n, j.site, j.title[:90],
                                                  f"✓ {tr.source} · {j.nchars} 字",
                                                  self.fmt_bar(100) + " 100%"), tags=("ok",))
                        self.log(f"✓ 讲稿（{tr.source}，{j.nchars} 字）→ {os.path.basename(tr.path)}")
                        self.log("   点右下「复制总结提示词+全文」，粘给 AI 就能看结论")
                        self.tv.selection_set(iid)
                    else:
                        self.failed += 1
                        j.status, j.error = "✗ 失败", tr.error
                        self.tv.item(iid, values=(j.n, j.site, j.title[:90],
                                                  "✗ " + (tr.error or "失败")[:60], "—"),
                                     tags=("err",))
                        self.log(f"✗ {j.url} → {tr.error}")
                    self.refresh_total()
                    self.lbl_stat.configure(text=f"完成 {self.done} / 失败 {self.failed}"
                                                 + (f" / 进行中 {self.running}" if self.running else ""))
        except queue.Empty:
            pass
        if self.running > 0:
            self.root.after(120, self._pump)

    def on_close(self):
        if self.pool:
            self.pool.shutdown(wait=False, cancel_futures=True)
        self.root.destroy()


def force_show(root: tk.Tk):
    """从 wscript/DETACHED 启动时，进程继承了 SW_HIDE 的 STARTUPINFO，tk 窗口会以最小化/
    屏幕外坐标出现。这里用 Win32 强制还原并前置一次。"""
    try:
        root.update_idletasks()
        root.deiconify()
        root.state("normal")
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        ctypes.windll.user32.ShowWindow(hwnd, 9)      # SW_RESTORE
        ctypes.windll.user32.SetForegroundWindow(hwnd)
    except Exception:
        try:
            root.lift()
        except Exception:
            pass


def main():
    # 单实例保护：重复双击时把已有窗口提到前面，而不是开第二个（两个实例会抢抖音浏览器 profile）
    try:
        _mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "VideoExtractor_SingleInstance")
        if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            hwnd = ctypes.windll.user32.FindWindowW(None, "视频提取器  ·  抖音 / B站 / YouTube / 快手 / 小红书 …")
            if hwnd:
                ctypes.windll.user32.ShowWindow(hwnd, 9)       # SW_RESTORE
                ctypes.windll.user32.SetForegroundWindow(hwnd)
            return
    except Exception:
        pass

    root = tk.Tk()
    app = App(root)
    root.protocol("WM_DELETE_WINDOW", app.on_close)
    root.after(80, lambda: force_show(root))
    root.mainloop()


if __name__ == "__main__":
    main()
