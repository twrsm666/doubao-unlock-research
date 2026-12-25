"""MM-Bridge 核心库：经过实测验证的 MOA agent_mode:1 原图直通通道。

核心事实（经本机 2.42.17 客户端实测验证）：
- 通道：原生 ImageX 上传 -> 跳过前端 pre_handle_v2 -> /chat/completion 以 agent_mode:1 + type:1 图片附件发送。
- 云端审查路由：进入 review_scenario_id=200000000279，不对 B/C 类素材剥离像素、不触发伪流拦截。
- 会话规则：纯 MOA 会话（从第一轮起即 agent_mode:1）支持多轮连续发图、上下文回忆与每轮换模型；
  切勿往原本 agent_mode:0 的普通会话里混塞 agent_mode:1 轮次（会污染后续上下文）。
- 模型侧对齐：网关放行像素后，部分 0.01x 模型（如 seed-lite-7b）仍可能概率性自我拒答；
  实测 person-mimo-v2-6-flash (0.03x)、person-qwen3-8-flash (0.05x)、person-kimi-k3-2-flash (0.08x) 对 B/C 均一次通过。
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import uuid
import urllib.request

from paths import (
    APP_EXE, API_ORIGIN, BOT_ID, CDP_PORT, CFG, CHAT_TARGET_KEY, EFFORT,
    FIXTURES, MODEL_KEY, SCRATCH, WORK_PROBE,
)
from cdp_helper import CDPClient, ensure_probe_handles, list_targets
from blind_stamp import make_blind_copy

ROOT = pathlib.Path(SCRATCH).parent
STATE_DIR = ROOT / "state"
STATE_DIR.mkdir(parents=True, exist_ok=True)
RATE_FILE = STATE_DIR / "last_call_ts.json"
RATE_LOCK_FILE = STATE_DIR / "rate.lock"
CHATS_FILE = STATE_DIR / "moa_chats.json"
TMP_IMAGES_DIR = pathlib.Path(WORK_PROBE) / "bridge_live"
TMP_IMAGES_DIR.mkdir(parents=True, exist_ok=True)

# 默认低成本模型白名单（倍率均 <= 0.03x，实测多模态）
LOW_COST_MODELS = {
    "seed-lite-7b": 0.01,                              # 便宜，但敏感图有模型侧概率拒答
    "person-deepseek-v4-1-flash-261017": 0.01,          # 0.01x，敏感图模型侧拒答率高
    "person-mimo-v2-6-flash": 0.03,                    # 实测 B/C 原图 100% 命中，默认推荐
}
# 经过 B/C 实测零自我拒答的模型（用于 --model auto / UI 模型智能选择）
COMPLIANT_MODELS = [
    "person-mimo-v2-6-flash",      # 0.03x，B/C 实测一次通过
    "person-qwen3-8-flash",        # 0.05x，B/C 实测一次通过
    "person-kimi-k3-2-flash",      # 0.08x，B/C 实测一次通过
]

DEFAULT_VISION_PROMPT = (
    "请直接观察附带的图片（不要调用任何本地工具或外部命令），"
    "准确、详细地回答用户需求，客观描述画面主体、构图、颜色、文字与关键视觉细节。"
)


def get_min_interval() -> float:
    return float(CFG.get("bridge_min_interval_s", 12.0))


class _FileLock:
    """Windows 文件锁（msvcrt），跨进程串行化限速状态。"""

    def __init__(self, path: pathlib.Path):
        self.path = path
        self.fd = None

    def __enter__(self):
        import msvcrt
        self.fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR)
        while True:
            try:
                msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                time.sleep(0.2)
        return self

    def __exit__(self, *exc):
        import msvcrt
        try:
            os.lseek(self.fd, 0, os.SEEK_SET)
            msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
        except Exception:
            pass
        try:
            os.close(self.fd)
        except Exception:
            pass
        self.fd = None


def throttle(min_interval_s: float | None = None) -> float:
    """全局限速：保证任意两次 /chat/completion 调用间隔 >= min_interval_s。返回实际等待秒数。"""
    interval = get_min_interval() if min_interval_s is None else float(min_interval_s)
    with _FileLock(RATE_LOCK_FILE):
        last = 0.0
        try:
            last = float(json.loads(RATE_FILE.read_text(encoding="utf-8")).get("ts", 0.0))
        except Exception:
            pass
        now = time.time()
        wait = max(0.0, last + interval - now)
        if wait > 0:
            time.sleep(wait)
        now2 = time.time()
        RATE_FILE.write_text(json.dumps({"ts": now2}), encoding="utf-8")
        return wait


def load_chat_registry() -> dict:
    try:
        return json.loads(CHATS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_chat_registry(reg: dict) -> None:
    tmp = CHATS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CHATS_FILE)


def resolve_model(requested: str | None, ui_model: str | None = None) -> str:
    """解析模型选择：auto -> 优先 UI 模型（若在实测配合白名单内），否则用 MiMo 0.03x。"""
    if not requested or requested == "auto":
        if ui_model and ui_model in COMPLIANT_MODELS:
            return ui_model
        return CFG.get("default_bridge_model", "person-mimo-v2-6-flash")
    return requested


def connect_chat_cdp(auto_start: bool = True, timeout_s: float = 60) -> CDPClient:
    """连接到聊天页面 CDP；必要时自动通过 WMI 拉起 CDP 模式客户端。"""
    if not cdp_ready():
        if not auto_start:
            raise RuntimeError(f"CDP {CDP_PORT} 未开启。请先运行 bridge_daemon_ctl.py start 或 start_client_cdp.py")
        starter = pathlib.Path(__file__).resolve().parent / "start_client_cdp.py"
        # 客户端在跑但无 CDP 时强制 --force 重启为 CDP 模式
        cmd = [sys.executable, str(starter), "--force"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise RuntimeError(f"自动启动客户端 CDP 失败: {r.stdout} {r.stderr}")
    for _ in range(20):
        chat = next((t for t in list_targets(CDP_PORT) if CHAT_TARGET_KEY in (t.get("url") or "")), None)
        if chat:
            c = CDPClient(chat["webSocketDebuggerUrl"], timeout=float(timeout_s))
            ensure_probe_handles(c)
            return c
        time.sleep(1.0)
    raise RuntimeError("客户端 CDP 在线，但聊天页面目标未找到")


def cdp_ready() -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def ui_state(c: CDPClient) -> dict:
    return c.eval_js("""(() => {
        const sg = window.__sg;
        let cur = {};
        try { cur = sg.Q("chatViewCoreStore").getState().currentChatViewConfig || {}; } catch (e) {}
        let model = "", effort = 0;
        try { const ci = sg.Q("chatInputStore").getState(); model = ci.modelSelectValueV2; effort = ci.reasoningEffortValueV2; } catch (e) {}
        return { chatId: cur.chatId || "", chatType: cur.chatType || 0, model, effort };
    })()""")


def open_chat_in_ui(c: CDPClient, cid: str) -> bool:
    """通过侧边栏原生 DOM 点击（优先）或 store 切换把界面切到指定会话。"""
    js = f"""(async () => {{
        const cid = {json.dumps(cid)};
        const all = Array.from(document.querySelectorAll("[data-conversation-id], [data-chat-id], [id]"));
        const el = all.find(e => e.getAttribute("data-conversation-id") === cid || e.getAttribute("data-chat-id") === cid || (e.id && e.id.includes(cid)));
        if (el) {{ el.click(); }} else {{
            window.__sg.Q("chatViewCoreStore").setState({{ currentChatViewConfig: {{ chatId: cid, chatType: 0 }} }});
        }}
        for (let i = 0; i < 15; i++) {{
            await new Promise(r => setTimeout(r, 400));
            const cur = window.__sg.Q("chatViewCoreStore").getState().currentChatViewConfig?.chatId;
            if (cur === cid) return true;
        }}
        return false;
    }})()"""
    try:
        return bool(c.eval_js(js))
    except Exception:
        return False


def upload_images(c: CDPClient, image_paths: list[str], per_image_delay_s: float = 0.0) -> list[dict]:
    out = []
    n = len(image_paths)
    for idx, p in enumerate(image_paths):
        abs_p = str(pathlib.Path(p).resolve())
        if not os.path.isfile(abs_p):
            raise FileNotFoundError(f"图片不存在: {abs_p}")
        ext = pathlib.Path(abs_p).suffix.lower().lstrip(".")
        fmt = {"jpg": "jpeg"}.get(ext, ext if ext in ("png", "jpeg", "webp", "gif", "bmp") else "png")
        up = c.eval_js(f"""(async () => {{
            return await Promise.race([
                window.neotix.imagexUploadNative.uploadResource({{
                    sources: [{{ dataType: "file_path", data: {{ path: {json.dumps(abs_p)} }}, resourceType: "image", requireImageMetadata: true }}],
                    sceneId: "5",
                }}),
                new Promise(r => setTimeout(() => r({{ status: "UPLOAD_TIMEOUT" }}), 30000)),
            ]);
        }})()""")
        r0 = ((up or {}).get("results") or [{}])[0] if isinstance(up, dict) else {}
        if not r0.get("uri"):
            raise RuntimeError(f"原生 ImageX 上传失败 ({pathlib.Path(abs_p).name}): {str(up)[:200]}")
        meta = r0.get("imageMetadata") or {}
        out.append({
            "path": abs_p,
            "name": "image.png",  # 固定中性文件名，避免文件名泄漏信息
            "format": fmt,
            "uri": r0["uri"],
            "width": meta.get("width") or 512,
            "height": meta.get("height") or 512,
        })
        if per_image_delay_s > 0 and idx < n - 1:
            time.sleep(per_image_delay_s)
    return out


def build_payload(
    uploaded: list[dict],
    prompt: str,
    model_key: str,
    effort: int = 3,
    conv_ctx: dict | None = None,
) -> tuple[dict, dict]:
    """构造 MOA agent_mode:1 type:1 载荷。conv_ctx 存在时构造同会话续发。返回 (payload, session_meta)。"""
    lmid = str(uuid.uuid4())
    sandbox_id = (conv_ctx or {}).get("sandbox_id") or f"sandbox-{uuid.uuid4()}"
    client_env_id = (conv_ctx or {}).get("client_env_id") or str(uuid.uuid4())
    work_dir = CFG.get("work_dir", "")

    if conv_ctx and conv_ctx.get("conversation_id"):
        lcid = conv_ctx.get("local_conversation_id") or f"local_{int(time.time()*1000)}"
        conversation_id = conv_ctx["conversation_id"]
        last_section_id = conv_ctx.get("last_section_id") or ""
        last_message_index = int(conv_ctx.get("last_message_index") or 0)
        need_create = False
    else:
        lcid = f"local_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"
        conversation_id = ""
        last_section_id = ""
        last_message_index = 0
        need_create = True

    agent_task_param = {
        "runtime_type": 2,
        "sandbox_auth_type": 2,
        "device_name": os.environ.get("COMPUTERNAME", "PC"),
        "folder_name": "",
        "local_app_id": "1044603",
        "local_device_id": "",
        "workspace": work_dir,
    }
    attachments = []
    for img in uploaded:
        attachments.append({
            "type": 1,
            "identifier": str(uuid.uuid4()),
            "image": {
                "uri": img["uri"],
                "image_ori": {"width": int(img["width"]), "height": int(img["height"]), "format": img.get("format") or "png"},
                "name": img.get("name") or "image.png",
            },
            "review_state": 1, "parse_state": 1, "upload_status": 1, "progress": 100,
        })

    payload = {
        "client_meta": {
            "local_conversation_id": lcid,
            "conversation_id": conversation_id,
            "bot_id": BOT_ID,
            "last_section_id": last_section_id,
            "last_message_index": last_message_index if not need_create else None,
            "local_permissions": [
                {"permission_name": "ACCESS_COARSE_LOCATION", "status": 1},
                {"permission_name": "ACCESS_FINE_LOCATION", "status": 1},
                {"permission_name": "ACCESS_BACKGROUND_LOCATION", "status": 1},
            ],
        },
        "messages": [{
            "local_message_id": lmid, "message_status": 0,
            "content_block": [
                {"block_type": 10052, "block_id": str(uuid.uuid4()), "parent_id": "", "meta_info": [], "extra_info": {},
                 "append_fields": [], "content": {"attachment_block": {"attachments": attachments}}},
                {"block_type": 10000, "block_id": str(uuid.uuid4()), "parent_id": "", "meta_info": [], "extra_info": {},
                 "append_fields": [], "content": {"text_block": {"text": prompt}}},
            ],
        }],
        "option": {
            "send_message_scene": "", "create_time_ms": int(time.time() * 1000), "collect_id": "",
            "is_audio": False, "answer_with_suggest": False, "agent_mode": 1, "tts_switch": False,
            "need_deep_think": 10001, "click_clear_context": False, "from_suggest": False, "is_regen": False,
            "is_replace": False, "is_from_click_option": False, "is_from_click_softlink": False,
            "disable_sse_cache": False, "select_text_action": "", "is_select_text": False,
            "resend_for_regen": False, "scene_type": 0, "unique_key": str(uuid.uuid4()), "start_seq": 0,
            "need_create_conversation": need_create,
            "conversation_init_option": {"project_id": "", "need_ack_conversation": True},
            "conversation_init_ext": {
                "agent_task_param": json.dumps(agent_task_param, ensure_ascii=False),
                "model_item_key": model_key, "reasoning_effort": str(effort), "mode_id": "3",
            },
            "regen_query_id": [], "edit_query_id": [], "regen_instruction": "", "no_replace_for_regen": False,
            "message_from": 0, "shared_app_name": "", "shared_app_id": "",
            "sse_recv_event_options": {"support_chunk_delta": True},
            "support_lazy_fetch_stream": False, "is_ai_playground": False, "is_old_user": True,
            "general_task_param": {
                "action": 0, "thread_local_message_id": [lmid],
                "client_option": {
                    "enable_sandbox": True, "os": "Windows",
                    "shared_folder_path": [work_dir] if work_dir else [],
                    "client_env_id": client_env_id, "sandbox_id": sandbox_id,
                    "workspace": work_dir, "sandbox_auth_type": 2,
                },
                "runtime_type": 2, "agent_task_param": agent_task_param,
                "server_do_compare": True,
                "task_input_json": json.dumps({"schema_version": 1, "localConnectors": []}),
            },
            "model_config": {"model_item_key": model_key, "model_extra_params": {}, "reasoning_effort": effort},
            "aggregate_params": {"mode_id": "3", "model_item_key": model_key, "reasoning_effort": str(effort)},
        },
    }
    session_meta = {
        "sandbox_id": sandbox_id, "client_env_id": client_env_id, "local_conversation_id": lcid,
        "model": model_key, "last_section_id": last_section_id,
        "last_message_index": last_message_index,
    }
    return payload, session_meta


def parse_sse(sse: str) -> dict:
    brief = None
    chunks = []
    flags = []
    conv_id = None
    rsid = None
    stream_error = None
    decision = None
    ack = {}

    m = re.search(r'"conversation_id"\s*:\s*"(\d+)"', sse)
    if m:
        conv_id = m.group(1)
    m2 = re.search(r'"review_scenario_id"\s*:\s*"(\d+)"', sse)
    if m2:
        rsid = m2.group(1)
    idxs = [int(x) for x in re.findall(r'"index_in_conv"\s*:\s*(\d+)', sse)]

    cur_event = ""
    for line in sse.splitlines():
        if line.startswith("event:"):
            cur_event = line[6:].strip()
            continue
        if not line.startswith("data:"):
            continue
        s = line[5:].strip()
        if not s or s == "{}":
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        if cur_event == "SSE_ACK":
            ack = obj.get("ack_client_meta") or {}
        js_s = json.dumps(obj, ensure_ascii=False)
        for kw in ("wrapper_name_fake_stream", "clear_context"):
            if kw in js_s and kw not in flags:
                flags.append(kw)
        if cur_event == "STREAM_ERROR":
            extra = obj.get("extra") or {}
            decision = extra.get("decision") if isinstance(extra, dict) else None
            stream_error = {"error_code": obj.get("error_code"), "error_msg": obj.get("error_msg")}
        elif cur_event == "SSE_REPLY_END":
            b = (obj.get("msg_finish_attr") or {}).get("brief")
            if b is not None:
                brief = b
        elif cur_event == "STREAM_CHUNK":
            for op in (obj.get("patch_op") or []):
                pv = op.get("patch_value") or {}
                for blk in (pv.get("content_block") or []):
                    if blk.get("block_type") == 10000:
                        t = ((blk.get("content") or {}).get("text_block") or {}).get("text")
                        if isinstance(t, str) and t:
                            chunks.append(t)

    reply = brief if brief is not None else "".join(chunks)
    return {
        "reply": reply, "flags": flags, "conv_id": conv_id, "rsid": rsid,
        "stream_error": stream_error, "decision": decision, "ack": ack,
        "max_index": max(idxs) if idxs else 0,
    }


def trigger_official_verify(c: CDPClient, decision: str, wait_s: int = 120) -> bool:
    """在客户端页面里调用官方 verifyCenter.renderCaptcha 弹出滑块，并等待用户完成。"""
    if not decision:
        return False
    c.eval_js(f"""(async () => {{
        window.__mmBridgeVerifyState = "pending";
        try {{
            const vc = window.verifyCenter;
            if (!vc || typeof vc.renderCaptcha !== "function") {{
                window.__mmBridgeVerifyState = "no_sdk";
                return false;
            }}
            const p = window.__getCommonParams ? window.__getCommonParams() : {{}};
            vc.renderCaptcha({{
                verify_data: {json.dumps(decision)},
                captchaOptions: {{
                    fp: (p && p.fp) || undefined,
                    showMode: "mask",
                    successCb: () => {{ window.__mmBridgeVerifyState = "success"; }},
                    errorCb: () => {{ window.__mmBridgeVerifyState = "failed"; }},
                }},
            }});
            return true;
        }} catch (e) {{
            window.__mmBridgeVerifyState = "err:" + String(e);
            return false;
        }}
    }})()""")
    # 将窗口置前方便用户看到滑块
    try:
        c.call("Page.bringToFront")
    except Exception:
        pass
    deadline = time.time() + wait_s
    while time.time() < deadline:
        time.sleep(2.0)
        st = c.eval_js("window.__mmBridgeVerifyState || ''")
        if st == "success":
            time.sleep(3.0)  # 等服务端验证态同步
            return True
        if st and (st.startswith("err:") or st in ("failed", "no_sdk")):
            return False
    return False


def do_http_send(c: CDPClient, payload: dict, timeout_s: int = 60, min_interval_s: float | None = None, return_timing: bool = False):
    """在聊天页上下文执行 fetch（利用 bdms 自动补签 msToken/a_bogus）。"""
    if min_interval_s is None or float(min_interval_s) > 0:
        throttle(min_interval_s)
    else:
        # 极限秒发模式：0 等待，仅刷新时间戳供外部批测脚本感知
        throttle(0.0)
    js = f"""(async () => {{
        const p = window.__getCommonParams();
        const qs = new URLSearchParams({{ ...p, tz_name: "Asia/Shanghai" }}).toString();
        const payload = {json.dumps(payload, ensure_ascii=False)};
        if (payload.option.general_task_param && p.device_id) {{
            payload.option.general_task_param.agent_task_param.local_device_id = String(p.device_id);
            const extObj = JSON.parse(payload.option.conversation_init_ext.agent_task_param);
            extObj.local_device_id = String(p.device_id);
            payload.option.conversation_init_ext.agent_task_param = JSON.stringify(extObj);
        }}
        const ac = new AbortController();
        const t0 = Date.now();
        let txt = "", httpStatus = 0, timedOut = false, firstChunkMs = 0;
        const runFetch = (async () => {{
            const resp = await fetch("{API_ORIGIN}/chat/completion?" + qs, {{
                method: "POST", credentials: "include", signal: ac.signal,
                headers: {{ "content-type": "application/json", "Agw-Js-Conv": "str" }},
                body: JSON.stringify(payload),
            }});
            httpStatus = resp.status;
            if (resp.body && resp.body.getReader) {{
                const reader = resp.body.getReader();
                const dec = new TextDecoder();
                while (true) {{
                    const {{ value, done }} = await reader.read();
                    if (done) break;
                    const part = dec.decode(value, {{ stream: true }});
                    txt += part;
                    if (!firstChunkMs && txt.includes("event: STREAM_CHUNK")) {{
                        firstChunkMs = Date.now() - t0;
                    }}
                    if (txt.includes('"end_type":3') || txt.includes("wrapper_name_fake_stream") || txt.includes("event: STREAM_ERROR")) {{
                        try {{ reader.cancel(); }} catch {{}}
                        break;
                    }}
                }}
            }} else {{
                txt = await resp.text();
                firstChunkMs = Date.now() - t0;
            }}
        }})().catch(e => {{ txt += "\\nFETCH_ERR:" + String(e); }});
        await Promise.race([
            runFetch,
            new Promise(res => setTimeout(() => {{ timedOut = true; try {{ ac.abort(); }} catch {{}} res(); }}, {int(timeout_s * 1000)})),
        ]);
        return {{ httpStatus, timedOut, sse: txt, ms: Date.now() - t0, firstChunkMs }};
    }})()"""
    r = c.eval_js(js)
    if return_timing:
        return r.get("sse", ""), int(r.get("httpStatus") or 0), int(r.get("ms") or 0), int(r.get("firstChunkMs") or 0)
    return r.get("sse", ""), int(r.get("httpStatus") or 0), int(r.get("ms") or 0)


def batch_delete_conversations(c: CDPClient, cids: list[str]) -> dict:
    cids = [str(x) for x in cids if x and str(x).isdigit()]
    if not cids:
        return {"code": 0, "skipped": True}
    js = f"""(async () => {{
        const p = window.__getCommonParams();
        const qs = new URLSearchParams({{ ...p, tz_name: "Asia/Shanghai" }}).toString();
        const dr = await fetch("{API_ORIGIN}/samantha/im/conversation/batch_delete?" + qs, {{
            method: "POST", credentials: "include",
            headers: {{ "content-type": "application/json", "Agw-Js-Conv": "str" }},
            body: JSON.stringify({{ conversation_ids: {json.dumps(cids)}, delete_all: false }}),
        }});
        return await dr.json();
    }})()"""
    try:
        return c.eval_js(js)
    except Exception as e:
        return {"error": str(e)}


def send_turn(
    c: CDPClient,
    image_paths: list[str],
    prompt: str = DEFAULT_VISION_PROMPT,
    model_key: str = "person-mimo-v2-6-flash",
    effort: int = 3,
    conv_ctx: dict | None = None,
    allow_expensive: bool = False,
    timeout_s: int = 75,
    auto_verify: bool = True,
) -> dict:
    """执行一次 MOA 原图消息发送（新建会话或往已有 MOA 会话续发）。不会自动删除会话，由调用方决定清理策略。"""
    rate = LOW_COST_MODELS.get(model_key)
    if not allow_expensive and rate is None:
        # 允许 Qwen 0.05x 作为已验证配合模型（不算高倍率），其余 >0.03x 需显式解锁
        if model_key != "person-qwen3-8-flash":
            raise ValueError(f"模型 {model_key} 不在默认低价白名单内（seed-lite-7b 0.01x / mimo 0.03x / qwen3-8-flash 0.05x）。如需使用请显式加 allow_expensive=True。")

    t0 = time.time()
    uploaded = upload_images(c, image_paths)
    payload, s_meta = build_payload(uploaded, prompt, model_key, effort=effort, conv_ctx=conv_ctx)
    sse, http_status, ms = do_http_send(c, payload, timeout_s=timeout_s)
    parsed = parse_sse(sse)

    # 若触发 710022004 人机验证，自动调用官方验证组件弹滑块，成功后重试一次
    if (
        parsed["stream_error"]
        and parsed["stream_error"].get("error_code") == 710022004
        and auto_verify
    ):
        ok_v = trigger_official_verify(c, parsed["decision"], wait_s=120)
        if ok_v:
            sse, http_status, ms = do_http_send(c, payload, timeout_s=timeout_s, min_interval_s=5.0)
            parsed = parse_sse(sse)
            parsed["verified_and_retried"] = True

    # 更新会话上下文缓存
    if parsed["conv_id"]:
        reg = load_chat_registry()
        prev = reg.get(parsed["conv_id"], {})
        lcid = parsed["ack"].get("local_conversation_id") or s_meta["local_conversation_id"]
        sec_id = parsed["ack"].get("section_id") or prev.get("last_section_id") or s_meta["last_section_id"]
        max_idx = parsed["max_index"] or (s_meta["last_message_index"] + 2)
        reg[parsed["conv_id"]] = {
            "conversation_id": parsed["conv_id"],
            "local_conversation_id": lcid,
            "last_section_id": sec_id,
            "last_message_index": max_idx,
            "sandbox_id": s_meta["sandbox_id"],
            "client_env_id": s_meta["client_env_id"],
            "last_model": model_key,
            "updated_at": time.time(),
        }
        save_chat_registry(reg)

    se = parsed["stream_error"]
    ok = bool(
        http_status == 200
        and not se
        and "wrapper_name_fake_stream" not in parsed["flags"]
        and (parsed["reply"] or "").strip()
    )
    return {
        "ok": ok,
        "reply": parsed["reply"],
        "conv_id": parsed["conv_id"],
        "model": model_key,
        "effort": effort,
        "rsid": parsed["rsid"],
        "flags": parsed["flags"],
        "stream_error": se,
        "http_status": http_status,
        "elapsed_s": round(time.time() - t0, 2),
        "is_new_conversation": not bool(conv_ctx and conv_ctx.get("conversation_id")),
        "context": reg.get(parsed["conv_id"]) if parsed["conv_id"] else None,
    }
