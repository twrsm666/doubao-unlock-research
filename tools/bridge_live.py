"""MM-Bridge Live 常驻服务：主会话原图直通桥。

功能：
1. 在客户端聊天页注入「原图直通」悬浮按钮：用户点击选图后，直接把原图送入当前 MOA 会话
   （若当前是普通会话或新会话，自动新建纯 MOA 直通会话并切换到它，避免 agent_mode 混用污染上下文），
   用户在界面里实时看到图片与主模型的原图回复。
2. 提供本地 HTTP API（仅监听 127.0.0.1）供命令行与脚本调用：
   - GET  /status
   - POST /send          { images: [...], prompt: str, model: "auto"|key, mode: "auto"|"current"|"new" }
   - POST /pick-and-send { prompt: str, model: "auto"|key }  （供页面按钮调用，弹原生文件选择框）
   - POST /delete        { conv_ids: [...] }                 （批量清理指定会话）
   - POST /inject-ui     立即在客户端页面注入/刷新按钮

安全与稳定性：
- 不使用持久 Fetch.enable 网络拦截，不修改客户端任何磁盘文件；守护进程退出或被杀，客户端零影响。
- 每次请求独立建立短 CDP WebSocket 连接，避免跨线程共享 socket 导致帧错乱。
- 所有云端调用均经过 bridge_core.throttle 全局间隔限速。
"""
from __future__ import annotations

import json
import logging
import os
import pathlib
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from paths import CFG
import bridge_core as bc

ROOT = pathlib.Path(bc.ROOT)
LOG_DIR = ROOT / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
STATE_DIR = bc.STATE_DIR
PID_FILE = STATE_DIR / "bridge_daemon.pid"
PORT = int(CFG.get("bridge_api_port", 50188))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOG_DIR / "bridge_live.log", encoding="utf-8")],
)
log = logging.getLogger("bridge_live")

SEND_LOCK = threading.Lock()

# ---------------------------------------------------------------------------
# 页面内嵌按钮注入脚本（纯 DOM 元素，不修改客户端 JS 文件，刷新后由守护进程自动补回）
# ---------------------------------------------------------------------------
BUTTON_JS = r"""
(() => {
    if (window.__mmBridgeButtonInstalled) return { ok: true, already: true };
    window.__mmBridgeButtonInstalled = true;
    const PORT = __PORT__;

    function toast(msg, color) {
        let el = document.getElementById("mm-bridge-toast");
        if (!el) {
            el = document.createElement("div");
            el.id = "mm-bridge-toast";
            el.style.cssText = "position:fixed;right:24px;bottom:118px;z-index:999999;padding:10px 14px;border-radius:8px;color:#fff;font-size:13px;max-width:420px;line-height:1.5;box-shadow:0 4px 16px rgba(0,0,0,.18);font-family:sans-serif;transition:opacity .3s;";
            document.body.appendChild(el);
        }
        el.style.background = color || "#2563eb";
        el.style.opacity = "1";
        el.innerText = msg;
        clearTimeout(window.__mmBridgeToastTimer);
        window.__mmBridgeToastTimer = setTimeout(() => { el.style.opacity = "0"; }, 6500);
    }

    const btn = document.createElement("button");
    btn.id = "mm-bridge-btn";
    btn.innerText = "🌉 原图直通";
    btn.title = "选择本地图片原图直发当前 MOA 会话（自动跳过网关剥图，不经后台小模型转述）\n输入框里的文字会作为提问一起发送";
    btn.style.cssText = "position:fixed;right:22px;bottom:70px;z-index:999998;padding:7px 13px;border-radius:18px;border:1px solid rgba(37,99,235,.4);background:#2563eb;color:#fff;font-size:12px;font-weight:600;cursor:pointer;box-shadow:0 2px 10px rgba(37,99,235,.28);font-family:sans-serif;";
    btn.onmouseenter = () => { btn.style.background = "#1d4ed8"; };
    btn.onmouseleave = () => { btn.style.background = "#2563eb"; };

    btn.onclick = async () => {
        if (btn.disabled) return;
        btn.disabled = true;
        btn.style.opacity = "0.65";
        const oldText = btn.innerText;
        btn.innerText = "选图中…";
        try {
            const ed = document.querySelector(".ProseMirror");
            const promptText = ed ? (ed.innerText || "").trim() : "";
            btn.innerText = "直通发送中…";
            toast("🌉 正在上传原图并直发主会话…", "#2563eb");
            const resp = await fetch("http://127.0.0.1:" + PORT + "/pick-and-send", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ prompt: promptText, model: "auto" }),
            });
            const data = await resp.json();
            if (data.cancelled) {
                toast("已取消选图", "#6b7280");
            } else if (data.ok) {
                const modeTxt = data.is_new_conversation ? "已新建原图直通会话并为你打开" : "已直发到当前会话";
                toast("✅ " + modeTxt + "（模型 " + data.model + "，耗时 " + data.elapsed_s + "s）\n回复已实时出现在聊天窗口中。", "#16a34a");
                // 若用户输入框里有文字且已作为 prompt 发出，则清空输入框，避免用户误以为没发出而重发
                if (promptText && ed) {
                    try { ed.focus(); document.execCommand("selectAll", false); document.execCommand("delete", false); } catch (e) {}
                }
            } else {
                const errMsg = (data.stream_error && data.stream_error.error_code) ? ("错误码 " + data.stream_error.error_code) : (data.error || "未完成");
                toast("⚠️ 直通未完成：" + errMsg + "（若弹滑块请先完成滑块）", "#dc2626");
            }
        } catch (e) {
            toast("⚠️ 桥接服务连接异常：" + String(e), "#dc2626");
        } finally {
            btn.disabled = false;
            btn.style.opacity = "1";
            btn.innerText = oldText;
        }
    };

    function mount() {
        if (!document.getElementById("mm-bridge-btn")) document.body.appendChild(btn);
    }
    mount();
    window.__mmBridgeMountTimer = setInterval(mount, 3000);
    return { ok: true, mounted: !!document.getElementById("mm-bridge-btn") };
})()
"""


def inject_button() -> dict:
    c = bc.connect_chat_cdp(auto_start=False, timeout_s=20)
    try:
        js = BUTTON_JS.replace("__PORT__", str(PORT))
        return c.eval_js(js)
    finally:
        c.close()


def background_ui_keeper():
    """后台循环：客户端 CDP 在线时确保按钮常驻。"""
    while True:
        try:
            if bc.cdp_ready():
                chat = next((t for t in bc.list_targets(bc.CDP_PORT) if bc.CHAT_TARGET_KEY in (t.get("url") or "")), None)
                if chat:
                    inject_button()
        except Exception:
            pass
        time.sleep(8.0)


def pick_images_dialog() -> list[str]:
    """弹出 Windows 原生多选文件对话框（STA PowerShell WinForms），返回选中文件路径列表。"""
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$d = New-Object System.Windows.Forms.OpenFileDialog; "
        "$d.Title = '选择要原图直通的图片（可多选）'; "
        "$d.Filter = '图片文件 (*.png;*.jpg;*.jpeg;*.webp;*.gif;*.bmp)|*.png;*.jpg;*.jpeg;*.webp;*.gif;*.bmp|所有文件 (*.*)|*.*'; "
        "$d.Multiselect = $true; "
        "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { $d.FileNames -join \"`n\" }"
    )
    r = subprocess.run(
        ["powershell.exe", "-NoProfile", "-STA", "-NonInteractive", "-Command", ps],
        capture_output=True, text=True, timeout=180,
    )
    out = (r.stdout or "").strip()
    if not out:
        return []
    return [line.strip() for line in out.splitlines() if line.strip() and os.path.isfile(line.strip())]


def max_store_index(c, cid: str, fallback: int) -> int:
    """从当前页面消息 Store 读取最新 index_in_conv，避免用户在 UI 手动发过消息后索引过期。"""
    if not cid or not cid.isdigit():
        return fallback
    try:
        v = c.eval_js(f"""(() => {{
            const cid = {json.dumps(cid)};
            let mx = {int(fallback)};
            try {{
                for (const id of Object.keys(window.__probeReq.c || {{}})) {{
                    try {{
                        const ex = window.__probeReq(id)?.exports;
                        if (ex?.useMessageStore?.getState) {{
                            const mm = ex.useMessageStore.getState().messageMap?.[cid] || {{}};
                            for (const m of Object.values(mm)) {{
                                const ix = Number(m?.index_in_conv || 0);
                                if (ix > mx) mx = ix;
                            }}
                            break;
                        }}
                    }} catch (e) {{}}
                }}
            }} catch (e) {{}}
            return mx;
        }})()""")
        return max(int(fallback), int(v or 0))
    except Exception:
        return fallback


def handle_send(body: dict) -> dict:
    images = body.get("images") or []
    if not images or not isinstance(images, list):
        return {"ok": False, "error": "images 不能为空（本地图片绝对路径数组）"}
    prompt = (body.get("prompt") or "").strip() or bc.DEFAULT_VISION_PROMPT
    req_model = body.get("model") or "auto"
    mode = body.get("mode") or "auto"
    allow_expensive = bool(body.get("allow_expensive"))

    with SEND_LOCK:
        c = bc.connect_chat_cdp(auto_start=True, timeout_s=90)
        try:
            ui = bc.ui_state(c)
            reg = bc.load_chat_registry()
            cur_cid = ui.get("chatId") or ""
            # 当前打开的会话是否属于已验证的纯 MOA 直通会话
            is_known_moa = bool(cur_cid and cur_cid in reg)

            use_mode = mode
            if mode == "auto":
                use_mode = "current" if is_known_moa else "new"

            ui_model = ui.get("model") or ""
            model_key = bc.resolve_model(req_model, ui_model)

            conv_ctx = None
            if use_mode == "current":
                if not is_known_moa:
                    # 调用方明确要求 current 但当前是普通会话：返回明确提示而不是污染该会话
                    if mode == "current" and body.get("strict_current"):
                        return {
                            "ok": False,
                            "error": "当前打开的会话是普通模式（agent_mode:0）会话。为避免上下文污染，请改用 mode=new/auto 新建直通会话，或手动切换到工作任务(MOA)会话。",
                            "current_chat_id": cur_cid,
                        }
                    # 非严格 current（比如自动/半自动场景）：降级为新建并打开
                    use_mode = "new"
                else:
                    conv_ctx = dict(reg[cur_cid])
                    conv_ctx["last_message_index"] = max_store_index(c, cur_cid, int(conv_ctx.get("last_message_index") or 2))

            res = bc.send_turn(
                c,
                images,
                prompt=prompt,
                model_key=model_key,
                effort=3,
                conv_ctx=conv_ctx,
                allow_expensive=allow_expensive,
                timeout_s=int(body.get("timeout") or 75),
                auto_verify=True,
            )

            opened_in_ui = False
            if use_mode == "new" and res.get("conv_id") and body.get("open_in_ui", True):
                opened_in_ui = bc.open_chat_in_ui(c, res["conv_id"])
            elif use_mode == "current" and res.get("conv_id") and cur_cid != res["conv_id"]:
                opened_in_ui = bc.open_chat_in_ui(c, res["conv_id"])

            res["mode_used"] = use_mode
            res["opened_in_ui"] = opened_in_ui
            res["current_ui_model"] = ui_model
            return res
        finally:
            c.close()


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, data: dict):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass  # 静音默认 stderr 访问日志

    def do_OPTIONS(self):
        self._send_json(200, {"ok": True})

    def do_GET(self):
        if self.path.startswith("/status"):
            c_ok = bc.cdp_ready()
            st = {"daemon_ok": True, "port": PORT, "cdp_online": c_ok, "ts": time.time()}
            if c_ok:
                try:
                    c = bc.connect_chat_cdp(auto_start=False, timeout_s=15)
                    try:
                        st["ui"] = bc.ui_state(c)
                    finally:
                        c.close()
                except Exception as e:
                    st["ui_error"] = str(e)
            self._send_json(200, st)
        else:
            self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            self._send_json(400, {"ok": False, "error": "invalid JSON body"})
            return

        try:
            if self.path.startswith("/send"):
                self._send_json(200, handle_send(body))
            elif self.path.startswith("/pick-and-send"):
                picked = pick_images_dialog()
                if not picked:
                    self._send_json(200, {"ok": False, "cancelled": True})
                    return
                merged = dict(body)
                merged["images"] = picked
                self._send_json(200, handle_send(merged))
            elif self.path.startswith("/delete"):
                cids = body.get("conv_ids") or []
                c = bc.connect_chat_cdp(auto_start=False, timeout_s=30)
                try:
                    res = bc.batch_delete_conversations(c, cids)
                    reg = bc.load_chat_registry()
                    for cid in cids:
                        reg.pop(str(cid), None)
                    bc.save_chat_registry(reg)
                    self._send_json(200, {"ok": True, "result": res, "count": len(cids)})
                finally:
                    c.close()
            elif self.path.startswith("/inject-ui"):
                self._send_json(200, inject_button())
            else:
                self._send_json(404, {"ok": False, "error": "unknown endpoint"})
        except Exception as e:
            log.exception("request failed %s", self.path)
            self._send_json(500, {"ok": False, "error": str(e)[:500]})


def main() -> int:
    PID_FILE.write_text(json.dumps({"pid": os.getpid(), "port": PORT, "at": time.time()}), encoding="utf-8")
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    t = threading.Thread(target=background_ui_keeper, daemon=True)
    t.start()
    log.info("bridge_live listening on 127.0.0.1:%d pid=%d", PORT, os.getpid())
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        PID_FILE.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
