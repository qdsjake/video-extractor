"""fastdl.py —— IDM 式多线程分段下载（HTTP 直链）

思路和 IDM 一样：先探出文件总大小、确认服务器支持 Range，然后把文件切成 N 段，
N 个线程各开一条连接同时下，每段失败自动从断点续，最后按偏移写进同一个文件。

用在：
  · 抖音取到的 douyinvod 直链
  · 浏览器嗅探抓到的 mp4 / flv 直链
  · yt-dlp 解析出的「单一完整文件」格式（接管；分片/DASH 仍交给 yt-dlp 自己并发）

服务器不支持 Range、文件太小、或线程数设成 1 时，自动退回单线程普通下载。
"""
from __future__ import annotations

import os
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

ProgressCB = Callable[[float, str, str], None]
LogCB = Callable[[str], None]

MIN_PART = 1 << 20          # 小于 2MB 的文件没必要分段
READ_CHUNK = 1 << 18        # 256KB


def fmt_speed(bps: float) -> str:
    if bps <= 0:
        return ""
    for unit in ("B/s", "KiB/s", "MiB/s", "GiB/s"):
        if bps < 1024 or unit == "GiB/s":
            return f"{bps:.1f}{unit}" if unit == "B/s" else f"{bps:.2f}{unit}"
        bps /= 1024
    return ""


def fmt_eta(sec: float) -> str:
    if sec <= 0 or sec > 86400:
        return ""
    sec = int(sec)
    if sec >= 3600:
        return f"{sec//3600}时{(sec%3600)//60}分"
    if sec >= 60:
        return f"{sec//60}分{sec%60:02d}秒"
    return f"{sec}秒"


def _opener(proxy: Optional[str]):
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener()


def probe(url: str, headers: dict, proxy: Optional[str] = None,
          timeout: float = 30) -> tuple[int, bool]:
    """返回 (文件总大小, 是否支持 Range)。用 GET bytes=0-0 探测，比 HEAD 可靠。"""
    h = dict(headers or {})
    h["Range"] = "bytes=0-0"
    try:
        req = urllib.request.Request(url, headers=h)
        with _opener(proxy).open(req, timeout=timeout) as r:
            cr = r.headers.get("Content-Range")
            if r.status == 206 and cr and "/" in cr:
                try:
                    total = int(cr.rsplit("/", 1)[-1])
                except ValueError:
                    total = 0
                return total, total > 0
            cl = r.headers.get("Content-Length") or ""
            return (int(cl) if cl.isdigit() else 0), False
    except Exception:
        return 0, False


def _single(url: str, dst: str, headers: dict, proxy: Optional[str], total: int,
            on_progress: Optional[ProgressCB], on_log: Optional[LogCB],
            timeout: float) -> int:
    if on_log:
        on_log("[下载] 单线程（服务器不支持分段 / 文件太小）")
    done = 0
    start = last_t = time.time()
    last_b = 0
    req = urllib.request.Request(url, headers=headers)
    with _opener(proxy).open(req, timeout=timeout) as r, open(dst, "wb") as f:
        while True:
            chunk = r.read(READ_CHUNK)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            now = time.time()
            if on_progress and now - last_t >= 0.3:
                spd = (done - last_b) / max(now - last_t, 1e-6)
                pct = (done / total * 100) if total else 0.0
                on_progress(min(pct, 99.9), fmt_speed(spd),
                            fmt_eta((total - done) / spd) if total and spd > 0 else "")
                last_t, last_b = now, done
    if on_progress:
        on_progress(100.0, "", "")
    return done


def download(url: str, dst: str, headers: Optional[dict] = None,
             proxy: Optional[str] = None, threads: int = 16,
             on_progress: Optional[ProgressCB] = None,
             on_log: Optional[LogCB] = None, retries: int = 5,
             timeout: float = 60) -> int:
    """下载到 dst，返回字节数。失败抛异常。"""
    headers = dict(headers or {})
    headers.setdefault("User-Agent", UA)
    threads = max(1, int(threads or 1))

    total, ranged = probe(url, headers, proxy)
    if not ranged or total < MIN_PART * 2 or threads == 1:
        return _single(url, dst, headers, proxy, total, on_progress, on_log, timeout)

    n = max(1, min(threads, total // MIN_PART))
    if on_log:
        on_log(f"[分段] {total/1e6:.1f}MB，切 {n} 段同时下")

    os.makedirs(os.path.dirname(os.path.abspath(dst)) or ".", exist_ok=True)
    with open(dst, "wb") as f:            # 预分配，各线程按偏移写自己的区间
        f.truncate(total)

    step = total // n
    parts = []
    for i in range(n):
        s = i * step
        e = (total - 1) if i == n - 1 else (s + step - 1)
        parts.append((s, e))

    state = {"done": 0, "fail": "", "aborted": False}
    lock = threading.Lock()

    def worker(s: int, e: int):
        pos = s
        tries = 0
        while pos <= e:
            if state["aborted"]:
                return
            try:
                h = dict(headers)
                h["Range"] = f"bytes={pos}-{e}"
                req = urllib.request.Request(url, headers=h)
                with _opener(proxy).open(req, timeout=timeout) as r:
                    if r.status != 206:
                        raise RuntimeError(f"服务器没按分段返回（HTTP {r.status}）")
                    with open(dst, "r+b") as f:
                        f.seek(pos)
                        while pos <= e:
                            chunk = r.read(min(READ_CHUNK, e - pos + 1))
                            if not chunk:
                                break
                            f.write(chunk)
                            pos += len(chunk)
                            with lock:
                                state["done"] += len(chunk)
                if pos <= e:
                    raise RuntimeError("分段提前结束")
                return
            except Exception as ex:
                tries += 1
                if tries > retries:
                    with lock:
                        state["fail"] = state["fail"] or str(ex)
                    state["aborted"] = True
                    return
                time.sleep(min(2 * tries, 5))

    ths = [threading.Thread(target=worker, args=p, daemon=True) for p in parts]
    start = last_t = time.time()
    last_b = 0
    for t in ths:
        t.start()
    while any(t.is_alive() for t in ths):
        time.sleep(0.3)
        now = time.time()
        with lock:
            d = state["done"]
        spd = (d - last_b) / max(now - last_t, 1e-6)
        if on_progress and total:
            on_progress(min(d / total * 100, 99.9), fmt_speed(spd),
                        fmt_eta((total - d) / spd) if spd > 0 else "")
        last_t, last_b = now, d
    for t in ths:
        t.join()

    if state["fail"]:
        raise RuntimeError("分段下载失败：" + state["fail"])
    size = os.path.getsize(dst)
    if size != total:
        raise RuntimeError(f"大小对不上（{size} != {total}）")
    if on_progress:
        on_progress(100.0, "", "")
    if on_log:
        el = time.time() - start
        on_log(f"[分段] 完成，{n} 线程，用时 {el:.1f}s，均速 {fmt_speed(total/max(el,1e-6))}")
    return total


if __name__ == "__main__":  # python fastdl.py <url> <dst> [threads]
    import sys
    u = sys.argv[1]
    d = sys.argv[2]
    th = int(sys.argv[3]) if len(sys.argv) > 3 else 16
    n = download(u, d, threads=th, on_log=print,
                 on_progress=lambda p, s, e: print(f"\r{p:5.1f}% {s} {e}   ", end=""))
    print(f"\n{n} bytes -> {d}")
