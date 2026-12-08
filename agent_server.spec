# -*- mode: python ; coding: utf-8 -*-
# ============================================================
# AGENT OPS HUD — PyInstaller 打包配置 (跨平台: macOS / Windows)
#   用法: pyinstaller agent_server.spec --noconfirm
#   产物: dist/agent_server        (macOS)
#         dist/agent_server.exe    (Windows)
# 对应命令行等价参数: --onefile --noconsole
# ============================================================
import sys
from PyInstaller.utils.hooks import collect_all

datas = []
binaries = []
hiddenimports = []

# openai / aiohttp (同端口 WS + OpenAI 兼容代理) 及其数据文件完整收集
for _pkg in ('openai', 'aiohttp'):
    _d, _b, _h = collect_all(_pkg)
    datas += _d
    binaries += _b
    hiddenimports += _h

hiddenimports += [
    'psutil', 'distro', 'certifi', 'anyio', 'httpx', 'httpcore',
    'h11', 'sniffio', 'pydantic', 'pydantic_core', 'typing_extensions',
    'aiosignal', 'frozenlist', 'multidict', 'yarl', 'async_timeout', 'attrs',
]

excludes = [
    'tkinter', 'matplotlib', 'numpy', 'pandas', 'PIL', 'scipy',
    'pytest', 'IPython', 'notebook', 'setuptools', 'pip',
]

if sys.platform == 'darwin':
    # macOS 构建时剔除 Windows 专用自动化依赖（代码内按平台动态 import）
    excludes += ['pyautogui', 'pyperclip', 'pygetwindow', 'keyboard', 'pywin32']

a = Analysis(
    ['agent_server.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='agent_server',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,          # --noconsole: 不弹出终端窗口
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,       # 默认本机架构 (CI 中按 runner 分别出 arm64 / x64)
    codesign_identity=None,
    entitlements_file=None,
)
