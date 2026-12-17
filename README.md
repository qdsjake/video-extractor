# 视频提取器 · Video Extractor

**Windows 桌面视频下载 + 语音转文字工具** — 粘贴链接，自动识别平台，选画质，点一下就开始下。
支持 **抖音、B站、YouTube、TikTok、快手、小红书、微博、X、腾讯、优酷、爱奇艺** 等 15+ 平台，无字幕视频还能在**本机**把语音转成带时间戳的文字稿。

![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/Platform-Windows-0078D6?logo=windows&logoColor=white)
![GUI](https://img.shields.io/badge/GUI-tkinter-4B8BBE)
![yt-dlp](https://img.shields.io/badge/core-yt--dlp-red)
![Playwright](https://img.shields.io/badge/browser-Playwright-2EAD33?logo=playwright&logoColor=white)
![Whisper](https://img.shields.io/badge/ASR-faster--whisper-FF6F61)
![License](https://img.shields.io/badge/License-MIT-green)

![演示：粘贴一个 B 站链接，下载 1080P](docs/demo.gif)

**技术栈**：Python 3.11 · tkinter · yt-dlp · Playwright · ffmpeg · faster-whisper（CTranslate2）

**代码量**：约 2500 行 Python，6 个模块（GUI / 调度引擎 / 抖音专用通道 / 嗅探兜底 / 多线程下载器 / 讲稿引擎），无框架依赖。

---

## 1. 能力概览

| 场景 | 实现路径 |
|---|---|
| YouTube / TikTok / X / Instagram / Vimeo | yt-dlp，按站点自动切换代理（探测本地 7897 端口存活） |
| B站 / 快手 / 小红书 / 微博 / 西瓜 / 腾讯 / 优酷 / 爱奇艺 / 网易云 | yt-dlp 直连 |
| 抖音 | 手机 UA 取分享页 SSR 直链，**免登录免验证码**；失败再降级 Playwright 双路取流（见 §3.2） |
| yt-dlp 不认识的站点 / blob 播放器 | 浏览器嗅探：抓页面自己发出的 m3u8 / mp4，ffmpeg 落盘 |
| 无字幕视频 → 文字稿 | 只下音轨，faster-whisper 本机转写（GPU/CPU 自适应），**不上传任何服务器** |
| 有字幕视频 → 文字稿 | 平台字幕优先，几秒出稿，不下载视频 |

其他：批量粘贴（支持抖音分享口令自动抠链接）、画质档位（最高/1080P/720P/480P/仅音频 MP3）、1–5 路并发、实时进度/速度/ETA、队列双击播放、IDM 式多线程分段下载。

### 和常见做法比

| 常见做法 | 本工具 |
|---|---|
| 装 yt-dlp 敲命令行、记参数、记 `-f` 格式串 | 图形界面：粘贴 → 选画质 → 点开始，抖音分享口令直接粘 |
| 抖音弹验证码、必须登录、cookie 过期就废 | 走分享页 SSR 直链，**不登录、不弹验证、不启浏览器**；真被风控才走登录态兜底 |
| yt-dlp 不认识的站点只能放弃 | 自动降级到浏览器媒体流嗅探（m3u8/mp4），ffmpeg 落盘 |
| 想转文字稿要传第三方平台 / 自己装模型折腾 | 一条命令在本机跑 Whisper，**不上传任何数据**；有字幕直接秒出 |
| 下载器只能一个个等 | 1–5 路并发 + 16 线程分段，单文件实测 27MB/s |

### 支持平台

| 平台 | 路径 |
|---|---|
| 抖音 | 分享页 `_ROUTER_DATA` → `play` 直链（免登录）；兜底 Playwright 持久化登录态 |
| B站 / 快手 / 小红书 / 微博 / 西瓜 / 腾讯 / 优酷 / 爱奇艺 / 网易云 | yt-dlp 直连 |
| YouTube / TikTok / X / Instagram / Vimeo | yt-dlp + 自动代理分流 |
| 其它任意站点 | 浏览器嗅探兜底 |

---

## 2. 架构

```
app.py          GUI 主程序（tkinter）：任务队列、线程池、主线程消息泵、单实例保护
  │
  ├─ core.py         调度引擎：URL 提取 → 平台识别 → 代理决策 → 四层下载策略与降级
  │    ├─ douyin.py    抖音专用：分享页 SSR 直链（默认） + Playwright 拦截（兜底）
  │    ├─ sniff.py     长尾兜底：浏览器媒体流嗅探 → fastdl / ffmpeg 落盘
  │    └─ fastdl.py    IDM 式多线程分段下载（Range 探测 / 预分配 / 偏移写 / 断点续）
  │
  └─ transcribe.py   讲稿引擎：平台字幕优先 → 本地语音转写 → 带时间戳 txt + 总结提示词
```

**线程模型**：GUI 主线程只做渲染；每个任务在 `ThreadPoolExecutor` 里跑；worker 通过 `queue.Queue` 把进度、日志、状态回传主线程，由 `_pump()` 定时消费。tkinter 变量只在主线程读写（worker 里碰 `self.var_*` 会偶发崩溃，这是踩过的坑）。

**降级链**：任何一层失败都不会让整个任务失败——yt-dlp 解析失败 → 转浏览器嗅探；分段下载失败 → 退回单线程；GPU 库缺失 → 退回 CPU；huggingface 连不上 → 自动换 hf-mirror。

---

## 3. 核心技术点

### 3.1 四层下载策略

```
链接 ──▶ 平台识别 ──▶ 抖音？ ──是──▶ douyin.py（分享页直链；失败再开浏览器）
                │否
                ▼
          yt-dlp 解析 ──成功──▶ 单文件直链？ ──是──▶ fastdl.py 多线程分段
                │                    │否（DASH/HLS 分片）
                │                    └──▶ yt-dlp 自身分片并发
                │失败
                ▼
          浏览器嗅探（sniff.py）──▶ mp4 直链 → fastdl；m3u8 → ffmpeg
```

### 3.2 抖音：直链优先，浏览器兜底

**默认全程不用登录、不会弹验证码**：

1. 短链 / 分享口令 → HTTP 重定向拿到 `aweme_id`；
2. 用**手机 UA** 请求 `https://www.iesdouyin.com/share/video/<id>/`，解析 SSR 里的 `_ROUTER_DATA`
   → `videoInfoRes.item_list[0].video`（标题、作者、`play_addr`、分辨率）；
3. `play_addr` 是带水印的 `playwm`，把 `/playwm/` 换成 `/play/`、`ratio=720p` 换成 `ratio=1080p`，
   跟着 302 到 `*.douyinvod.com` 的 CDN mp4 直链；
4. 交给 `fastdl.py` 多线程分段下载（实测 1080P 4.4MB / 4 线程 1.6s）。

**兜底**（直连被风控或页面改版时才走）：Playwright 复用持久化 profile 拦截 `aweme/detail`
或播放器自己拉的 CDN 流；第一次 `--login` 过滑块后优雅关闭写盘 cookie，之后全程 headless。
界面的「抖音授权」按钮只在兜底时需要点。

### 3.3 IDM 式多线程分段下载（`fastdl.py`）

- 用 `GET Range: bytes=0-0` 探测总大小与 Range 支持（比 HEAD 可靠）；
- 服务器支持 Range 且文件 ≥ 2×最小分段时，`f.truncate(total)` 预分配文件，切 N 段；
- N 个线程各自带 `Range: bytes=s-e` 拉自己的区间，`seek(pos)` 按偏移写进同一个文件；
- 每段失败自动从当前偏移续传（重试 5 次）；非 206 响应视为分段失败；
- 兜底：服务器不支持 Range / 文件太小 / 线程设为 1 / 带 cookies / 分段失败 → 全部退回单线程或 yt-dlp 常规下载。

实测（同一个 42 分钟 B站视频的音轨，40.8MB）：

| 线程 | 实际传输耗时 | 吞吐 | 总耗时（含解析 + 转 MP3） |
|---|---|---|---|
| 1（关闭分段） | ~30s | — | 39.0s |
| 16 | **1.4s** | 27.5 MiB/s | 30.8s |

传输环节快约 20 倍；剩下的时间主要是 ffmpeg 转码。

### 3.4 讲稿双路：字幕优先 → 本地转写（`transcribe.py`）

1. **字幕优先**：yt-dlp 拉人工字幕/自动字幕，支持 VTT / SRT / ASS / JSON 四种格式解析，按语言打分选最优；几秒出稿，零算力开销。
2. **没字幕**：只下音轨（不下载视频），ffmpeg 抽音轨后交给 faster-whisper 本机识别。
   - GPU 探测：把 venv 里 `nvidia-*-cu12` 的 DLL 目录挂进 PATH，再实际 `WinDLL` 加载 `cublas64_12.dll` / `cudnn64_9.dll` 验证，通过后 `cuda + float16`，否则 `cpu + int8`；
   - 解码参数：`beam_size=5`、`vad_filter=True`（静音 500ms 切分）、`condition_on_previous_text=False`（防止上下文带偏）、简体中文 `initial_prompt`；
   - **Whisper 鬼打墙修复**：抢话/口水音会让模型把同一个词重复几十遍，`squeeze_repeats()` 用正则把连续重复 3 次以上的短语压回 1 次。

实测（7.6 分钟 B站视频）：CPU 约 2.5 分钟，GPU 十几秒。

产出 `<标题>.txt`（带 `[mm:ss]` 时间戳），并可一键复制「总结提示词 + 全文」粘贴给任意 AI 生成结论。

### 3.5 代理策略

`proxy_alive()` 探测 `127.0.0.1:7897`（Clash 默认端口）是否可连；`proxy_for(site, mode)` 按站点决定走代理还是直连——境外站点自动走代理，国内站点直连；界面可强制「走 / 不走 / 自动」。

---

## 4. 安装

**前置**：Windows 10/11、Python 3.11、[ffmpeg](https://www.gyan.dev/ffmpeg/builds/)（在 PATH 里，或放在 `C:\ffmpeg\bin`）。境外站点需要本地代理（Clash / v2ray 等，端口 7897）。

### 方式 A：一键安装（推荐）

1. 下载本仓库（`Code → Download ZIP`，或 `git clone`）
2. 双击 **`一键安装.bat`** —— 自动建 venv、装依赖、检查 ffmpeg
3. 双击 **`启动.vbs`** —— 打开窗口（无黑框）

```bash
git clone https://github.com/qdsjake/video-extractor.git
cd video-extractor
```

### 方式 B：手动

```bash
python -m venv venv
venv\Scripts\python.exe -m pip install -r requirements.txt

# 可选：NVIDIA 显卡加速
venv\Scripts\python.exe -m pip install nvidia-cublas-cu12 nvidia-cudnn-cu12
```

![界面截图](docs/screenshot.png)

> 抖音与嗅探模块通过 Playwright 以 `channel="msedge"` 驱动**系统已安装的 Edge**，不需要额外下载浏览器。

## 5. 使用

```bash
# 双击 启动.vbs（无黑框），或：
venv\Scripts\pythonw.exe app.py
```

1. 粘贴链接（一行一个，支持抖音分享口令）
2. 选保存目录、画质；模式选「下载视频」或「提取文字（讲稿）」
3. 点开始

命令行同样可用：

```bash
# 下载
venv\Scripts\python.exe core.py "<链接>" ./downloads
# 只要讲稿（--model fast|balanced|accurate|ultra，--no-subs 强制走语音转写）
venv\Scripts\python.exe transcribe.py "<链接>" ./downloads
```

**本地文件也能转写**：把已下载的视频/音频路径直接粘进输入框（`E:\xxx.mp4` 或 `file:///` 都行），会跳过字幕和下载，直接抽音轨转写。

**默认保存目录**按以下顺序解析：环境变量 `VIDEO_EXTRACT_OUT` → 程序目录下 `local_config.json` 的 `out_dir` → `<程序目录>/downloads`。

### 模型档位

| 选项 | 模型 | 说明 |
|---|---|---|
| 快速 | base | 最省时间，清晰人声够用 |
| 均衡 | small | 便宜量足 |
| 精准（默认） | medium | 中文明显更准，标点也正常 |
| 最强 | large-v3-turbo | 贵，CPU 上很慢 |

首次使用某个模型需要下载（small ≈ 480MB，medium ≈ 1.5GB），下完缓存到本地。

---

## 6. 常见问题

| 现象 | 原因 / 处理 |
|---|---|
| 抖音提示`安全验证 / Fresh cookies are needed` | 正常情况下**不会出现**（默认走直链免登录）。真弹了说明直连被风控：点界面右上「抖音授权」过一次滑块，之后复用 |
| `Unsupported URL` | yt-dlp 不认识 → 自动转浏览器嗅探；嗅探也失败通常是 DRM 加密内容 |
| `ffmpeg 拉流失败` | m3u8 分片 403/加密，多为需要登录的付费内容 |
| B站 1080P+ 下不了 | 720P 及以下免费；高码率/大会员内容需导出 cookies.txt（Netscape 格式）后点「🍪 Cookies」载入 |
| YouTube 全部失败 | 没开代理。界面左下会显示代理检测结果 |
| 下下来是 0 字节 / 很小 | 多为试看片段，换清晰度或补 cookies |
| 视频下好了却报「抖音抓取失败」 | GUI 用 `pythonw.exe` 启动，它没有 stdout/stderr，派子进程必须用 `python.exe`（`core._child_python()` 统一处理）。改完代码记得重启程序 |
| 站点解析突然全挂 | 先升级 yt-dlp：`venv\Scripts\python.exe -m pip install -U yt-dlp` |

### 几个容易踩的坑（改代码前先看）

- **子进程解释器**：`启动.vbs` 用 `pythonw.exe` 跑 GUI，`sys.executable` 就是 pythonw。抖音/嗅探都靠读子进程 stdout 末行的 JSON，解释器错了就会「文件下好了但报失败」，所以 `core.PY` 统一走 `_child_python()` 并设 `PYTHONIOENCODING=utf-8`。
- **字幕必须 `download=True`**：yt-dlp 只有在 `download=True`（配 `skip_download`）时才真的把字幕写盘，只 `download=False` 拿不到文件。
- **多线程接管要判格式**：yt-dlp 的 `build_format_selector` 对 DASH 会返回没有顶层 `url`、带 `requested_formats` 的合并项。只有「有顶层 url + 无 fragments + 协议是 http(s)」才接管，否则交给 yt-dlp 自己按分片并发。
- **过抖音验证时别手动杀浏览器进程**：杀太快 cookie 来不及落盘，会白过。

---

## 7. 说明与边界

- 仅用于个人学习与研究用途。请遵守各平台服务条款与版权规定，不要用于批量搬运或商业用途。
- 不支持、也不尝试绕过 DRM 加密内容。
- 工具本身不上传任何数据：视频下载到本地，语音转写在本机完成（模型文件首次从 Hugging Face 或其镜像下载）。
- 抖音默认走免登录直链；只有被风控时才用本机登录态（浏览器 profile），profile 目录不会进入版本库。

---

## English TL;DR

**Video Extractor** — a Windows desktop app (Python + tkinter) that downloads videos from 15+ platforms
(Douyin, Bilibili, YouTube, TikTok, Xiaohongshu, Weibo, …) and transcribes them to timestamped text locally.

What's inside:

- **Four-layer fallback pipeline**: yt-dlp → Douyin-specific Playwright interception (two independent stream paths) → browser media sniffing for unknown sites → ffmpeg pull.
- **IDM-style multi-threaded downloader** (`fastdl.py`): Range probing, pre-allocation, per-thread offset writes, resume on failure — ~20× faster transfer on the same 40 MB file (30s → 1.4s).
- **Local speech-to-text** (`transcribe.py`): platform subtitles first, faster-whisper (CTranslate2) with CUDA/CPU auto-detection otherwise; no data leaves the machine.
- **Thread-safe tkinter architecture**: single GUI thread + `ThreadPoolExecutor` workers + message queue pumping, throttled progress callbacks.

Install: double-click `一键安装.bat`, then `启动.vbs`.

---

## 声明

本项目仅用于个人学习与研究，请遵守各平台服务条款与版权规定。
如果它对你有用，点个 ⭐ Star 是我继续维护的动力。
