# AGENT OPS HUD · macOS / Windows 双端桌面挂件

无边框、透明、置顶常驻的战术指挥挂件。sidecar 后端以 **PyInstaller --onefile --noconsole**
编译为独立二进制（macOS: `agent_server` / Windows: `agent_server.exe`），
打包版**免安装 Python 环境**，彻底脱离系统全局 `python3`。

## 快速运行（开发模式）

```bash
cd desktop
npm start          # 一键启动：自动拉起 sidecar → HUD 以 LIVE 模式点亮
```

> 前置：项目根目录 `.venv`（含 websockets/psutil/openai）。若 sidecar 拉起失败，
> HUD 自动降级 MOCK 模式，功能与动效完整。

## 编译打包

```bash
# macOS (Apple Silicon)
./build.sh              # PyInstaller 编译 sidecar → release/Agent Ops HUD-4.0.0-arm64.dmg
./build.sh --dir        # 只导出未打包 .app
./build.sh --run        # 构建后直接启动打包版验证
PY=python3.12 ./build.sh --x64   # Intel 版（需在 Intel Mac 上构建 sidecar）

# Windows (在 desktop 目录)
build.cmd               # PyInstaller 编译 sidecar → release/Agent Ops HUD-4.0.0-x64-setup.exe
```

打包流水线：`requirements.txt` → PyInstaller（`agent_server.spec`，onefile/noconsole）→
二进制拷入 `desktop/bin/` → `electron-builder` 经 `extraResources` 打入
`Contents/Resources/bin/`（macOS）或 `resources/bin/`（Windows）。
生产模式 `main.js` 按 `process.platform` 自动定位运行该二进制。

## 微信自动化（跨平台）

- **macOS**：AppleScript（osascript）+ 剪贴板注入。需要辅助功能授权：
  系统设置 → 隐私与安全性 → 辅助功能 → 添加 Agent Ops HUD。
- **Windows**：`pyautogui` + `pyperclip` UI 自动化：唤醒置顶微信 → `Ctrl+F` 搜索
  联系人 → 粘贴回车进入会话 → 粘贴正文回车发送。

## 挂件交互

| 操作 | 行为 |
|---|---|
| `Option + Space`（macOS）/ `Alt + Space`（Windows） | 全局快捷键：隐藏 / 唤出挂件 |
| `⚙ API 配置` 按钮（状态栏） | 配置接口地址 / 密钥 / 模型，保存即热重载 |
| `PIN ▸ 置顶` 按钮（状态栏） | 桌面级常驻置顶 ⇄ 普通窗口层级 |
| 拖拽状态栏 / 面板标题栏 / 左上标题 | 移动窗口（`-webkit-app-region: drag`） |
| 右侧边缘 | 拖拽调节右 Dock 宽度 |

## API 配置与隐私隔离

- 打包产物**不携带**任何密钥；配置写入用户目录 `~/.agent-ops-hud.env`（权限 0600）。
- 界面「⚙ API 配置」：Electron 模式经 IPC 由主进程写文件，随后 WS 通知后端
  `reload_config` 热重载；浏览器直开模式由后端代写。
- 模板见项目根目录 `.env.example`。

## 云端双平台自动打包

推送 / 打 Tag 到 GitHub 即自动构建三端安装包（见 `.github/workflows/release.yml`）：

```bash
git init && git add . && git commit -m "release: dual-platform packaging"
git remote add origin git@github.com:<you>/<repo>.git
git push -u origin main          # → Actions Artifacts（.dmg ×2 + .exe）
git tag v4.0.0 && git push --tags  # → 自动发布 GitHub Releases
```

- `macos-latest`（Apple Silicon）→ `-arm64.dmg`
- `macos-13`（Intel）→ `-x64.dmg`
- `windows-latest` → `-x64-setup.exe`
