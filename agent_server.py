"""============================================================
AGENT OPS HUD — 跨平台 sidecar 后端 (macOS / Windows 双端)
------------------------------------------------------------
· 遥测采集: psutil 每秒全量推送 (CPU/内存/网络/磁盘/进程)
· 意图调度: OpenAI 兼容网关 Function Calling, 无 Key 时本地规则保底
· 原生自动化: macOS → AppleScript / Windows → pyautogui + pyperclip
· 配置热重载: 读取 ~/.agent-ops-hud.env, WS 指令即刻生效, 无需重启
· 全局 Token 代理: 8765 端口同端提供 OpenAI 兼容透明网关 (/v1/*),
  流式 SSE 逐块透传, 自动捕获上游真实 usage, 无 usage 时按字符估算,
  实时汇入 HUD 全局 Token 统计器驱动核心圆圈加速
· 打包: PyInstaller --onefile --noconsole (见 agent_server.spec)
============================================================"""
import os
import sys
import json
import time
import shutil
import asyncio
import platform
import subprocess

import aiohttp
from aiohttp import web, WSMsgType
import psutil

# openai + pydantic 导入链在打包后耗时 ~8s, 延迟到首次 LLM 调用再加载,
# 让 sidecar 冷启动秒级完成 (HUD 更快进入 LIVE 模式)。
OpenAI = None

# ==========================================
# 0. 平台判定与可覆盖端口
# ==========================================
VERSION = "4.2.1"
IS_MAC = platform.system() == "Darwin"
IS_WIN = platform.system() == "Windows"
PLATFORM_NAME = platform.system() or "Unknown"
PLATFORM_ARCH = platform.machine() or "unknown"
PORT = int(os.environ.get("AGENT_OPS_PORT", "8765"))
DISK_PATH = os.path.abspath(os.sep)  # macOS: '/' · Windows: 'C:\\'

FROZEN = bool(getattr(sys, "frozen", False))

def cprint(*args):
    """--noconsole 打包模式下 stdout 可能被置空/编码受限, 打印需容错"""
    text = " ".join(str(a) for a in args)
    try:
        print(text)
    except Exception:
        try:
            sys.stdout.write(text.encode("ascii", "replace").decode("ascii") + "\n")
        except Exception:
            pass

# ==========================================
# 1. 配置文件加载 / 热重载 (~/.agent-ops-hud.env)
# ==========================================
CONFIG_KEYS = ("OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL")
DEFAULTS = {
    "OPENAI_BASE_URL": "https://api.openai.com/v1",
    "OPENAI_API_KEY": "",
    "AGENT_MODEL": "gemini-2.5-flash",
}
ENV_FILE = os.environ.get("AGENT_OPS_ENV_FILE") or os.path.join(
    os.path.expanduser("~"), ".agent-ops-hud.env"
)

def parse_env_file(path: str) -> dict:
    out = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.replace("export ", "").strip()
                v = v.strip().strip('"').strip("'")
                if k:
                    out[k] = v
    except FileNotFoundError:
        pass
    except Exception as e:
        cprint(f"[WARN] 读取配置文件失败 {path}: {e}")
    return out

def load_config() -> dict:
    """优先级: 内置默认 < ~/.agent-ops-hud.env < 环境变量 (显式设置才覆盖)"""
    cfg = dict(DEFAULTS)
    cfg.update(parse_env_file(ENV_FILE))
    for k in CONFIG_KEYS:
        v = os.environ.get(k)
        if v:
            cfg[k] = v
    return cfg

def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 12:
        return "****"
    return f"{key[:6]}****{key[-4:]}"

CONFIG = load_config()
BASE_URL = CONFIG["OPENAI_BASE_URL"]
API_KEY = CONFIG["OPENAI_API_KEY"]
MODEL_NAME = CONFIG["AGENT_MODEL"]
CONFIG_SOURCE = "env" if any(os.environ.get(k) for k in CONFIG_KEYS) else "file"

client = None

def _ensure_client():
    """按需初始化 OpenAI 兼容客户端 (懒加载: 首次 LLM 调用时才触发 openai 导入)"""
    global client, OpenAI
    if not API_KEY:
        return None
    if client is not None:
        return client
    if OpenAI is None:
        try:
            from openai import OpenAI as _OpenAI
            OpenAI = _OpenAI
        except ImportError as e:
            cprint(f"[WARN] openai 库不可用: {e}")
            return None
    try:
        client = OpenAI(api_key=API_KEY, base_url=BASE_URL)
        return client
    except Exception as e:
        cprint(f"[WARN] OpenAI Client 初始化失败: {e}")
        return None

def reload_config() -> dict:
    """热重载配置: 重建客户端, 立即生效, 无需重启"""
    global CONFIG, BASE_URL, API_KEY, MODEL_NAME, client, CONFIG_SOURCE
    CONFIG = load_config()
    BASE_URL = CONFIG["OPENAI_BASE_URL"]
    API_KEY = CONFIG["OPENAI_API_KEY"]
    MODEL_NAME = CONFIG["AGENT_MODEL"]
    CONFIG_SOURCE = "env" if any(os.environ.get(k) for k in CONFIG_KEYS) else "file"
    client = None  # 置空 → 下次 LLM 调用时按新配置懒加载重建
    cprint(f"[CONFIG] 热重载完成 · model={MODEL_NAME} · key={'已配置' if API_KEY else '未配置'}")
    return dict(CONFIG)

def write_env_file(updates: dict) -> str:
    """合并写入 env 文件: 保留注释与无关行, 只更新指定键 (浏览器模式下由后端代写)"""
    try:
        with open(ENV_FILE, "r", encoding="utf-8") as f:
            lines = f.read().split("\n")
    except Exception:
        lines = []
    for k, v in updates.items():
        if v is None:
            continue
        newline = f"{k}={v}"
        idx = None
        for i, l in enumerate(lines):
            stripped = l.strip()
            if stripped.startswith("#") or "=" not in l:
                continue
            lk = stripped.split("=", 1)[0].strip()
            if lk.startswith("export "):
                lk = lk[len("export "):].strip()
            if lk == k:
                idx = i
                break
        if idx is None:
            lines.append(newline)
        else:
            lines[idx] = newline
    while lines and lines[-1].strip() == "":
        lines.pop()
    payload = "\n".join(lines) + "\n"
    try:
        fd = os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
    except Exception as e:
        cprint(f"[ERR] 写入配置文件失败: {e}")
    return ENV_FILE

# ==========================================
# 2. 连接的前端客户端集合与代理统计
# ==========================================
CONNECTED_CLIENTS = set()
LAST_NET_IO = psutil.net_io_counters()
LAST_TIME = time.time()
GATE_STATE = {"write": False, "cred": False, "net": False}
PROXY_STATS = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0}

# ==========================================
# 3. Token 估算 (流式响应无 usage 时的兜底, 按 CJK/拉丁混合计数)
# ==========================================
def _cjk_count(s: str) -> int:
    return sum(1 for ch in s if "\u2e80" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u30ff")

def estimate_tokens(text: str, cjk: int = None) -> int:
    """中文字符 ≈0.75 tok/字, 其他字符 ≈1 tok/3.8 字符 (现代分词器经验值)"""
    if not text:
        return 0
    if cjk is None:
        cjk = _cjk_count(text)
    other = len(text) - cjk
    return max(1, int(cjk * 0.75 + other / 3.8))

# ==========================================
# 4. 真实底层工具实现 (跨平台)
# ==========================================
def _send_wechat_macos(target: str, content: str):
    """macOS: AppleScript + 剪贴板"""
    subprocess.run(["open", "-a", "WeChat"])
    time.sleep(1.0)
    safe_target = target.replace('"', '\\"')
    safe_content = content.replace('"', '\\"')
    script = f'''
    tell application "System Events"
        tell process "WeChat"
            set frontmost to true
            delay 0.3
            -- 聚焦搜索框
            keystroke "f" using command down
            delay 0.4
            -- 输入联系人
            set the clipboard to "{safe_target}"
            keystroke "v" using command down
            delay 0.6
            key code 36 -- 回车进入对话
            delay 0.5
            -- 粘贴并发送消息正文
            set the clipboard to "{safe_content}"
            keystroke "v" using command down
            delay 0.4
            key code 36 -- 回车发送
        end tell
    end tell
    '''
    res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    if res.returncode != 0:
        return False, f"AppleScript 错误: {res.stderr.strip()}"
    return True, f"已向 [{target}] 发送消息: {content}"

def _win_activate_wechat() -> bool:
    """Windows: 把微信窗口唤醒/置顶 (pygetwindow → ctypes 兜底)"""
    try:
        import pygetwindow as gw
    except ImportError:
        return False
    try:
        wins = [w for w in gw.getAllWindows()
                if "微信" in (w.title or "") or "WeChat" in (w.title or "")]
        if not wins:
            return False
        w = wins[0]
        if w.isMinimized:
            try:
                w.restore()
            except Exception:
                pass
        try:
            w.activate()
            return True
        except Exception:
            try:
                import ctypes
                ctypes.windll.user32.SetForegroundWindow(int(w._hWnd))
                return True
            except Exception:
                return False
    except Exception:
        return False

def _send_wechat_windows(target: str, content: str):
    """Windows: pyautogui + pyperclip UI 自动化
    唤醒置顶微信 → Ctrl+F 搜索联系人 → 粘贴回车进入会话 → 粘贴正文回车发送"""
    try:
        import pyautogui
        import pyperclip
    except ImportError as e:
        return False, f"缺少 Windows 自动化依赖 ({e.name}), 请安装: pip install pyautogui pyperclip"
    try:
        pyautogui.FAILSAFE = False
    except Exception:
        pass
    if not target:
        target = "文件传输助手"
    if not _win_activate_wechat():
        # 未找到窗口则通过 URI/App Paths 唤起微信再重试置顶
        try:
            subprocess.Popen(
                ["cmd", "/c", "start", "", "WeChat:"],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            time.sleep(2.0)
            _win_activate_wechat()
        except Exception as e:
            return False, f"无法唤起微信窗口: {e}"
    time.sleep(0.8)
    try:
        pyautogui.hotkey("ctrl", "f")            # 打开搜索
        time.sleep(0.5)
        pyperclip.copy(target)
        pyautogui.hotkey("ctrl", "v")            # 粘贴联系人名
        time.sleep(0.8)
        pyautogui.press("enter")                 # 回车进入会话
        time.sleep(0.7)
        pyperclip.copy(content)
        pyautogui.hotkey("ctrl", "v")            # 粘贴消息正文
        time.sleep(0.3)
        pyautogui.press("enter")                 # 回车发送
        return True, f"已通过 Windows UI 自动化向 [{target}] 发送消息: {content}"
    except Exception as e:
        return False, f"Windows 自动化执行失败: {e}"

def native_send_wechat(target: str, content: str):
    """跨平台微信发送: 按系统自动选择 AppleScript / pyautogui 链路"""
    if not target:
        target = "文件传输助手"
    if IS_MAC:
        return _send_wechat_macos(target, content)
    if IS_WIN:
        return _send_wechat_windows(target, content)
    return False, f"当前平台 {PLATFORM_NAME} 暂不支持微信自动化"

def execute_shell(command: str):
    """执行安全的 Shell/终端命令并截取输出 (macOS=shell, Windows=cmd)"""
    try:
        res = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=10)
        output = res.stdout if res.returncode == 0 else res.stderr
        return True, output.strip()[:1000]
    except Exception as e:
        return False, f"执行异常: {str(e)}"

def open_application(app_name: str):
    """唤醒本地应用程序 (macOS=open -a, Windows=ShellExecute/start)"""
    try:
        if IS_MAC:
            subprocess.run(["open", "-a", app_name])
        elif IS_WIN:
            try:
                os.startfile(app_name)
            except OSError:
                subprocess.Popen(
                    ["cmd", "/c", "start", "", app_name],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
        else:
            subprocess.Popen([app_name])
        return True, f"已尝试唤醒应用: {app_name}"
    except Exception as e:
        return False, f"唤醒应用失败: {str(e)}"

def get_system_telemetry(metric_type: str = "all"):
    """抓取系统核心硬件指标"""
    cpu_percent = psutil.cpu_percent(interval=None)
    mem = psutil.virtual_memory()

    top_proc = []
    try:
        for p in sorted(psutil.process_iter(['name', 'cpu_percent']),
                        key=lambda x: x.info.get('cpu_percent') or 0, reverse=True)[:5]:
            top_proc.append(f"{p.info['name']}: {p.info['cpu_percent']}%")
    except Exception:
        pass

    return True, json.dumps({
        "cpu_usage": f"{cpu_percent}%",
        "memory_used": f"{mem.used // (1024*1024)}MB / {mem.total // (1024*1024)}MB ({mem.percent}%)",
        "top_processes": top_proc
    }, ensure_ascii=False)

def _real_python() -> str:
    """frozen 模式下 sys.executable 是 agent_server 自身, 需找真正的解释器拉起 playground 服务"""
    if not FROZEN:
        return sys.executable
    for cand in ("python3", "python", "py"):
        p = shutil.which(cand)
        if p:
            return p
    return ""

def build_playground(directory: str, port: int):
    """真实落地的本地 Playground: 生成 index.html / server.py / README.md 并拉起静态服务"""
    import pathlib
    try:
        d = pathlib.Path(directory).expanduser().resolve()
        d.mkdir(parents=True, exist_ok=True)

        (d / "index.html").write_text(
            "<!doctype html><html lang=\"zh-CN\"><meta charset=\"utf-8\">"
            "<title>HUD Playground</title><body style=\"background:#000;color:#fff;"
            "font-family:monospace;display:flex;align-items:center;justify-content:center;height:100vh\">"
            "<h1>AGENT OPS · PLAYGROUND ONLINE</h1></body></html>",
            encoding="utf-8",
        )
        (d / "README.md").write_text(
            "# HUD Playground\n\n本地 Playground 静态服务 · 由 Agent Ops HUD 生成\n\n"
            f"启动: `python server.py` (端口 {port})\n健康检查: `GET /api/health`\n",
            encoding="utf-8",
        )
        server_tpl = (
            "import json, time, http.server, socketserver\n"
            "PORT = __PORT__\n"
            "T0 = time.time()\n"
            "class H(http.server.SimpleHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        if self.path.startswith('/api/health'):\n"
            "            body = json.dumps({'status': 'ok', 'uptime_s': round(time.time() - T0, 1)}).encode()\n"
            "            self.send_response(200)\n"
            "            self.send_header('Content-Type', 'application/json')\n"
            "            self.send_header('Content-Length', str(len(body)))\n"
            "            self.end_headers()\n"
            "            self.wfile.write(body)\n"
            "        else:\n"
            "            super().do_GET()\n"
            "    def log_message(self, *a):\n"
            "        pass\n"
            "socketserver.TCPServer.allow_reuse_address = True\n"
            "with socketserver.TCPServer(('127.0.0.1', PORT), H) as httpd:\n"
            "    httpd.serve_forever()\n"
        )
        (d / "server.py").write_text(server_tpl.replace("__PORT__", str(port)), encoding="utf-8")

        py = _real_python()
        if py:
            subprocess.Popen([py, "server.py"], cwd=str(d))
            return True, f"Playground 已构建并拉起服务 → {d} (http://127.0.0.1:{port})"
        return True, f"Playground 已构建 → {d} · 未检测到系统 Python, 服务未自动拉起 (可手动 python server.py)"
    except Exception as e:
        return False, f"Playground 构建失败: {e}"

# ==========================================
# 5. 大模型 Function Calling (Tools) 定义
# ==========================================
TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "send_wechat",
            "description": "唤起本机微信并向指定联系人或文件传输助手发送文本消息。若用户未明确说明发给谁，target 必须填 '文件传输助手'。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "微信联系人、备注名或群名称"},
                    "content": {"type": "string", "description": "需要发送的文本正文"}
                },
                "required": ["target", "content"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "execute_shell",
            "description": "在本机终端中执行安全非交互的 Shell 命令 (macOS=shell, Windows=cmd)",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "单行终端命令"}
                },
                "required": ["command"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "open_application",
            "description": "唤起本机安装的应用程序",
            "parameters": {
                "type": "object",
                "properties": {
                    "app_name": {"type": "string", "description": "应用名，如 WeChat, Google Chrome, Music 等"}
                },
                "required": ["app_name"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_system_telemetry",
            "description": "查询本机实时硬件负载与进程排行",
            "parameters": {
                "type": "object",
                "properties": {
                    "metric_type": {"type": "string", "enum": ["all", "cpu", "memory", "top_processes"]}
                },
                "required": ["metric_type"]
            }
        }
    }
]

# ==========================================
# 6. WS 辅助: 追踪日志 / exec 进度 / hello
# ==========================================
class WsConn:
    """aiohttp WebSocketResponse 适配器: 统一 .send(json.dumps(...)) 调用形态"""
    __slots__ = ("ws",)
    def __init__(self, ws):
        self.ws = ws
    async def send(self, text: str):
        await self.ws.send_str(text)

async def log_trace(websocket, text: str):
    """向前端推送高对比度日志 (格式: LEVEL [NODE] 正文)"""
    try:
        await websocket.send(json.dumps({
            "type": "execution_trace",
            "timestamp": time.strftime("%H:%M:%S"),
            "log": text
        }))
    except Exception:
        pass

async def broadcast(payload: dict):
    dead = set()
    for ws in list(CONNECTED_CLIENTS):
        try:
            await ws.send(json.dumps(payload))
        except Exception:
            dead.add(ws)
    CONNECTED_CLIENTS.difference_update(dead)

async def send_exec(websocket, cid: str, node: str, state: str, detail: str,
                    phase: str = None, ms=None, tokens=None):
    """向前端推送命令会话进度 (驱动进度树与状态条)"""
    msg = {"type": "exec", "id": cid, "node": node, "state": state, "detail": detail}
    if phase:
        msg["phase"] = phase
    if ms is not None:
        msg["ms"] = int(ms)
    if tokens:
        msg["tokens"] = tokens
    try:
        await websocket.send(json.dumps(msg))
    except Exception:
        pass

def hello_payload() -> dict:
    return {
        "type": "hello",
        "version": VERSION,
        "platform": f"{PLATFORM_NAME} {PLATFORM_ARCH}",
        "caps": {
            "llm": bool(API_KEY),
            "telemetry": True,
            "wechat": bool(IS_MAC or IS_WIN),
            "shell": True,
            "apps": True,
            "config": True,
            "proxy": True,
        },
        "llm": bool(API_KEY),
        "llm_model": MODEL_NAME if API_KEY else "",
        "gateway": BASE_URL,
        "env_file": ENV_FILE,
        "proxy": {
            "endpoint": f"http://127.0.0.1:{PORT}/v1",
            "requests": PROXY_STATS["requests"],
            "prompt_tokens": PROXY_STATS["prompt_tokens"],
            "completion_tokens": PROXY_STATS["completion_tokens"],
        },
    }

def config_state_payload() -> dict:
    return {
        "type": "config_state",
        "configured": bool(API_KEY),
        "base_url": BASE_URL,
        "model": MODEL_NAME,
        "key_hint": mask_key(API_KEY),
        "source": CONFIG_SOURCE,
        "env_file": ENV_FILE,
        "platform": f"{PLATFORM_NAME} {PLATFORM_ARCH}",
    }

# ==========================================
# 7. 智能意图调度中枢 (Agent Dispatcher)
# ==========================================
async def handle_agent_intent(user_input: str, websocket):
    """处理用户指令并联动大模型进行调度, 返回摘要供 exec 进度使用"""
    await log_trace(websocket, f"USER_INPUT ▶ {user_input}")

    # 场景 A: 纯终端强制命令
    if user_input.startswith("shell:"):
        cmd = user_input.replace("shell:", "").strip()
        await log_trace(websocket, f"TOOL [SHELL] ▶ 执行: {cmd}")
        ok, res = execute_shell(cmd)
        await log_trace(websocket, f"{'SUCCESS' if ok else 'ERR'} [SHELL] ◀ {res}")
        return ("SHELL", res)

    # 场景 B: 接入第三方大模型进行意图理解与工具调用
    llm = _ensure_client()
    if llm:
        try:
            await log_trace(websocket, "THINK [AGENT_CORE] ▶ 请求大模型解析意图...")

            response = llm.chat.completions.create(
                model=MODEL_NAME,
                messages=[
                    {"role": "system",
                     "content": f"你是跨平台 (macOS/Windows) 桌面 HUD 伴生战术 Agent, 当前运行于 {PLATFORM_NAME}。"
                                "用户会给出自然语言口令，请按需调用工具执行。"
                                "若用户未明确说明发给谁，send_wechat 的 target 必须填 '文件传输助手'。"
                                "如果无需工具，请简要直接作答。"},
                    {"role": "user", "content": user_input}
                ],
                tools=TOOLS_SCHEMA,
                tool_choice="auto",
                timeout=60,
            )

            # 捕获 Token 驱动大屏物理反馈与流量表
            usage = response.usage
            if usage:
                token_data = {
                    "type": "token_stream",
                    "total_tokens": usage.total_tokens,
                    "prompt_tokens": usage.prompt_tokens,
                    "completion_tokens": usage.completion_tokens,
                    "delta": usage.total_tokens
                }
                await websocket.send(json.dumps(token_data))
                await log_trace(websocket, f"TOKEN [CONSUME] ⚡ +{usage.total_tokens} tok "
                                           f"(P:{usage.prompt_tokens} / C:{usage.completion_tokens})")

            choice = response.choices[0].message

            # 处理 Tool Calls
            if choice.tool_calls:
                last_detail = "工具执行完成"
                for tc in choice.tool_calls:
                    fn_name = tc.function.name
                    args = json.loads(tc.function.arguments)
                    await log_trace(websocket, f"TOOL_CALL [{fn_name}] ▶ 参数: {args}")

                    if fn_name == "send_wechat":
                        ok, msg = native_send_wechat(args.get("target"), args.get("content"))
                        last_detail = msg
                        await log_trace(websocket, f"{'SUCCESS' if ok else 'ERR'} [WECHAT] ◀ {msg}")
                    elif fn_name == "execute_shell":
                        ok, msg = execute_shell(args.get("command"))
                        last_detail = msg
                        await log_trace(websocket, f"{'SUCCESS' if ok else 'ERR'} [SHELL] ◀ {msg}")
                    elif fn_name == "open_application":
                        ok, msg = open_application(args.get("app_name"))
                        last_detail = msg
                        await log_trace(websocket, f"{'SUCCESS' if ok else 'ERR'} [APP] ◀ {msg}")
                    elif fn_name == "get_system_telemetry":
                        ok, msg = get_system_telemetry(args.get("metric_type", "all"))
                        last_detail = "硬件指标已更新"
                        await log_trace(websocket, f"SUCCESS [METRICS] ◀ {msg}")
                return ("AGENT_TOOLS", last_detail)
            else:
                answer = choice.content or ""
                await log_trace(websocket, f"AGENT ◀ {answer[:200]}")
                return ("AGENT_REPLY", answer[:120] or "已作答")

        except Exception as e:
            await log_trace(websocket, f"WARN [LLM_FAIL] 大模型调用失败: {str(e)}，降级为规则匹配")

    # 场景 C: 降级本地正则/规则匹配 (未配置 Key 或大模型报错时保底)
    if "微信" in user_input or "发信息" in user_input:
        target = "文件传输助手"
        content = user_input
        if "给" in user_input and ("发" in user_input or "说" in user_input):
            try:
                part_after_ge = user_input.split("给", 1)[1]
                for sep in ["发信息", "发送", "发", "说"]:
                    if sep in part_after_ge:
                        target = part_after_ge.split(sep, 1)[0].strip(" ：:,，")
                        content = part_after_ge.split(sep, 1)[1].strip(" ：:,，")
                        break
            except Exception:
                pass
        await log_trace(websocket, f"TOOL [LOCAL_RULE] ▶ 发送微信 -> 目标: [{target}]")
        ok, res = native_send_wechat(target, content)
        await log_trace(websocket, f"{'SUCCESS' if ok else 'ERR'} [WECHAT] ◀ {res}")
        return ("WECHAT", res)
    else:
        # 默认作为终端命令尝试
        await log_trace(websocket, f"TOOL [FALLBACK_SHELL] ▶ 执行: {user_input}")
        ok, res = execute_shell(user_input)
        await log_trace(websocket, f"{'SUCCESS' if ok else 'ERR'} [SHELL] ◀ {res}")
        return ("SHELL", res)

async def run_command(websocket, cid: str, action: str, params: dict):
    """前端 command 协议分发: agent / free / send_message / build_playground"""
    t0 = time.time()
    if action == "agent":
        await send_exec(websocket, cid, "PLANNER_LOOP", "start", "大模型解析意图中…")
        _, detail = await handle_agent_intent(str(params.get("command", "")), websocket)
        await send_exec(websocket, cid, "AGENT_CORE", "ok", detail,
                        phase="end", ms=int((time.time() - t0) * 1000), tokens=120)
    elif action == "free":
        await send_exec(websocket, cid, "PLANNER_LOOP", "start", "规则引擎解析中…")
        _, detail = await handle_agent_intent(str(params.get("text", "")), websocket)
        await send_exec(websocket, cid, "COMMAND_DISPATCHER", "ok", detail,
                        phase="end", ms=int((time.time() - t0) * 1000))
    elif action == "send_message":
        target = str(params.get("to", "") or "文件传输助手")
        content = str(params.get("content", ""))
        await send_exec(websocket, cid, "OS_DISPATCHER", "start", f"唤起微信 → {target}")
        ok, msg = native_send_wechat(target, content)
        await log_trace(websocket, f"{'SUCCESS' if ok else 'ERR'} [WECHAT] ◀ {msg}")
        await send_exec(websocket, cid, "WECHAT", "ok" if ok else "fail", msg,
                        phase="end", ms=int((time.time() - t0) * 1000))
    elif action == "build_playground":
        directory = str(params.get("dir", "./hud_playground"))
        port = int(params.get("port", 8790) or 8790)
        await send_exec(websocket, cid, "FILE_SYSTEM", "start", f"mkdir -p {directory}")
        ok, msg = build_playground(directory, port)
        await log_trace(websocket, f"{'SUCCESS' if ok else 'ERR'} [PLAYGROUND] ◀ {msg}")
        await send_exec(websocket, cid, "PLAYGROUND", "ok" if ok else "fail", msg,
                        phase="end", ms=int((time.time() - t0) * 1000))
    else:
        await log_trace(websocket, f"WARN [DISPATCHER] ▶ 未知 action: {action}")
        await send_exec(websocket, cid, "COMMAND_DISPATCHER", "fail", f"未知 action: {action}", phase="end")

# ==========================================
# 8. 高频遥测推送循环 (每秒 1 次)
# ==========================================
async def telemetry_broadcast():
    global LAST_NET_IO, LAST_TIME
    while True:
        await asyncio.sleep(1.0)
        if not CONNECTED_CLIENTS:
            continue

        now = time.time()
        dt = max(now - LAST_TIME, 0.1)
        net = psutil.net_io_counters()
        up_speed = (net.bytes_sent - LAST_NET_IO.bytes_sent) / dt / 1024
        down_speed = (net.bytes_recv - LAST_NET_IO.bytes_recv) / dt / 1024
        LAST_NET_IO, LAST_TIME = net, now

        cpu_total = psutil.cpu_percent(interval=None)
        cores = psutil.cpu_percent(percpu=True)
        mem = psutil.virtual_memory()
        try:
            disk = psutil.disk_usage(DISK_PATH)
            disk_data = {"used_percent": disk.percent, "free_gb": round(disk.free / (1024**3), 1)}
        except Exception:
            disk_data = {"used_percent": 0, "free_gb": 0}

        top_proc = []
        try:
            for p in sorted(psutil.process_iter(['pid', 'name', 'cpu_percent', 'memory_percent']),
                            key=lambda x: x.info.get('cpu_percent') or 0, reverse=True)[:8]:
                top_proc.append({
                    "pid": p.info['pid'],
                    "name": p.info['name'],
                    "cpu": round(p.info.get('cpu_percent') or 0, 1),
                    "mem": round(p.info.get('memory_percent') or 0, 1)
                })
        except Exception:
            pass

        data = {
            "type": "system_telemetry",
            "data": {
                "cpu": {"total": cpu_total, "cores": cores},
                "memory": {"percent": mem.percent,
                           "used_gb": round(mem.used / (1024**3), 1),
                           "total_gb": round(mem.total / (1024**3), 1)},
                "network": {"upload_speed_kb": round(up_speed, 1),
                            "download_speed_kb": round(down_speed, 1)},
                "disk": disk_data,
                "top_processes": top_proc
            }
        }

        dead_clients = set()
        for ws in CONNECTED_CLIENTS:
            try:
                await ws.send(json.dumps(data))
            except Exception:
                dead_clients.add(ws)
        CONNECTED_CLIENTS.difference_update(dead_clients)

# ==========================================
# 9. OpenAI 兼容透明代理网关 (/v1/*)
#    外部工具 (ZCode / OpenCode / 任意 SDK) 把 base_url 指到
#    http://127.0.0.1:8765/v1 即可; usage 自动汇入 HUD 全局统计。
# ==========================================
def _cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = (
        "Authorization, Content-Type, Accept, X-Api-Key, X-Request-Id, "
        "OpenAI-Organization, OpenAI-Project, OpenAI-Beta, Anthropic-Version"
    )
    return resp

async def _push_proxy_tokens(prompt_t: int, completion_t: int, captured: bool, note: str):
    """代理真实/估算 usage → HUD 全局 Token 统计器 (驱动圆圈与流量表)"""
    if prompt_t <= 0 and completion_t <= 0:
        return
    PROXY_STATS["requests"] += 1
    PROXY_STATS["prompt_tokens"] += prompt_t
    PROXY_STATS["completion_tokens"] += completion_t
    total = prompt_t + completion_t
    await broadcast({
        "type": "token_stream",
        "total_tokens": total,
        "prompt_tokens": prompt_t,
        "completion_tokens": completion_t,
        "delta": total,
        "source": "proxy",
    })
    tag = "captured" if captured else "est"
    await broadcast({
        "type": "log", "level": "SYS", "node": "PROXY",
        "text": f"{note} ⚡ +{total:,} tok (P:{prompt_t:,} / C:{completion_t:,} · {tag})",
    })

def _sse_line_stats(line: bytes, usage_box: list, acc: list):
    """增量解析一条 SSE 行: 捕获 usage / 累计 delta 文本字符 (usage_box=[usage], acc=[chars, cjk])"""
    if not line.startswith(b"data:"):
        return
    payload = line[5:].strip()
    if not payload or payload == b"[DONE]":
        return
    try:
        obj = json.loads(payload)
    except Exception:
        return
    u = obj.get("usage")
    if isinstance(u, dict) and (u.get("prompt_tokens") or u.get("completion_tokens")):
        usage_box[0] = u
    for ch in obj.get("choices") or []:
        d = ch.get("delta") or {}
        for piece in (d.get("content"), d.get("reasoning_content"), d.get("reasoning")):
            if isinstance(piece, str) and piece:
                acc[0] += len(piece)
                acc[1] += _cjk_count(piece)
        for tc in d.get("tool_calls") or []:
            arg = (tc.get("function") or {}).get("arguments")
            if isinstance(arg, str) and arg:
                acc[0] += len(arg)
                acc[1] += _cjk_count(arg)

def _extract_response_text(obj: dict) -> str:
    parts = []
    for ch in obj.get("choices") or []:
        m = ch.get("message") or {}
        c0 = m.get("content")
        if isinstance(c0, str):
            parts.append(c0)
        elif isinstance(c0, list):
            parts += [b.get("text", "") for b in c0 if isinstance(b, dict)]
        r = m.get("reasoning_content") or m.get("reasoning")
        if isinstance(r, str):
            parts.append(r)
        for tc in m.get("tool_calls") or []:
            f = tc.get("function") or {}
            if f.get("arguments"):
                parts.append(f["arguments"])
        if ch.get("text"):
            parts.append(ch["text"])
    return "".join(parts)

async def proxy_pass(request):
    """透明转发 /v1/* 到当前配置的上游网关, 捕获真实 usage, 流式逐块透传零延迟"""
    tail = request.match_info.get("tail", "")
    if tail == "v1":
        tail = ""
    elif tail.startswith("v1/"):
        tail = tail[3:]  # BASE_URL 约定已含 /v1 前缀: /v1/models → 上游 {BASE_URL}/models
    upstream = BASE_URL.rstrip("/")
    url = f"{upstream}/{tail}" if tail else upstream
    if request.query_string:
        url += "?" + request.query_string

    # 鉴权: 外部工具自带 Authorization 优先, 否则自动使用本机配置的上游 Key
    auth = request.headers.get("Authorization") or request.headers.get("X-Api-Key")
    if not auth:
        if not API_KEY:
            return _cors(web.json_response(
                {"error": {"message": "未配置上游 API Key (~/.agent-ops-hud.env), 且请求未携带 Authorization",
                           "type": "hud_gateway_auth"}}, status=401))
        auth = f"Bearer {API_KEY}"

    fwd = {"Authorization": auth}
    for h in ("Content-Type", "Accept", "User-Agent", "OpenAI-Organization",
              "OpenAI-Project", "OpenAI-Beta", "X-Request-Id", "Anthropic-Version"):
        v = request.headers.get(h)
        if v:
            fwd[h] = v

    body = await request.read()
    try:
        req_json = json.loads(body) if body else {}
    except Exception:
        req_json = {}
    prompt_est = estimate_tokens(
        json.dumps(req_json.get("messages", []), ensure_ascii=False) +
        json.dumps(req_json.get("tools", []), ensure_ascii=False)
    ) if req_json else 0

    timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_read=900)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as sess:
            async with sess.request(request.method, url, data=body, headers=fwd) as up:
                ctype = up.headers.get("Content-Type", "")

                if "text/event-stream" in ctype:
                    # ---- 流式 SSE 逐块透传 (打字机零延迟) + 增量解析 usage/文本 ----
                    resp = web.StreamResponse(status=up.status)
                    resp.content_type = ctype.split(";")[0].strip() or "text/event-stream"
                    _cors(resp)
                    await resp.prepare(request)
                    usage_box = [None]
                    acc = [0, 0]  # [chars, cjk]
                    linebuf = b""
                    async for chunk in up.content.iter_any():
                        await resp.write(chunk)
                        linebuf += chunk
                        if len(linebuf) > 1024 * 1024:
                            linebuf = linebuf[-256 * 1024:]
                        while b"\n" in linebuf:
                            line, linebuf = linebuf.split(b"\n", 1)
                            _sse_line_stats(line.rstrip(b"\r"), usage_box, acc)
                    await resp.write_eof()
                    usage = usage_box[0]
                    if usage and usage.get("prompt_tokens"):
                        p_t = int(usage.get("prompt_tokens") or 0)
                        c_t = int(usage.get("completion_tokens") or 0)
                    else:
                        p_t = prompt_est
                        c_t = estimate_tokens("x" * acc[0], acc[1])
                    await _push_proxy_tokens(p_t, c_t, bool(usage), f"POST /v1/{tail} · stream")
                    return resp

                # ---- 非流式: 整体读取, 捕获 usage 或估算 ----
                data = await up.read()
                p_t = c_t = 0
                captured = False
                if up.status < 400:
                    try:
                        obj = json.loads(data)
                    except Exception:
                        obj = {}
                    u = obj.get("usage")
                    if isinstance(u, dict) and (u.get("prompt_tokens") or u.get("completion_tokens")):
                        captured = True
                        p_t = int(u.get("prompt_tokens") or 0)
                        c_t = int(u.get("completion_tokens") or 0)
                    else:
                        txt = _extract_response_text(obj)
                        p_t = prompt_est
                        c_t = estimate_tokens(txt) if txt else 0
                await _push_proxy_tokens(p_t, c_t, captured, f"{request.method} /v1/{tail}")
                return _cors(web.Response(
                    status=up.status, body=data,
                    content_type=(ctype.split(";")[0].strip() or "application/json"),
                ))
    except asyncio.CancelledError:
        raise
    except Exception as e:
        try:
            await broadcast({"type": "log", "level": "WARN", "node": "PROXY",
                             "text": f"上游转发失败 /v1/{tail}: {e}"})
        except Exception:
            pass
        return _cors(web.json_response(
            {"error": {"message": f"upstream unreachable: {e}", "type": "hud_gateway_upstream"}},
            status=502))

async def ws_handler(request):
    """HUD 前端 WebSocket 上行 (原协议全量保留)"""
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    conn = WsConn(ws)
    CONNECTED_CLIENTS.add(conn)
    try:
        await conn.send(json.dumps(hello_payload()))
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.ERROR):
                    break
                continue
            try:
                data = json.loads(msg.data)
            except Exception:
                continue
            msg_type = data.get("type")

            if msg_type == "ping":
                await conn.send(json.dumps({"type": "pong", "t": data.get("t")}))
            elif msg_type == "gate":
                key = data.get("key")
                if key in GATE_STATE:
                    GATE_STATE[key] = bool(data.get("value"))
            elif msg_type == "command":
                cid = str(data.get("id") or f"CMD-{int(time.time())}")
                try:
                    await run_command(conn, cid, data.get("action", ""), data.get("params") or {})
                except Exception as e:
                    await send_exec(conn, cid, "COMMAND_DISPATCHER", "fail", f"执行异常: {e}", phase="end")
            elif msg_type == "dispatch_command":
                cmd = data.get("command", "").strip()
                if cmd:
                    await handle_agent_intent(conn, cmd)
            elif msg_type == "wechat_quick":
                target = data.get("target", "文件传输助手")
                content = data.get("content", "HUD 跨平台自动化链路测试")
                await log_trace(conn, f"TOOL [QUICK_WECHAT] ▶ {target} : {content}")
                ok, res = native_send_wechat(target, content)
                await log_trace(conn, f"{'SUCCESS' if ok else 'ERR'} [WECHAT] ◀ {res}")
            elif msg_type == "get_config":
                await conn.send(json.dumps(config_state_payload()))
            elif msg_type == "save_config":
                cfg = data.get("config") or {}
                updates = {k: str(v) for k, v in cfg.items()
                           if k in CONFIG_KEYS and v is not None and str(v) != ""}
                if updates:
                    write_env_file(updates)
                    await log_trace(conn, f"SYS [CONFIG] ◀ 已写入 {ENV_FILE} ({len(updates)} 项)")
                reload_config()
                await broadcast(config_state_payload())
                await broadcast(hello_payload())
            elif msg_type == "reload_config":
                reload_config()
                await log_trace(conn, f"SYS [CONFIG] ◀ 热重载完成 · model={MODEL_NAME} "
                                      f"· key={'已配置 ' + mask_key(API_KEY) if API_KEY else '未配置'}")
                await broadcast(config_state_payload())
                await broadcast(hello_payload())
    finally:
        CONNECTED_CLIENTS.discard(conn)
    return ws

async def gateway_entry(request):
    """同端口双协议入口: WebSocket 上行 / OpenAI 兼容代理 / 健康检查"""
    if request.method == "OPTIONS":
        return _cors(web.Response(status=204))
    if (request.headers.get("Upgrade") or "").lower() == "websocket":
        return await ws_handler(request)
    path = request.path
    if path == "/v1" or path.startswith("/v1/"):
        return await proxy_pass(request)
    if path in ("/", "/health"):
        return _cors(web.json_response({
            "service": "agent-ops-hud", "status": "ok", "version": VERSION,
            "proxy": True, "endpoint": f"http://127.0.0.1:{PORT}/v1",
        }))
    return _cors(web.json_response(
        {"error": {"message": f"no route: {path}", "type": "hud_gateway"}}, status=404))

# ==========================================
# 10. 服务入口
# ==========================================
async def main():
    cprint("==================================================")
    cprint(f"🚀 AGENT OPS BACKEND 服务已就绪 (端口: {PORT} · {PLATFORM_NAME} {PLATFORM_ARCH})")
    cprint(f"🤖 接入模型: {MODEL_NAME}")
    cprint(f"🌐 接口网关: {BASE_URL}")
    cprint(f"🔑 API Key: {'已配置 [√]' if API_KEY else '未配置 [降级规则模式]'}")
    cprint(f"📁 配置文件: {ENV_FILE}")
    cprint(f"🔀 OpenAI 兼容透明代理: http://127.0.0.1:{PORT}/v1/* "
           f"(外部工具免带 Key 时自动使用本机配置; usage 实时汇入 HUD)")
    cprint("==================================================")

    asyncio.create_task(telemetry_broadcast())
    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.router.add_route("*", "/{tail:.*}", gateway_entry)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", PORT)
    await site.start()
    await asyncio.Future()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        cprint("\n[INFO] 服务已平滑停止。")
