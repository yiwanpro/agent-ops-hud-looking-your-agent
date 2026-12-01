@echo off
REM ============================================================
REM AGENT OPS HUD — Windows 一键构建脚本
REM 流水线: PyInstaller 编译 sidecar 独立二进制 → electron-builder 打 NSIS .exe
REM 前置: 已安装 Python 3.10+ (含 pip) 与 Node.js 18+
REM 用法: 在 desktop 目录双击或执行 build.cmd
REM ============================================================
cd /d "%~dp0"
set "ROOT=.."

echo [1/4] Compile sidecar binary (PyInstaller --onefile --noconsole) ...
if exist "%ROOT%\.venv_build" rmdir /s /q "%ROOT%\.venv_build"
if exist "%ROOT%\build" rmdir /s /q "%ROOT%\build"
if exist "%ROOT%\dist" rmdir /s /q "%ROOT%\dist"
if exist bin rmdir /s /q bin
mkdir bin

python -m venv "%ROOT%\.venv_build" || goto :err
"%ROOT%\.venv_build\Scripts\python.exe" -m pip install --upgrade pip || goto :err
"%ROOT%\.venv_build\Scripts\pip.exe" install -r "%ROOT%\requirements.txt" || goto :err
"%ROOT%\.venv_build\Scripts\pyinstaller.exe" --noconfirm --distpath "%ROOT%\dist" --workpath "%ROOT%\build" --specpath "%ROOT%" "%ROOT%\agent_server.spec" || goto :err
copy /y "%ROOT%\dist\agent_server.exe" "bin\agent_server.exe" || goto :err
dir bin

echo [2/4] Install Electron deps ...
if not exist node_modules call npm install

echo [3/4] electron-builder NSIS x64 ...
call npx electron-builder --win nsis --x64
echo Done - installers in release\*.exe
goto :eof

:err
echo BUILD FAILED (see output above)
exit /b 1
