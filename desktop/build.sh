#!/usr/bin/env bash
# ============================================================
# AGENT OPS HUD — macOS 一键构建脚本
# 流水线: PyInstaller 编译 sidecar 独立二进制 → electron-builder 打 .dmg
#   ./build.sh          → arm64 (Apple Silicon) .dmg
#   ./build.sh --x64    → x64 (Intel) .dmg — 需在 Intel Mac 构建 sidecar
#   ./build.sh --dir    → 只导出未打包 .app
#   ./build.sh --run    → 构建后直接启动打包好的 .app 验证
# 可用 PY=/path/to/python 指定 Python 解释器（默认 python3）
# ============================================================
set -euo pipefail
cd "$(dirname "$0")"                 # desktop/
ROOT="$(cd .. && pwd)"

ARCH="${1:-}"
case "$ARCH" in
  --x64) EB_ARCH="--x64";  PYINSTALLER_ARCH="" ;;
  *)     EB_ARCH="--arm64"; PYINSTALLER_ARCH="" ;;
esac

echo "▸ [1/4] 编译 sidecar 独立二进制 (PyInstaller --onefile --noconsole) …"
rm -rf "$ROOT/.venv_build" "$ROOT/build" "$ROOT/dist"
rm -rf bin; mkdir -p bin
"${PY:-python3}" -m venv "$ROOT/.venv_build"
"$ROOT/.venv_build/bin/pip" install -q --upgrade pip
"$ROOT/.venv_build/bin/pip" install -q -r "$ROOT/requirements.txt"
# 注意: 使用 .spec 文件时不允许 --specpath; 以 spec 所在目录为工作目录解析相对路径
( cd "$ROOT" && "$ROOT/.venv_build/bin/pyinstaller" --noconfirm \
  --distpath "$ROOT/dist" --workpath "$ROOT/build" "$ROOT/agent_server.spec" )
cp "$ROOT/dist/agent_server" bin/agent_server
chmod +x bin/agent_server
ls -lh bin/

echo "▸ [2/4] 安装 Electron 与打包器依赖 …"
[ -d node_modules ] || npm install

echo "▸ [3/4] electron-builder $EB_ARCH …"
if [ "$ARCH" = "--dir" ]; then
  npx electron-builder --dir $EB_ARCH
  echo "✓ 未打包 .app → release/mac-*/Agent Ops HUD.app"
elif [ "$ARCH" = "--run" ]; then
  npx electron-builder --dir --arm64
  APP_DIR=$(ls -d "$ROOT"/desktop/release/mac* 2>/dev/null | head -1 || true)
  [ -n "$APP_DIR" ] && "$APP_DIR/Agent Ops HUD.app/Contents/MacOS/Agent Ops HUD" &
  echo "✓ 已启动打包版 .app（Option+Space 隐藏/唤出 · Cmd+Q 退出）"
else
  npx electron-builder --mac dmg $EB_ARCH
  echo "✓ 完成 → release/*.dmg"
fi
