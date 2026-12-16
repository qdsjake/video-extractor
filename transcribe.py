"""transcribe.py —— 视频 → 文字（讲稿）

路径优先级：
  1. 平台字幕（yt-dlp 抓 CC / 自动字幕）—— 秒级出稿，零算力
  2. 本地语音转写（faster-whisper）—— 没字幕时兜底

产出：<标题>.txt（带时间戳分段），可直接喂给 AI 做总结。
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import core  # noqa: E402

ProgressCB = Callable[[float, str, str], None]
LogCB = Callable[[str], None]

SUB_LANGS = ["zh-Hans", "zh-CN", "zh", "zh-Hant", "en", "ja", "ko"]
AUDIO_EXT = {".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg", ".opus", ".weba"}

# 模型档位：名字 → (faster-whisper 模型名, 说明)
MODELS = {
    "fast": ("base", "快速（base，最省时间）"),
    "balanced": ("small", "均衡（small）"),
    "accurate": ("medium", "精准（medium，推荐）"),
    "ultra": ("large-v3-turbo", "最强（large-v3-turbo）"),
}


@dataclass
class Transcript:
    ok: bool = False
    path: str = ""          # 讲稿 txt 路径
    text: str = ""          # 纯文字（不含时间戳）
    title: str = ""
    source: str = ""        # "字幕" / "语音转写"
    duration: float = 0.0
    error: str = ""
    extra: dict = field(default_factory=dict)


# ── 字幕解析 ──────────────────────────────────────────────────────────
_TAG = re.compile(r"<[^>]+>")
_TS_VTT = re.compile(r"(\d{1,2}:)?(\d{2}):(\d{2})[.,](\d{1,3})")


def _ts_sec(s: str) -> float:
    m = _TS_VTT.search(s or "")
    if not m:
        return 0.0
    h = int(m.group(1)[:-1]) if m.group(1) else 0
    return h * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4)) / 1000.0


def _parse_vtt_srt(raw: str) -> list[tuple[float, str]]:
    """VTT / SRT → [(开始秒, 文本)]，自动字幕的滚动重复行会被去重。"""
    out: list[tuple[float, str]] = []
    seen: list[str] = []
    cur = 0.0
    for block in re.split(r"\r?\n\r?\n", raw.replace("\ufeff", "")):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        # 找时间轴行
        ti = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if ti is None:
            continue
        cur = _ts_sec(lines[ti].split("-->")[0])
        body = [_TAG.sub("", ln) for ln in lines[ti + 1:]]
        body = [re.sub(r"\s+", " ", b).strip() for b in body]
        body = [b for b in body if b and b not in ("♪", "[音乐]", "[Music]")]
        if not body:
            continue
        text = " ".join(body)
        # 自动字幕会把上一句的尾巴重复一遍
        if any(text == s or text in s for s in seen[-8:]):
            continue
        seen.append(text)
        out.append((cur, text))
    return out


def _parse_ass(raw: str) -> list[tuple[float, str]]:
    out = []
    for ln in raw.splitlines():
        if not ln.startswith("Dialogue:"):
            continue
        parts = ln.split(",", 9)
        if len(parts) < 10:
            continue
        def _t(s):
            h, m, rest = s.strip().split(":")
            sec = float(rest)
            return int(h) * 3600 + int(m) * 60 + sec
        try:
            start = _t(parts[1])
        except Exception:
            continue
        text = re.sub(r"\{[^}]*\}", "", parts[9]).replace("\\N", " ").strip()
        if text:
            out.append((start, text))
    return out


def _parse_json(raw: str) -> list[tuple[float, str]]:
    """B站 bcc / 通用 json 字幕：{"body":[{"from":0.1,"to":1.2,"content":"…"}]}"""
    out = []
    try:
        d = json.loads(raw)
    except Exception:
        return out
    items = d.get("body") or d.get("events") or d.get("segments") or []
    for it in items:
        if not isinstance(it, dict):
            continue
        t = it.get("from", it.get("start", it.get("tStartMs", 0)))
        try:
            t = float(t)
        except Exception:
            t = 0.0
        if "tStartMs" in it:
            t = t / 1000.0
        txt = it.get("content") or it.get("text") or ""
        if isinstance(txt, list):  # YouTube json3
            txt = "".join(x.get("utf8", "") for x in txt if isinstance(x, dict))
        txt = _TAG.sub("", str(txt)).strip()
        if txt and txt not in ("\n",):
            out.append((t, txt))
    return out


def parse_subtitle_file(path: str) -> list[tuple[float, str]]:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            raw = f.read()
    except OSError:
        return []
    ext = os.path.splitext(path)[1].lower()
    if ext == ".ass":
        return _parse_ass(raw)
    if ext == ".json":
        return _parse_json(raw)
    return _parse_vtt_srt(raw)


def _lang_score(name: str) -> int:
    n = name.lower()
    if "zh-hans" in n or "zh-cn" in n:
        return 0
    if n.startswith("zh"):
        return 1
    if n.startswith("en"):
        return 2
    return 5


def fetch_subtitles(url: str, workdir: str, proxy: Optional[str] = None,
                    cookies_file: Optional[str] = None,
                    on_log: Optional[LogCB] = None
                    ) -> Optional[tuple[list[tuple[float, str]], str, float]]:
    """抓平台字幕。拿不到返回 None；拿到返回 (分段, 标题, 时长)。"""
    from yt_dlp import YoutubeDL

    os.makedirs(workdir, exist_ok=True)
    opts = {
        "skip_download": True,
        "writesubs": True,
        "writeautomaticsub": True,
        "subtitleslangs": SUB_LANGS,
        "outtmpl": os.path.join(workdir, "sub.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "windowsfilenames": True,
        "socket_timeout": 20,
    }
    if proxy:
        opts["proxy"] = proxy
    if cookies_file:
        opts["cookiefile"] = cookies_file
    if core.FFMPEG_DIR:
        opts["ffmpeg_location"] = core.FFMPEG_DIR
    try:
        with YoutubeDL(opts) as ydl:
            # 注意：必须 download=True 才会真的把字幕写盘（配合 skip_download 只下字幕）
            info = ydl.extract_info(url, download=True)
    except Exception as e:
        if on_log:
            on_log(f"[字幕] 抓取失败：{str(e)[:80]}")
        return None

    title = (info or {}).get("title") or ""
    duration = float((info or {}).get("duration") or 0)

    files = []
    for pat in ("sub*.vtt", "sub*.srt", "sub*.ass", "sub*.json"):
        files += glob.glob(os.path.join(workdir, pat))
    if not files:
        if on_log:
            on_log("[字幕] 这个视频没有可用字幕，转语音识别")
        return None

    # 人工字幕优先于自动字幕，其次按语言优先级
    def rank(p):
        name = os.path.basename(p).lower()
        auto = 1 if ".auto" in name or "auto-" in name else 0
        lang = ""
        m = re.search(r"sub\.([a-zA-Z\-]+)", name)
        if m:
            lang = m.group(1)
        return (auto, _lang_score(lang))

    for p in sorted(files, key=rank):
        segs = parse_subtitle_file(p)
        if segs:
            if on_log:
                on_log(f"[字幕] 命中 {os.path.basename(p)}，共 {len(segs)} 段")
            return segs, title, duration
    if on_log:
        on_log("[字幕] 字幕文件解析为空，转语音识别")
    return None


# ── 音频 ──────────────────────────────────────────────────────────────
def ensure_audio(path: str, on_log: Optional[LogCB] = None) -> str:
    """视频 → 16k 单声道 wav（已经是音频就原样返回）。"""
    if os.path.splitext(path)[1].lower() in AUDIO_EXT:
        return path
    if not core.FFMPEG_DIR:
        raise RuntimeError("没找到 ffmpeg，无法从视频里抽音频")
    out = os.path.splitext(path)[0] + ".__asr.wav"
    ff = os.path.join(core.FFMPEG_DIR, "ffmpeg.exe")
    if not os.path.exists(ff):
        ff = "ffmpeg"
    if on_log:
        on_log("[音频] 抽取音轨…")
    p = subprocess.run([ff, "-y", "-i", path, "-vn", "-ac", "1", "-ar", "16000",
                        "-c:a", "pcm_s16le", out],
                       capture_output=True, text=True, encoding="utf-8", errors="ignore",
                       creationflags=0x08000000)
    if p.returncode != 0 or not os.path.exists(out):
        raise RuntimeError("ffmpeg 抽音轨失败：" + (p.stderr or "").strip()[-120:])
    return out


def _hf_endpoint_fix(on_log: Optional[LogCB] = None):
    """huggingface 连不上就自动换 hf-mirror。必须在 import faster_whisper 之前调用。"""
    if os.environ.get("HF_ENDPOINT"):
        return
    try:
        with socket.create_connection(("huggingface.co", 443), timeout=3):
            return
    except OSError:
        os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"
        if on_log:
            on_log("[模型] huggingface 连不上，改走 hf-mirror 镜像")


def _cuda_ready(on_log: Optional[LogCB] = None) -> bool:
    """能不能真用显卡：把 venv 里 nvidia-*-cu12 的 DLL 目录挂上，再试着加载 cuBLAS/cuDNN。
    ctranslate2 只有在真正推理时才加载这些库，缺了会直接抛错，所以这里先探一遍。"""
    import ctypes
    import glob as _glob
    root = os.path.join(HERE, "venv", "Lib", "site-packages", "nvidia")
    for d in _glob.glob(os.path.join(root, "*", "bin")):
        if os.path.isdir(d):
            try:
                os.add_dll_directory(d)
            except Exception:
                pass
            os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
    for dll in ("cublas64_12.dll", "cudnn64_9.dll"):
        try:
            ctypes.WinDLL(dll)
        except OSError:
            return False
    try:
        import ctranslate2
        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False


_REPEAT = re.compile(r"(.{1,12}?)(?:[\s，,、。！？!?]*\1){2,}")


def squeeze_repeats(t: str) -> str:
    """Whisper 遇到抢话/口水音会「鬼打墙」，把连续重复 3 次以上的短语压回 1 次。"""
    if not t or len(t) > 2000:
        return t
    try:
        return _REPEAT.sub(r"\1", t)
    except Exception:
        return t


def asr(audio_path: str, model_key: str = "accurate", device: str = "auto",
        on_progress: Optional[ProgressCB] = None, on_log: Optional[LogCB] = None
        ) -> list[tuple[float, float, str]]:
    """faster-whisper 转写 → [(开始, 结束, 文本)]"""
    _hf_endpoint_fix(on_log)
    from faster_whisper import WhisperModel

    name = MODELS.get(model_key, MODELS["accurate"])[0]
    dev, ctype = "cpu", "int8"
    if device in ("auto", "cuda") and _cuda_ready(on_log):
        dev, ctype = "cuda", "float16"
    elif on_log and name in ("medium", "large-v3-turbo"):
        on_log("[转写] 没用到显卡，大模型在 CPU 上偏慢，嫌慢可以先选「均衡（small）」")

    def _load(d, c):
        if on_log:
            on_log(f"[转写] 加载模型 {name}（{d}/{c}），首次使用需要下载模型…")
        return WhisperModel(name, device=d, compute_type=c, cpu_threads=os.cpu_count() or 8)

    def _run(model, d):
        if on_log:
            on_log(f"[转写] 开始识别（{d}），长视频会慢一些，进度条在走就别急")
        segs_iter, info = model.transcribe(
            audio_path,
            beam_size=5,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500},
            condition_on_previous_text=False,
            initial_prompt="以下是普通话的句子，使用简体中文。",
        )
        total = float(getattr(info, "duration", 0) or 0)
        res: list[tuple[float, float, str]] = []
        last = [0.0]
        for s in segs_iter:
            txt = squeeze_repeats((s.text or "").strip())
            if txt:
                res.append((float(s.start), float(s.end), txt))
            if on_progress and total:
                now = time.time()
                pct = min(99.0, s.end / total * 100)
                if now - last[0] > 0.4 or pct >= 99:
                    last[0] = now
                    left = max(0.0, total - s.end)
                    on_progress(pct, f"转写中 {s.end/60:.1f}/{total/60:.1f} 分钟",
                                f"{int(left//60)}分{int(left%60):02d}秒" if left > 60
                                else f"{int(left)}秒")
        if on_progress:
            on_progress(100.0, "", "")
        return res

    try:
        model = _load(dev, ctype)
        return _run(model, dev)
    except Exception as e:
        # 显卡驱动库（cublas/cudnn）缺失是常见情况，ct2 在真正推理时才报错 → 整体退回 CPU 重来
        if dev == "cuda":
            if on_log:
                on_log(f"[转写] 显卡不可用（{str(e)[:70]}），退回 CPU 重试")
            model = _load("cpu", "int8")
            return _run(model, "cpu")
        raise


# ── 输出 ──────────────────────────────────────────────────────────────
def fmt_ts(sec: float) -> str:
    sec = max(0, int(sec))
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def write_transcript(outdir: str, title: str, segs: list, source: str, url: str) -> str:
    os.makedirs(outdir, exist_ok=True)
    base = core.safe_name(title or "讲稿", 80)
    path = os.path.join(outdir, base + ".txt")
    i = 2
    while os.path.exists(path):
        path = os.path.join(outdir, f"{base} ({i}).txt")
        i += 1
    lines = [f"标题：{title}", f"来源：{url}", f"方式：{source}", ""]
    if segs and len(segs[0]) == 3:
        for st, _en, tx in segs:
            lines.append(f"[{fmt_ts(st)}] {tx}")
    else:
        for st, tx in segs:
            lines.append(f"[{fmt_ts(st)}] {tx}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


SUMMARY_PROMPT = """下面是一段视频的文字稿，请你用中文帮我快速搞清楚它讲了什么。

标题：{title}
链接：{url}
{extra}
请按这个格式回答：
1. 一句话结论（50 字以内，说人话）
2. 核心要点（3-6 条，每条一行）
3. 值得注意的细节（数据、争议、反常识的点，没有就写"无"）

文字稿如下：
---
{text}
"""


def build_summary_prompt(title: str, url: str, text: str, source: str = "",
                        duration: float = 0) -> str:
    extra = f"时长：{int(duration//60)} 分 {int(duration%60)} 秒　获取方式：{source}" if duration else \
            (f"获取方式：{source}" if source else "")
    return SUMMARY_PROMPT.format(title=title or "（无标题）", url=url, extra=extra, text=text)


# ── 主入口 ────────────────────────────────────────────────────────────
def transcribe(url: str, outdir: str, model_key: str = "accurate", device: str = "auto",
               proxy: Optional[str] = None, cookies_file: Optional[str] = None,
               on_progress: Optional[ProgressCB] = None, on_log: Optional[LogCB] = None,
               prefer_subtitles: bool = True, threads: int = 16) -> Transcript:
    # 本地文件（已经下好的视频/音频）：不找字幕、不再下载，直接抽音轨转写
    if os.path.isfile(url):
        return _transcribe_local(url, outdir, model_key, device, on_progress, on_log)

    site = core.detect_site(url)
    if proxy is None:
        proxy = core.proxy_for(site)

    segs = None
    source = ""
    title = ""
    duration = 0.0
    tmp = tempfile.mkdtemp(prefix="ve_sub_")
    if prefer_subtitles:
        if on_log:
            on_log("[字幕] 先找平台字幕（有字幕的话几秒就出稿）…")
        try:
            hit = fetch_subtitles(url, tmp, proxy=proxy, cookies_file=cookies_file,
                                  on_log=on_log)
        except Exception as e:
            hit = None
            if on_log:
                on_log(f"[字幕] 跳过：{str(e)[:80]}")
        if hit:
            segs, title, duration = hit
            source = "平台字幕"

    audio = ""
    if not segs:
        if on_progress:
            on_progress(2.0, "下载音频…", "")
        if on_log:
            on_log("[音频] 下载音轨（只要声音，不要画面）…")
        res = core.download(url, outdir, quality="audio", proxy=proxy,
                            cookies_file=cookies_file, threads=threads,
                            on_progress=(lambda p, s, e: on_progress(p * 0.35, s, e)
                                         if on_progress else None),
                            on_log=on_log)
        if not res.ok or not res.path:
            return Transcript(ok=False, error=res.error or "音频下载失败")
        title = res.title or ""
        audio = ensure_audio(res.path, on_log=on_log)
        try:
            segs3 = asr(audio, model_key=model_key, device=device,
                        on_progress=(lambda p, s, e: on_progress(35 + p * 0.65, s, e)
                                     if on_progress else None),
                        on_log=on_log)
        except Exception as e:
            return Transcript(ok=False, error=f"语音转写失败：{e}")
        segs = [(a, b, t) for a, b, t in segs3]
        source = "语音转写"
        if audio != res.path and os.path.exists(audio):
            try:
                os.remove(audio)
            except OSError:
                pass

    if not segs:
        return Transcript(ok=False, error="没识别出任何文字（视频可能没有人声）")

    if not title:
        title = _guess_title(url, segs)
    text = "\n".join((s[2] if len(s) == 3 else s[1]) for s in segs)
    path = write_transcript(outdir, title, segs, source, url)
    if not duration:
        duration = segs[-1][1] if len(segs[0]) == 3 else segs[-1][0]
    try:
        shutil.rmtree(tmp, ignore_errors=True)
    except Exception:
        pass
    return Transcript(ok=True, path=path, text=text, title=title, source=source,
                      duration=float(duration))


def _transcribe_local(path: str, outdir: str, model_key: str, device: str,
                      on_progress: Optional[ProgressCB], on_log: Optional[LogCB]) -> Transcript:
    title = os.path.splitext(os.path.basename(path))[0]
    if on_log:
        on_log(f"[本地] 直接用已下载的文件：{os.path.basename(path)}")
    try:
        audio = ensure_audio(path, on_log=on_log)
    except Exception as e:
        return Transcript(ok=False, error=str(e))
    try:
        segs = asr(audio, model_key=model_key, device=device, on_progress=on_progress,
                   on_log=on_log)
    except Exception as e:
        return Transcript(ok=False, error=f"语音转写失败：{e}")
    finally:
        if audio != path and os.path.exists(audio):
            try:
                os.remove(audio)
            except OSError:
                pass
    if not segs:
        return Transcript(ok=False, error="没识别出任何文字（视频可能没有人声）")
    text = "\n".join(s[2] for s in segs)
    out = write_transcript(outdir, title, segs, "语音转写（本地文件）", path)
    return Transcript(ok=True, path=out, text=text, title=title,
                      source="语音转写（本地文件）", duration=float(segs[-1][1]))


def _guess_title(url: str, segs: list) -> str:
    """字幕路径下 yt-dlp 没给我们标题，用链接尾巴兜底。"""
    tail = url.rstrip("/").split("/")[-1].split("?")[0]
    return tail[:60] or "讲稿"


if __name__ == "__main__":  # python transcribe.py <url> [outdir] [--model balanced]
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("outdir", nargs="?", default=os.path.join(HERE, "downloads"))
    ap.add_argument("--model", default="accurate", choices=list(MODELS))
    ap.add_argument("--device", default="auto", choices=["auto", "cpu", "cuda"])
    ap.add_argument("--no-subs", action="store_true")
    a = ap.parse_args()
    r = transcribe(a.url, a.outdir, model_key=a.model, device=a.device,
                   prefer_subtitles=not a.no_subs,
                   on_progress=lambda p, s, e: print(f"\r{p:5.1f}% {s} {e}   ", end=""),
                   on_log=print)
    print("\n", r.ok, r.source, r.path, r.error)
    if r.ok:
        print(f"字数：{len(r.text)}")
