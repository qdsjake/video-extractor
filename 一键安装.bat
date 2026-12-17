@echo off
setlocal
cd /d "%~dp0"

echo ==========================================
echo   视频提取器 - 一键安装（只需跑一次）
echo ==========================================
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 没找到 Python。请先安装 Python 3.11 并勾选 "Add python.exe to PATH"。
  echo        下载地址: https://www.python.org/downloads/release/python-3119/
  echo.
  pause
  exit /b 1
)

if not exist "venv\Scripts\python.exe" (
  echo [1/3] 创建虚拟环境 venv ...
  python -m venv venv
  if errorlevel 1 (
    echo [错误] 创建虚拟环境失败。请确认 Python 3.11 安装完整。
    pause
    exit /b 1
  )
) else (
  echo [1/3] 已存在 venv，跳过创建。
)

echo.
echo [2/3] 安装依赖（国内走清华源，约 1-3 分钟）...
venv\Scripts\python.exe -m pip --version >nul 2>nul
if errorlevel 1 (
  echo       venv 内缺少 pip，先补装 pip ...
  venv\Scripts\python.exe -m ensurepip --upgrade
)
venv\Scripts\python.exe -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple --disable-pip-version-check
if errorlevel 1 (
  echo.
  echo 清华源安装失败，改用官方源重试 ...
  venv\Scripts\python.exe -m pip install -r requirements.txt --disable-pip-version-check
  if errorlevel 1 (
    echo [错误] 依赖安装失败。请检查网络后重新运行本脚本。
    pause
    exit /b 1
  )
)

echo.
echo [3/3] 检查 ffmpeg ...
where ffmpeg >nul 2>nul
if errorlevel 1 (
  echo      [提示] 没找到 ffmpeg。可执行下面这条命令安装（装完重开本窗口）：
  echo            winget install Gyan.FFmpeg
  echo      没有 ffmpeg 时无法合并音视频 / 转 MP3 / 提取文字。
) else (
  echo      ffmpeg 已就绪。
)

echo.
echo ==========================================
echo   安装完成！双击 "启动.vbs" 即可打开窗口。
echo ==========================================
echo.
pause
