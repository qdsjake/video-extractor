"""douyin.py —— 抖音取片（Playwright + 持久化 profile）

抖音网页版在 2026 改了接口：**不再请求 `aweme/detail`**，SSR 的 RENDER_DATA 里也只有 app 配置，
拿不到 bit_rate。真正可用的是**播放器自己拉的 CDN 流**：`*.douyinvod.com/.../video/tos/cn/...`，
我们监听它发出的 video/mp4 响应，按 Content-Range 取文件大小，选最大那档下载。
（同时保留老的 aweme/detail 拦截，旧版页面/部分账号还会走它。）

风控：全新无 cookie 的 context 会被丢进「验证码中间页」。用持久化 profile（profile/douyin_edge），
第一次 `--login` 开可见窗口过验证，检测到通过后**优雅关闭**写盘 cookie，之后 headless 直连。

用法：
  python douyin.py --login
  python douyin.py "https://v.douyin.com/XXXX/" --out ... --json [--visible]
输出：
  <标题>.mp4 + stdout 末行 {"ok":true,"path":"...","title":"..."}
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
import urllib.request

from playwright.async_api import async_playwright

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
# 分享页（h5）只认手机 UA，拿到的是 SSR 的 _ROUTER_DATA（含 video.play_addr）
MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
PROFILE = os.path.join(HERE, "profile", "douyin_edge")
CHANNEL = "msedge"      # 用 Edge（Playwright 内置支持，不依赖本机 Chrome）


def emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def log(*m) -> None:
    print(*m, file=sys.stderr)


def safe_name(s: str, maxlen: int = 80) -> str:
    s = re.sub(r'[\\/:*?"<>|\r\n\t#]', "_", s or "").strip(" ._")
    s = re.sub(r"\s+", " ", s)
    return s[:maxlen] or "douyin"


async def make_ctx(p, visible: bool):
    os.makedirs(PROFILE, exist_ok=True)
    return await p.chromium.launch_persistent_context(
        PROFILE,
        channel=CHANNEL,
        headless=not visible,
        args=["--disable-blink-features=AutomationControlled", "--mute-audio",
              "--no-first-run", "--no-default-browser-check"],
        user_agent=UA,
        locale="zh-CN",
        viewport={"width": 1440, "height": 900},
    )


async def resolve_aweme_id(ctx, target: str) -> str:
    if target.isdigit():
        return target
    r = await ctx.request.get(target, max_redirects=8, headers={"User-Agent": UA})
    m = (re.search(r"/(?:share/)?(?:video|note)/(\d{6,})", r.url)
         or re.search(r"(\d{15,})", r.url))
    if not m:
        raise RuntimeError(f"无法从链接解析 aweme_id: {r.url}")
    return m.group(1)


async def do_login() -> int:
    """开可见窗口让用户登录抖音/过验证；检测到登录态后优雅关闭（保证 cookie flush 到磁盘）。"""
    async with async_playwright() as p:
        ctx = await make_ctx(p, visible=True)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=60000)
        log("[douyin] Edge 窗口已打开。请在窗口里登录抖音（扫码或手机号）并过掉滑块验证。")
        log("[douyin] 检测到登录状态后会自动关闭并保存（最多等 300 秒）。")
        ok_streak = 0
        for _ in range(150):
            await asyncio.sleep(2)
            try:
                t = await page.title()
                u = page.url
            except Exception:
                break
            blob = (t + " " + u).lower()
            if any(k in blob for k in ("验证码", "captcha", "verify", "登录")):
                ok_streak = 0
                continue
            # 真正判断登录态：cookie 里要有抖音的登录标识
            logged = False
            try:
                cks = await ctx.cookies("https://www.douyin.com")
                names = {c.get("name", "") for c in cks}
                logged = bool(names & {"sessionid", "sessionid_ss", "sid_tt", "uid_tt",
                                       "passport_csrf_token", "odin_tt"})
            except Exception:
                pass
            if not logged:
                ok_streak = 0
                continue
            ok_streak += 1
            if ok_streak >= 2:
                log("[douyin] 检测到已登录，3 秒后关闭并写盘")
                await asyncio.sleep(3)
                break
        try:
            await ctx.close()
        except Exception:
            pass
        log("[douyin] cookie 已保存")
        emit({"ok": True, "title": "login done"})
    return 0


# ── 直连路径：分享页 SSR 取直链（不需要登录 / 验证码 / 浏览器）──────────────

def _http_get(url: str, headers: dict | None = None, timeout: int = 30):
    h = {"User-Agent": MOBILE_UA, "Accept-Language": "zh-CN,zh;q=0.9"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.geturl(), r.read()


def resolve_aweme_id_http(target: str) -> str:
    """不启浏览器解析短链 → aweme_id。"""
    if target.isdigit():
        return target
    m = re.search(r"/(?:share/)?(?:video|note)/(\d{6,})", target)
    if m:
        return m.group(1)
    final, html = _http_get(target)
    text = html.decode("utf-8", "ignore")[:200000]
    m = (re.search(r"/(?:share/)?(?:video|note)/(\d{6,})", final)
         or re.search(r"/(?:share/)?(?:video|note)/(\d{6,})", text)
         or re.search(r'"?aweme_id"?\D{0,4}(\d{15,})', text))
    if not m:
        raise RuntimeError(f"无法从链接解析 aweme_id: {final[:120]}")
    return m.group(1)


def _share_item(html: str) -> dict:
    m = re.search(r"_ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", html, re.S)
    if not m:
        raise RuntimeError("分享页没有 _ROUTER_DATA（可能改版或被风控）")
    data = json.loads(m.group(1))
    for v in (data.get("loaderData") or {}).values():
        if isinstance(v, dict):
            items = (v.get("videoInfoRes") or {}).get("item_list") or []
            if items:
                return items[0]
    raise RuntimeError("分享页没有视频数据")


def _play_urls(video: dict) -> list[tuple[int, str]]:
    """候选直链，按宽度降序。playwm 自动换成无水印的 play。"""
    cands: list[tuple[int, str]] = []
    for b in video.get("bit_rate") or []:
        pa = b.get("play_addr") or {}
        urls = pa.get("url_list") or []
        if urls:
            cands.append((int(pa.get("width") or 0), urls[0]))
    if not cands:
        pa = video.get("play_addr") or {}
        urls = pa.get("url_list") or []
        if urls:
            cands.append((int(pa.get("width") or 0), urls[0]))
    fixed = []
    for w, u in cands:
        if "playwm" in u:
            u = u.replace("/playwm/", "/play/").replace("ratio=720p", "ratio=1080p")
        fixed.append((w, u))
    fixed.sort(key=lambda t: t[0], reverse=True)
    return fixed


def try_direct(target: str, out: str, threads: int = 16, on_log=None) -> dict | None:
    """纯 HTTP 直连：分享页 → play 直链 → fastdl 多线程。失败返回 None，交给浏览器路径。"""
    log_ = on_log or log
    try:
        aid = resolve_aweme_id_http(target)
        log_(f"[douyin] 直连路径 aweme_id={aid}")
        _, raw = _http_get(f"https://www.iesdouyin.com/share/video/{aid}/")
        item = _share_item(raw.decode("utf-8", "ignore"))
        video = item.get("video") or {}
        urls = _play_urls(video)
        if not urls:
            log_("[douyin] 分享页没给 play_addr，改用浏览器路径")
            return None
        desc = (item.get("desc") or "").strip()
        author = ((item.get("author") or {}).get("nickname") or "").strip()
        title = f"{author} - {desc}" if author else (desc or f"douyin_{aid}")
        log_(f"[douyin] 直连命中 {video.get('width')}x{video.get('height')}")
        dst = os.path.join(out, safe_name(title) + ".mp4")
        base, ext = os.path.splitext(dst)
        i = 1
        while os.path.exists(dst):
            dst = f"{base}_{i}{ext}"
            i += 1
        import fastdl
        last = [0.0]

        def prog(p, s, e):
            now = time.time()
            if now - last[0] < 2.0 and p < 99.9:
                return
            last[0] = now
            log_(f"[douyin] {p:5.1f}% {s} {('剩 ' + e) if e else ''}".rstrip())

        total = fastdl.download(
            urls[0][1], dst,
            headers={"Referer": "https://www.iesdouyin.com/", "User-Agent": MOBILE_UA},
            threads=threads, on_log=log_, on_progress=prog)
        if total < 50_000:
            log_(f"[douyin] 直连只拿到 {total / 1024:.0f}KB，改用浏览器路径")
            try:
                os.remove(dst)
            except OSError:
                pass
            return None
        log_(f"[douyin] 直连完成 {total / 1e6:.1f} MB -> {dst}")
        return {"ok": True, "path": dst, "title": title}
    except Exception as e:
        log_(f"[douyin] 直连失败（转浏览器路径）：{e}")
        return None


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("target", nargs="?", default="")
    ap.add_argument("--out", default=os.path.join(HERE, "downloads"))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--login", action="store_true")
    ap.add_argument("--visible", action="store_true")
    ap.add_argument("--solve", action="store_true",
                    help="风控页不退出，弹可见窗口等用户划完验证码后继续取流")
    ap.add_argument("--threads", type=int, default=16,
                    help="分段下载线程数（默认 16，1 = 关闭分段）")
    a = ap.parse_args()

    if a.login:
        return await do_login()
    if not a.target:
        emit({"ok": False, "error": "缺少链接"})
        return 1
    os.makedirs(a.out, exist_ok=True)

    # 先走直连（不启浏览器、不要登录、不会弹验证码）；失败再退回浏览器路径
    if not (a.solve or a.visible):
        r = try_direct(a.target, a.out, a.threads)
        if r:
            emit(r)
            return 0
        log("[douyin] 直连未成功，退回浏览器拦截路径")

    async with async_playwright() as p:
        try:
            ctx = await make_ctx(p, visible=(a.visible or a.solve))
        except Exception as e:
            msg = str(e)
            if "lock" in msg.lower() or "in use" in msg.lower() or "SingletonLock" in msg:
                emit({"ok": False, "error": "抖音浏览器配置被占用：请关掉其它正在运行的"
                                            "「视频提取器」窗口或残留的 Chrome 后重试"})
            else:
                emit({"ok": False, "error": f"启动 Chrome 失败（装了 Chrome 吗？）：{msg}"})
            return 1
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        details: list[dict] = []
        mp4s: dict[str, str] = {}

        async def on_resp(resp):
            u = resp.url
            if "aweme/detail" in u:
                try:
                    details.append(await resp.json())
                except Exception:
                    pass
            elif "douyinvod.com" in u:
                ct = (resp.headers or {}).get("content-type", "")
                if "video" in ct:
                    mp4s.setdefault(u.split("?")[0], u)

        page.on("response", lambda r: asyncio.create_task(on_resp(r)))

        try:
            aid = await resolve_aweme_id(ctx, a.target)
        except Exception as e:
            emit({"ok": False, "error": str(e)})
            await ctx.close()
            return 1
        log(f"[douyin] aweme_id={aid}")

        try:
            await page.goto(f"https://www.douyin.com/video/{aid}",
                            wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            log(f"[douyin] goto warn: {e}")
        await page.wait_for_timeout(13000)

        # 风控页判定
        try:
            cur = page.url
            ttl = await page.title()
        except Exception:
            cur, ttl = "", ""
        if "verify" in cur.lower() or "验证码" in ttl or "登录" in ttl:
            if not a.solve:
                emit({"ok": False, "code": "captcha",
                      "error": "抖音要求安全验证：请先点界面上的『抖音授权』登录一次（只需一次）"})
                await ctx.close()
                return 1
            log("[douyin] 窗口已可见：请登录抖音并过掉滑块验证（最多 300 秒）…")
            ok_streak = 0
            for _ in range(150):
                await asyncio.sleep(2)
                try:
                    t = await page.title()
                    u = page.url
                except Exception:
                    break
                blob = (t + " " + u).lower()
                if any(k in blob for k in ("验证码", "captcha", "verify", "登录")):
                    ok_streak = 0
                    continue
                ok_streak += 1
                if ok_streak >= 2:
                    log("[douyin] 验证已过，等视频流出现…")
                    break
            try:
                playing = await page.evaluate(
                    "()=>{const v=document.querySelector('video');return !!(v&&!v.paused)}")
                if not playing:
                    await page.mouse.click(720, 450)
                    log("[douyin] 已点击播放器")
            except Exception as e:
                log(f"[douyin] play click warn: {e}")
            await page.wait_for_timeout(15000)

        title = re.sub(r"\s*-\s*抖音\s*$", "", (ttl or "").strip()) or f"douyin_{aid}"

        stream = None
        detail = next((d["aweme_detail"] for d in details if d.get("aweme_detail")), None)
        if detail:
            v = detail.get("video", {}) or {}
            brs = [b for b in (v.get("bit_rate") or [])
                   if (b.get("play_addr") or {}).get("url_list")]
            if brs:
                best = max(brs, key=lambda b: (b["play_addr"].get("width", 0)))
                stream = best["play_addr"]["url_list"][0]
                log(f"[douyin] detail 路径 {best['play_addr'].get('width')}x"
                    f"{best['play_addr'].get('height')}")
            title = (detail.get("desc") or "").strip() or title
            author = (detail.get("author") or {}).get("nickname") or ""
            if author:
                title = f"{author} - {title}"

        if not stream and mp4s:
            best_size, best_url = 0, None
            for key, u in mp4s.items():
                try:
                    r = await ctx.request.get(u, headers={
                        "Range": "bytes=0-1", "Referer": "https://www.douyin.com/",
                        "User-Agent": UA})
                    m = re.search(r"/(\d+)", r.headers.get("content-range", "") or "")
                    size = int(m.group(1)) if m else 0
                    log(f"[douyin] 候选 {size/1e6:6.1f}MB {key[-48:]}")
                    if size > best_size:
                        best_size, best_url = size, u
                except Exception:
                    continue
            stream = best_url
            if best_url:
                log(f"[douyin] 选中 {best_size/1e6:.1f}MB")

        if not stream and not details and not mp4s:
            # 页面可能还没开始播放：刷新一次再等，重试最多 2 轮
            for attempt in range(2):
                log(f"[douyin] 还没抓到流，刷新页面重试（{attempt + 1}/2）…")
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=60000)
                except Exception as e:
                    log(f"[douyin] reload warn: {e}")
                await page.wait_for_timeout(8000)
                try:
                    playing = await page.evaluate(
                        "()=>{const v=document.querySelector('video');return !!(v&&!v.paused)}")
                    if not playing:
                        await page.mouse.click(720, 450)
                except Exception:
                    pass
                await page.wait_for_timeout(9000)
                if details or mp4s:
                    break
            detail = next((d["aweme_detail"] for d in details if d.get("aweme_detail")), None)
            if detail:
                v = detail.get("video", {}) or {}
                brs = [b for b in (v.get("bit_rate") or [])
                       if (b.get("play_addr") or {}).get("url_list")]
                if brs:
                    best = max(brs, key=lambda b: (b["play_addr"].get("width", 0)))
                    stream = best["play_addr"]["url_list"][0]
                    log(f"[douyin] detail 路径 {best['play_addr'].get('width')}x"
                        f"{best['play_addr'].get('height')}")
            if not stream and mp4s:
                best_size, best_url = 0, None
                for key, u in mp4s.items():
                    try:
                        r = await ctx.request.get(u, headers={
                            "Range": "bytes=0-1", "Referer": "https://www.douyin.com/",
                            "User-Agent": UA})
                        m = re.search(r"/(\d+)", r.headers.get("content-range", "") or "")
                        size = int(m.group(1)) if m else 0
                        log(f"[douyin] 候选 {size/1e6:6.1f}MB {key[-48:]}")
                        if size > best_size:
                            best_size, best_url = size, u
                    except Exception:
                        continue
                stream = best_url
                if best_url:
                    log(f"[douyin] 选中 {best_size/1e6:.1f}MB")

        if not stream:
            emit({"ok": False, "error": "没抓到视频流（可能已删除/私密，或需要登录抖音账号）"})
            await ctx.close()
            return 1

        dst = os.path.join(a.out, safe_name(title) + ".mp4")
        base, ext = os.path.splitext(dst)
        i = 1
        while os.path.exists(dst):
            dst = f"{base}_{i}{ext}"
            i += 1

        try:
            import fastdl
            last = [0.0]

            def prog(p, s, e):
                now = time.time()
                if now - last[0] < 2.0 and p < 99.9:
                    return
                last[0] = now
                log(f"[douyin] {p:5.1f}% {s} {('剩 ' + e) if e else ''}".rstrip())

            total = fastdl.download(
                stream, dst,
                headers={"Referer": "https://www.douyin.com/", "User-Agent": UA},
                threads=a.threads,
                on_log=log,
                on_progress=prog,
            )
        except Exception as e:
            emit({"ok": False, "error": f"下载失败：{e}"})
            if a.solve:
                await asyncio.sleep(3)
            await ctx.close()
            return 1
        if total < 50_000:
            emit({"ok": False, "error": f"下载到的文件只有 {total/1024:.0f}KB，可能是占位/试看片段"})
            if a.solve:
                await asyncio.sleep(3)
            await ctx.close()
            return 1
        log(f"[douyin] {total/1e6:.1f} MB -> {dst}")
        if a.solve:
            await asyncio.sleep(3)
        emit({"ok": True, "path": dst, "title": title})
        await ctx.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
