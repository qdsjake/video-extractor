"""core.py —— 视频提取引擎

统一入口：URL 识别平台 → 选代理 → 下载（yt-dlp），抖音/长尾站点走专用兜底。
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

HERE = os.path.dirname(os.path.abspath(__file__))


def _child_python() -> str:
    """派子进程用的解释器。

    GUI 是 pythonw.exe 启动的（见 启动.vbs），而 pythonw 没有 stdout/stderr：
    用它跑 douyin.py / sniff.py，子进程照样能把视频下完，但父进程一个字节都收不到，
    于是永远解析不到结果 JSON，只能报「抖音抓取失败」。所以必须换成同目录的 python.exe。
    """
    exe = sys.executable
    if os.path.basename(exe).lower() in ("pythonw.exe", "pythonw"):
        cand = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.exists(cand):
            return cand
    return exe


PY = _child_python()
# 子进程统一用 UTF-8 输出，避免中文日志在管道里编码不一致
CHILD_ENV = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
URL_RE = re.compile(r"https?://[^\s<>\"'）】」】]+", re.I)

# ── 平台表 ────────────────────────────────────────────────────────────
DOMAINS = {
    "抖音": ["douyin.com", "iesdouyin.com"],
    "B站": ["bilibili.com", "b23.tv", "acg.tv"],
    "快手": ["kuaishou.com", "gifshow.com", "chenzhongtech.com"],
    "小红书": ["xiaohongshu.com", "xhslink.com"],
    "YouTube": ["youtube.com", "youtu.be", "youtube-nocookie.com"],
    "TikTok": ["tiktok.com"],
    "微博": ["weibo.com", "weibo.cn"],
    "Twitter/X": ["twitter.com", "x.com"],
    "Instagram": ["instagram.com"],
    "Vimeo": ["vimeo.com"],
    "西瓜": ["ixigua.com"],
    "腾讯视频": ["v.qq.com"],
    "优酷": ["youku.com"],
    "爱奇艺": ["iqiyi.com"],
    "网易云": ["music.163.com"],
}
# 必须走代理才通
OVERSEAS = {"YouTube", "TikTok", "Twitter/X", "Instagram", "Vimeo"}
PROXY_DEFAULT = "http://127.0.0.1:7897"


def extract_urls(text: str) -> list[str]:
    """从一段文本（含抖音分享口令、多行粘贴）里抠出所有链接。"""
    urls = []
    for u in URL_RE.findall(text or ""):
        u = u.rstrip("，。,.!?！？、)")
        if u not in urls:
            urls.append(u)
    return urls


def detect_site(url: str) -> str:
    host = re.sub(r"^https?://", "", url, flags=re.I).split("/")[0].lower()
    for name, doms in DOMAINS.items():
        if any(host == d or host.endswith("." + d) for d in doms):
            return name
    return "其他"


def proxy_alive(host: str = "127.0.0.1", port: int = 7897, timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((host, port), timeout):
            return True
    except OSError:
        return False


def proxy_for(site: str, mode: str = "auto") -> Optional[str]:
    """mode: auto / on / off"""
    if mode == "off":
        return None
    if not proxy_alive():
        return None
    if mode == "on":
        return PROXY_DEFAULT
    return PROXY_DEFAULT if site in OVERSEAS else None


def find_ffmpeg_dir() -> Optional[str]:
    p = shutil.which("ffmpeg")
    if p:
        return os.path.dirname(p)
    pats = [
        os.path.expanduser(r"~\AppData\Local\Microsoft\WinGet\Packages\*FFmpeg*\**\bin\ffmpeg.exe"),
        r"C:\ffmpeg\bin\ffmpeg.exe",
    ]
    for pat in pats:
        for hit in glob.glob(pat, recursive=True):
            return os.path.dirname(hit)
    return None


FFMPEG_DIR = find_ffmpeg_dir()


def safe_name(s: str, maxlen: int = 90) -> str:
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", s or "").strip(" ._")
    s = re.sub(r"\s+", " ", s)
    return s[:maxlen] or "video"


@dataclass
class Result:
    ok: bool = False
    path: str = ""
    title: str = ""
    error: str = ""
    extra: dict = field(default_factory=dict)


# ── 下载 ──────────────────────────────────────────────────────────────
QUALITY_FORMATS = {
    "best": ("bv*+ba/b", "最高画质"),
    "1080": ("bv*[height<=1080]+ba/b[height<=1080]/b", "1080P"),
    "720": ("bv*[height<=720]+ba/b[height<=720]/b", "720P"),
    "480": ("bv*[height<=480]+ba/b[height<=480]/b", "480P"),
    "audio": ("bestaudio/best", "仅音频 MP3"),
}


def probe(url: str, proxy: Optional[str] = None, cookies_file: Optional[str] = None) -> dict:
    """只读元数据：标题 / 作者 / 时长 / 可用分辨率。"""
    from yt_dlp import YoutubeDL

    opts = {"quiet": True, "no_warnings": True, "skip_download": True,
            "noplaylist": True, "socket_timeout": 20}
    if proxy:
        opts["proxy"] = proxy
    if cookies_file:
        opts["cookiefile"] = cookies_file
    if FFMPEG_DIR:
        opts["ffmpeg_location"] = FFMPEG_DIR
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    heights = sorted({f.get("height") for f in (info.get("formats") or [])
                      if f.get("height")}, reverse=True)
    return {
        "title": info.get("title") or "",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": info.get("duration") or 0,
        "heights": heights[:6],
        "extractor": info.get("extractor_key") or "",
    }


ProgressCB = Callable[[float, str, str], None]
LogCB = Callable[[str], None]


def _takeover_single_file(url: str, outdir: str, quality: str, proxy: Optional[str],
                          threads: int, on_progress: Optional[ProgressCB],
                          on_log: Optional[LogCB]) -> Optional[Result]:
    """IDM 式多线程接管：让 yt-dlp 只做解析，挑出「单一完整文件」格式后我们自己分段下。

    不适用（返回 None，交给 yt-dlp 常规下载）的情况：
      · 音视频分离（DASH，需要 yt-dlp 合并）→ 那种本身已按分片并发
      · HLS / 分片流
      · 文件太小（<3MB）、没带 cookies、解析失败、分段下载失败
    """
    from yt_dlp import YoutubeDL

    fmt, _ = QUALITY_FORMATS.get(quality, QUALITY_FORMATS["best"])
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
            "socket_timeout": 20, "format": fmt}
    if proxy:
        opts["proxy"] = proxy
    if FFMPEG_DIR:
        opts["ffmpeg_location"] = FFMPEG_DIR
    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                return None
            picked = list(ydl.build_format_selector(fmt)(info))
    except Exception as e:
        if on_log:
            on_log(f"[分段] 解析失败，走 yt-dlp 常规下载：{str(e)[:60]}")
        return None

    if len(picked) != 1:
        return None                      # 音视频分离，交给 yt-dlp
    f = picked[0]
    if f.get("fragments") or not f.get("url"):
        return None
    proto = (f.get("protocol") or "").lower()
    if proto and proto not in ("http", "https"):
        return None
    size = f.get("filesize") or f.get("filesize_approx") or 0
    if size and size < 3 * 1024 * 1024:
        return None                      # 小文件不值得折腾

    headers = dict(info.get("http_headers") or {})
    headers.update(f.get("http_headers") or {})
    title = info.get("title") or ""
    uploader = info.get("uploader") or info.get("channel") or "未知作者"
    ext = f.get("ext") or "mp4"
    os.makedirs(outdir, exist_ok=True)
    dst = os.path.join(outdir, safe_name(f"{uploader} - {title}", 110) + "." + ext)
    i = 1
    while os.path.exists(dst):
        base = os.path.splitext(dst)[0]
        dst = f"{base} ({i}).{ext}"
        i += 1

    import fastdl
    try:
        fastdl.download(f["url"], dst, headers=headers, proxy=proxy, threads=threads,
                        on_progress=on_progress, on_log=on_log)
    except Exception as e:
        if on_log:
            on_log(f"[分段] 失败，退回 yt-dlp 常规下载：{str(e)[:70]}")
        try:
            os.remove(dst)
        except OSError:
            pass
        return None

    if quality == "audio" and ext != "mp3" and FFMPEG_DIR:
        mp3 = os.path.splitext(dst)[0] + ".mp3"
        ff = os.path.join(FFMPEG_DIR, "ffmpeg.exe")
        p = subprocess.run([ff, "-y", "-i", dst, "-vn", "-c:a", "libmp3lame", "-q:a", "2", mp3],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", creationflags=0x08000000)
        if p.returncode == 0 and os.path.exists(mp3):
            try:
                os.remove(dst)
            except OSError:
                pass
            dst = mp3
    if on_progress:
        on_progress(100.0, "", "")
    return Result(ok=True, path=dst, title=title)


def download(url: str, outdir: str, quality: str = "best", proxy: Optional[str] = None,
             cookies_file: Optional[str] = None, on_progress: Optional[ProgressCB] = None,
             on_log: Optional[LogCB] = None, threads: int = 16) -> Result:
    """yt-dlp 主路径。抖音交给 download_douyin()。threads = 分段/分片并发数。"""
    site = detect_site(url)
    if site == "抖音":
        return download_douyin(url, outdir, on_progress=on_progress, on_log=on_log,
                               threads=threads)

    # 单文件直链：自己多线程分段下（IDM 式），不行再退回 yt-dlp
    if threads > 1 and not cookies_file:
        r = _takeover_single_file(url, outdir, quality, proxy, threads, on_progress, on_log)
        if r is not None:
            return r

    from yt_dlp import YoutubeDL

    os.makedirs(outdir, exist_ok=True)
    fmt, _ = QUALITY_FORMATS.get(quality, QUALITY_FORMATS["best"])
    opts = {
        "outtmpl": os.path.join(outdir, "%(uploader|未知作者)s - %(title)s.%(ext)s"),
        "windowsfilenames": True,
        "trim_file_name": 120,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 5,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": max(1, int(threads or 1)),
        "socket_timeout": 30,
        "format": fmt,
        "merge_output_format": "mp4",
    }
    if quality == "audio":
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio",
                                   "preferredcodec": "mp3", "preferredquality": "192"}]
    if proxy:
        opts["proxy"] = proxy
    if cookies_file:
        opts["cookiefile"] = cookies_file
    if FFMPEG_DIR:
        opts["ffmpeg_location"] = FFMPEG_DIR

    last = {"pct": 0.0}

    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            pct = (done / total * 100) if total else 0.0
            # 分片下载时 total 会跳，往回退一档避免进度条乱跳
            if pct + 1 < last["pct"]:
                pct = last["pct"]
            last["pct"] = pct
            if on_progress:
                on_progress(min(pct, 99.9), (d.get("_speed_str") or "").strip(),
                            (d.get("_eta_str") or "").strip())
        elif d.get("status") == "finished":
            if on_progress:
                on_progress(99.9, "合并中…", "")

    opts["progress_hooks"] = [hook]
    if on_log:
        class _L:
            def debug(self, m):
                pass

            def info(self, m):
                pass

            def warning(self, m):
                pass

            def error(self, m):
                on_log(f"[yt-dlp] {m}")
        opts["logger"] = _L()

    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
        fpath = (info.get("filepath")
                 or (info.get("requested_downloads") or [{}])[0].get("filepath")
                 or "")
        if quality == "audio" and fpath:
            base, _ext = os.path.splitext(fpath)
            for cand in (base + ".mp3", fpath):
                if os.path.exists(cand):
                    fpath = cand
                    break
        if fpath and os.path.exists(fpath) and on_progress:
            on_progress(100.0, "", "")
        return Result(ok=bool(fpath), path=fpath, title=info.get("title") or "")
    except Exception as e:
        msg = str(e).strip().splitlines()[0] if str(e).strip() else e.__class__.__name__
        if site in ("其他", "快手", "小红书", "微博") or "Unsupported URL" in msg:
            if on_log:
                on_log(f"[{site}] yt-dlp 不支持，尝试浏览器嗅探兜底…")
            return sniff_download(url, outdir, on_progress=on_progress, on_log=on_log,
                                  proxy=proxy, threads=threads)
        return Result(ok=False, error=msg)


# ── 抖音兜底（Playwright 拦 aweme/detail） ─────────────────────────────
_PROG_RE = re.compile(r"(\d+(?:\.\d+)?)%\s+(\S+)\s*(?:剩\s*(\S+))?")


def _run_streaming(cmd: list[str], timeout: float, on_log: Optional[LogCB] = None,
                   on_progress: Optional[ProgressCB] = None, tag: str = ""):
    """跑子进程并实时回显 stderr；识别 "xx% 速度 剩 xx" 行驱动进度条。

    返回 (stdout, stderr 行列表, 退出码)。超时会 kill 掉并抛 TimeoutExpired。
    """
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace",
                            env=CHILD_ENV, creationflags=0x08000000)
    err_lines: list[str] = []

    def _reader():
        try:
            for ln in proc.stderr:          # type: ignore[union-attr]
                ln = ln.rstrip()
                if not ln:
                    continue
                err_lines.append(ln)
                if on_progress:
                    m = _PROG_RE.search(ln)
                    if m:
                        try:
                            on_progress(min(float(m.group(1)), 99.9), m.group(2) or "",
                                        m.group(3) or "")
                        except ValueError:
                            pass
                if on_log:
                    on_log(f"{tag}{ln}")
        except Exception:
            pass

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    try:
        out = proc.stdout.read()            # type: ignore[union-attr]
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        t.join(timeout=3)
        raise
    t.join(timeout=5)
    return out or "", err_lines, rc


def _last_json(text: str) -> Optional[dict]:
    import json as _json
    for line in reversed((text or "").splitlines()):
        if line.startswith("{"):
            try:
                return _json.loads(line)
            except Exception:
                pass
    return None


def download_douyin(url: str, outdir: str, on_progress: Optional[ProgressCB] = None,
                    on_log: Optional[LogCB] = None, threads: int = 16,
                    auto_solve: bool = True) -> Result:
    """抖音取片。撞风控时自动弹可见窗口让你划验证码，划完接着抓，不用手动点「抖音授权」。"""
    os.makedirs(outdir, exist_ok=True)
    th = str(max(1, int(threads or 1)))

    def _run(solve: bool):
        cmd = [PY, os.path.join(HERE, "douyin.py"), url, "--out", outdir, "--json",
               "--threads", th]
        if solve:
            cmd.append("--solve")
        if on_log:
            on_log("[抖音] 解析分享页直链（不需要登录，失败再自动开浏览器）…")
        return _run_streaming(cmd, 900, on_log, on_progress, "[抖音] ")

    try:
        stdout, err_lines, rc = _run(False)
    except subprocess.TimeoutExpired:
        return Result(ok=False, error="抖音抓取超时（900s）")

    data = _last_json(stdout)
    if data and data.get("ok"):
        if on_progress:
            on_progress(100.0, "", "")
        return Result(ok=True, path=data.get("path", ""), title=data.get("title", ""))

    # 撞风控：自动弹窗让你过验证，划完继续抓（最多 240 秒）
    if data and data.get("code") == "captcha" and auto_solve:
        if on_log:
            on_log("[抖音] 抖音要求安全验证 —— 已弹出浏览器窗口，"
                   "请把滑块/验证码过掉，划完会自动继续下载")
        try:
            stdout, err_lines, rc = _run(True)
        except subprocess.TimeoutExpired:
            return Result(ok=False, error="抖音验证等待超时（900s）")
        data = _last_json(stdout)
        if data and data.get("ok"):
            if on_progress:
                on_progress(100.0, "", "")
            return Result(ok=True, path=data.get("path", ""), title=data.get("title", ""))

    err = (data or {}).get("error")
    if not err:
        tail = [ln for ln in err_lines if ln.strip()]
        err = tail[-1] if tail else ""
    if not err:
        if not (stdout or "").strip() and not err_lines:
            err = (f"抖音脚本没有任何输出（退出码 {rc}）。"
                   "如果视频其实已经下好了，说明子进程用的是 pythonw.exe —— 重启程序即可")
        else:
            err = f"抖音抓取失败（退出码 {rc}）"
    return Result(ok=False, error=str(err))


# ── 浏览器嗅探兜底（m3u8 / mp4 直链） ────────────────────────────────
MEDIA_RE = re.compile(r"\.(m3u8|mp4|flv|mkv)(\?|$)", re.I)


def sniff_download(url: str, outdir: str, on_progress: Optional[ProgressCB] = None,
                   on_log: Optional[LogCB] = None, proxy: Optional[str] = None,
                   wait_ms: int = 12000, threads: int = 16) -> Result:
    os.makedirs(outdir, exist_ok=True)
    cmd = [PY, os.path.join(HERE, "sniff.py"), url, "--out", outdir, "--json",
           "--wait", str(wait_ms), "--threads", str(max(1, int(threads or 1)))]
    if proxy:
        cmd += ["--proxy", proxy]
    if on_log:
        on_log("[嗅探] 打开页面抓取媒体流…")
    try:
        stdout, _err, _rc = _run_streaming(cmd, wait_ms / 1000 + 600, on_log, on_progress,
                                           "[嗅探] ")
    except subprocess.TimeoutExpired:
        return Result(ok=False, error="浏览器嗅探超时")
    d = _last_json(stdout)
    if d and d.get("ok"):
        if on_progress:
            on_progress(100.0, "", "")
        return Result(ok=True, path=d.get("path", ""), title=d.get("title", ""))
    if d:
        return Result(ok=False, error=d.get("error", "嗅探失败"))
    return Result(ok=False, error="嗅探没抓到可下载的流（可能是 DRM 加密或需要登录）")


if __name__ == "__main__":  # 简易 CLI：python core.py <url> [outdir]
    u = sys.argv[1] if len(sys.argv) > 1 else ""
    od = sys.argv[2] if len(sys.argv) > 2 else os.path.join(HERE, "downloads")
    site = detect_site(u)
    px = proxy_for(site)
    print(f"site={site} proxy={px} ffmpeg={FFMPEG_DIR}")
    r = download(u, od, on_progress=lambda p, s, e: print(f"\r{p:5.1f}% {s} {e}", end=""),
                on_log=print)
    print("\n", r)
