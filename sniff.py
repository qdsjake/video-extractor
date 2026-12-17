"""sniff.py —— 浏览器嗅探兜底

yt-dlp 不支持的站点（或 blob 播放器、需要登录的网页播放页）：用 Playwright 打开页面，
监听它自己发出的媒体请求，抓到 m3u8 / mp4 直链后交给 ffmpeg 落盘（自动带 Referer+Cookie）。

用法：
  python sniff.py "<页面URL>" --out ./downloads --json [--wait 12000] [--proxy ...]
输出：
  stdout 末行 {"ok":true,"path":"...","title":"...","stream":"..."}
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys

from playwright.async_api import async_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from core import FFMPEG_DIR, safe_name  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
MEDIA_RE = re.compile(r"\.(m3u8|mp4|flv|mkv|ts)(\?|$)", re.I)


def emit(o: dict) -> None:
    print(json.dumps(o, ensure_ascii=False))


def fast_download(stream: str, dst: str, referer: str, cookie: str, proxy: str | None,
                  threads: int) -> bool:
    """mp4 / flv / mkv 直链：多线程分段下（比 ffmpeg 单连接快很多）。"""
    import fastdl
    hdr = {"Referer": referer, "User-Agent": UA}
    if cookie:
        hdr["Cookie"] = cookie
    try:
        n = fastdl.download(stream, dst, headers=hdr, proxy=proxy, threads=threads,
                            on_log=lambda m: print(m, file=sys.stderr))
    except Exception as e:
        print(f"[sniff] 分段下载失败（{e}），退回 ffmpeg", file=sys.stderr)
        return False
    return os.path.exists(dst) and os.path.getsize(dst) > 200_000


def ffmpeg_download(stream: str, dst: str, referer: str, cookie: str, proxy: str | None) -> bool:
    ff = "ffmpeg"
    if FFMPEG_DIR:
        ff = os.path.join(FFMPEG_DIR, "ffmpeg.exe")
    hdr = f"Referer: {referer}\r\nUser-Agent: {UA}\r\n"
    if cookie:
        hdr += f"Cookie: {cookie}\r\n"
    cmd = [ff, "-hide_banner", "-loglevel", "error", "-y",
           "-headers", hdr,
           "-user_agent", UA,
           "-i", stream, "-c", "copy", "-bsf:a", "aac_adtstoasc", dst]
    if proxy:
        cmd = cmd[:1] + ["-http_proxy", proxy] + cmd[1:]
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=900, creationflags=0x08000000)
    if p.returncode != 0:
        print(f"[sniff] ffmpeg: {(p.stderr or '').strip()[-400:]}", file=sys.stderr)
    return p.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) > 200_000


async def pick_stream(ctx, cands: list[dict]) -> dict | None:
    """m3u8 优先；master playlist 解析出最高带宽的那条。"""
    m3u8 = [c for c in cands if c["kind"] == "m3u8"]
    mp4 = [c for c in cands if c["kind"] != "m3u8" and c["size"] >= 800_000]
    for c in m3u8:
        try:
            r = await ctx.request.get(c["url"], headers={"User-Agent": UA, "Referer": c["referer"]})
            txt = await r.text()
        except Exception:
            continue
        if "#EXT-X-STREAM-INF" in txt:
            best_uri, best_bw = None, -1
            lines = txt.splitlines()
            for i, ln in enumerate(lines):
                if ln.startswith("#EXT-X-STREAM-INF"):
                    m = re.search(r"BANDWIDTH=(\d+)", ln)
                    bw = int(m.group(1)) if m else 0
                    for j in range(i + 1, len(lines)):
                        nxt = lines[j].strip()
                        if nxt and not nxt.startswith("#"):
                            if bw > best_bw:
                                best_bw, best_uri = bw, nxt
                            break
            if best_uri:
                from urllib.parse import urljoin
                c = dict(c, url=urljoin(c["url"], best_uri), bw=best_bw)
        return c
    if mp4:
        return max(mp4, key=lambda x: x["size"])
    return None


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--out", default=os.path.join(HERE, "downloads"))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--wait", type=int, default=12000)
    ap.add_argument("--proxy", default=None)
    ap.add_argument("--threads", type=int, default=16, help="直链分段下载线程数")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)

    def log(*m):
        print(*m, file=sys.stderr)

    cands: list[dict] = []

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(
                channel="msedge", headless=True,
                args=["--disable-blink-features=AutomationControlled", "--mute-audio",
                      "--no-first-run", "--no-default-browser-check"])
        except Exception as e:
            emit({"ok": False, "error": f"启动浏览器(Edge)失败：{e}"})
            return 1
        kw = {"user_agent": UA, "locale": "zh-CN", "viewport": {"width": 1440, "height": 900}}
        if a.proxy:
            kw["proxy"] = {"server": a.proxy}
        ctx = await browser.new_context(**kw)
        page = await ctx.new_page()

        async def on_resp(resp):
            u = resp.url
            ct = (resp.headers or {}).get("content-type", "").lower()
            kind = None
            if ".m3u8" in u or "mpegurl" in ct:
                kind = "m3u8"
            elif MEDIA_RE.search(u) and ("video" in ct or ct == "" or "octet-stream" in ct):
                kind = MEDIA_RE.search(u).group(1).lower()
            if not kind or u.startswith("blob:"):
                return
            size = 0
            try:
                size = int((resp.headers or {}).get("content-length") or 0)
            except Exception:
                pass
            cands.append({"url": u, "kind": kind, "size": size,
                          "referer": page.url, "ct": ct})

        page.on("response", lambda r: asyncio.create_task(on_resp(r)))
        try:
            await page.goto(a.url, wait_until="domcontentloaded", timeout=45000)
        except Exception as e:
            log(f"[sniff] goto warn: {e}")
        # 很多播放页要等播放器初始化 / 点一下播放
        for sel in ("video", ".play", "[class*='play']", "button"):
            try:
                el = await page.query_selector(sel)
                if el:
                    await el.click(timeout=1500)
                    break
            except Exception:
                continue
        await page.wait_for_timeout(a.wait)

        title = ""
        try:
            title = (await page.title() or "").strip()
        except Exception:
            pass
        log(f"[sniff] 抓到 {len(cands)} 条媒体请求")

        pick = await pick_stream(ctx, cands)
        cookie = ""
        try:
            cookie = "; ".join(f"{c['name']}={c['value']}" for c in await ctx.cookies())
        except Exception:
            pass
        await browser.close()

    if not pick:
        emit({"ok": False, "error": "没抓到可下载的媒体流（可能 DRM 加密或需要登录）"})
        return 1

    ext = "mp4" if pick["kind"] != "m3u8" else "mp4"
    dst = os.path.join(a.out, safe_name(title or "webvideo") + "." + ext)
    base, e2 = os.path.splitext(dst)
    i = 1
    while os.path.exists(dst):
        dst = f"{base}_{i}{e2}"
        i += 1
    log(f"[sniff] 下载 {pick['kind']} -> {dst}")
    ok = False
    if pick["kind"] != "m3u8" and a.threads > 1:
        ok = fast_download(pick["url"], dst, pick["referer"], cookie, a.proxy, a.threads)
    if not ok:
        ok = ffmpeg_download(pick["url"], dst, pick["referer"], cookie, a.proxy)
    if not ok:
        emit({"ok": False, "error": "ffmpeg 拉流失败（分片 403 / 加密 / 网络中断）", "stream": pick["url"]})
        return 1
    emit({"ok": True, "path": dst, "title": title, "stream": pick["url"]})
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
