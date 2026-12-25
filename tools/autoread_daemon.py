"""MM-AutoRead-Bridge 路线 B 本地守护桥（独立监听 127.0.0.1:50195，绝不干扰 50188 现有服务）。

核心原理（形态 C：模型自主 Read -> 自动同会话原图附件直达）：
1. 客户端 JSRuntime_Service_Moa 中的 main.js 补丁（mode=autoread_bridge）拦截模型自主发起的
   原生 Read(图片) 工具调用，向 http://127.0.0.1:50195/autoread_event 发送 {tcid, sandbox_id, path, mime}。
2. 守护桥根据运行策略响应 main.js：
   - b_t2（默认推荐，防死锁）：立即返回轻量文本回执让当前工具步优雅收尾，后台并行上传原图、
     通过 sandbox_id 精准定位该 MOA 会话的真实上下文（conversation_id / section_id / max_index /
     client_env_id / workspace / 当前模型），待当前 Turn 完成（is_finish=1）后，通过聊天页 bdms
     签名环境以 MOA agent_mode:1 + type:1 原图附件直发同一个会话（rsid=200000000279）。
   - b_t3_probe（并发探测）：让 main.js 暂缓上报回执 hold_ms，期间立即向同一活跃会话试发一次
     同会话附件 /chat/completion，记录服务端并发响应（是否允许并发 / 排队 / 冲突错误码）。
   - b_t1_concurrent（附件先行 + 延迟回执）：先投递附件收到 ACK 后再放行回执，测试当前 Turn 可见性。
   - passthrough：直接返回 fallback，让 main.js 走原生 Read 逻辑。

安全护栏：
- 严格遵循 env.local.json 的 protected_conversation_ids，绝不向受保护会话投递或删除。
- 遇到 710022004 / shark_admin 立即置 risk_locked=True 熔断，停止自动续发并记录日志。
- 默认沿用会话当前所选模型（且不自动升级到 >0.08x 高倍率模型）。
"""
from __future__ import annotations

import json
import logging
import os
import pathlib
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from paths import API_ORIGIN, BOT_ID, CDP_PORT, CFG, CHAT_TARGET_KEY, PROTECTED_CONV_IDS, SCRATCH
import bridge_core as bc

ROOT = pathlib.Path(SCRATCH).parent
LOG_DIR = ROOT / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
STATE_DIR = bc.STATE_DIR
PID_FILE = STATE_DIR / "autoread_daemon.pid"
DELIVERIES_FILE = pathlib.Path(SCRATCH) / "autoread_deliveries.json"

PORT = int(CFG.get("autoread_api_port", 50195))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "autoread_daemon.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("autoread_daemon")

# 允许自动续发的模型（保护钱包，避免误烧 >=0.46x 模型；允许用户显式配 allow_expensive）
SAFE_AUTO_MODELS = {
    "seed-lite-7b",
    "person-deepseek-v4-1-flash-261017",
    "person-mimo-v2-6-flash",
    "person-qwen3-8-flash",
    "person-kimi-k3-2-flash",
}

CONFIG_LOCK = threading.Lock()
CONFIG = {
    "mode": "b_t1_fast",           # b_t1_fast（极限秒发，默认）| b_t2（优雅收尾）| b_t3_probe | passthrough
    "hold_ms": 6500,               # b_t1_fast / b_t3_probe 延迟回执毫秒数（覆盖原图上传完成，防回执提前唤醒 Turn 1）
    "batch_window_s": 0.12,        # 同 Turn 多图 Read 极速合并窗口秒数（120ms）
    "followup_min_gap_s": 0.4,     # b_t2 模式下 Turn 完结到自动续发的最小间隔秒数
    "adaptive_burst_window_s": 8.0,# 短时间突发连发检测窗口秒数（日常间隔 >8s 时 0ms 秒发）
    "adaptive_burst_gap_s": 2.5,   # 若 8s 内连续多次触发自动发图，自动补齐该最小安全间隔防滑块
    "turn_wait_timeout_s": 18.0,   # b_t2 等待当前 Turn 收尾的最长秒数
    "model_override": None,        # None 表示严格沿用当前会话 UI 模型
    "allow_expensive": False,
    "risk_locked": False,
}

# 去重、长连 CDP 复用与按 sandbox_id 聚合队列
STATE_LOCK = threading.Lock()
SEEN_TCIDS: dict[str, float] = {}
PENDING_BATCHES: dict[str, dict] = {}   # sandbox_id -> {paths, tcids, created_at, worker_started}
DELIVERIES: list[dict] = []
CDP_LOCK = threading.Lock()
_CACHED_CDP: bc.CDPClient | None = None
_LAST_SEND_TS: float = 0.0


def _get_persistent_cdp() -> bc.CDPClient:
    """复用聊天页 CDP 长连接（省去每次建连 + webpack 探测的 0.3~0.5s），断线自动重连。"""
    global _CACHED_CDP
    if _CACHED_CDP is not None:
        try:
            ok = _CACHED_CDP.eval_js("!!(window.__probeReq && window.__sg && window.__getCommonParams)")
            if ok:
                return _CACHED_CDP
        except Exception:
            pass
        try:
            _CACHED_CDP.close()
        except Exception:
            pass
        _CACHED_CDP = None
    _CACHED_CDP = bc.connect_chat_cdp(auto_start=False, timeout_s=90)
    return _CACHED_CDP


def _reset_persistent_cdp() -> None:
    global _CACHED_CDP
    if _CACHED_CDP is not None:
        try:
            _CACHED_CDP.close()
        except Exception:
            pass
        _CACHED_CDP = None


def _save_deliveries() -> None:
    try:
        DELIVERIES_FILE.write_text(json.dumps(DELIVERIES[-50:], ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def locate_conversation_by_sandbox(c: bc.CDPClient, sandbox_id: str, target_tcids: list[str] | None = None) -> dict | None:
    """在聊天页 useMessageStore 中按 sandbox_id 精准定位正在执行 Read 的 MOA 会话上下文。"""
    js = f"""(() => {{
        const targetSb = {json.dumps(sandbox_id)};
        const targetTcids = {json.dumps(target_tcids or [])};
        const req = window.__probeReq;
        const sg = window.__sg;
        const activeCid = sg?.Q?.("chatViewCoreStore")?.getState?.()?.currentChatViewConfig?.chatId || "";
        const uiModel = sg?.Q?.("chatInputStore")?.getState?.()?.modelSelectValueV2 || "";
        const uiEffort = sg?.Q?.("chatInputStore")?.getState?.()?.reasoningEffortValueV2 || 3;

        let msgMap = null;
        for (const id of Object.keys(req.c || {{}})) {{
            try {{
                const ex = req.c[id]?.exports;
                if (ex?.useMessageStore?.getState) {{
                    msgMap = ex.useMessageStore.getState().messageMap || {{}};
                    break;
                }}
            }} catch {{}}
        }}
        if (!msgMap) return null;

        function isBotDone(m) {{
            return !!(
                m?.ext?.is_finish === "1"
                || m?.status === 2
                || m?.status === 5
                || m?.local_info?.finish_reply
                || m?.local_info?.finish_async_reply
            );
        }}

        function inspectConv(cid) {{
            const raw = msgMap[cid];
            if (!raw) return null;
            const msgs = Object.values(raw).filter(Boolean);
            if (!msgs.length) return null;
            let matchedSb = false;
            let gtpObj = null;
            let lcid = "";
            let lastSec = "";
            let maxIdx = 0;
            let botCount = 0;
            let streamingBots = 0;
            let lastBotDone = false;
            let lastBotText = "";
            let lastBotFinishReason = "";
            let targetTcidFound = false;
            let targetTcidBotDone = false;
            let lastUserText = "";

            // 混合排序：先按创建时间（未入库流式消息常 index=0 但 create_time 最新），无时间再用 index
            msgs.sort((a, b) => {{
                const ta = Number(a.create_time || 0), tb = Number(b.create_time || 0);
                if (ta && tb && ta !== tb) return ta - tb;
                const ia = Math.max(Number(a.index || 0), Number(a.index_in_conv || 0));
                const ib = Math.max(Number(b.index || 0), Number(b.index_in_conv || 0));
                return ia - ib;
            }});
            for (const m of msgs) {{
                const ix = Math.max(Number(m.index || 0), Number(m.index_in_conv || 0));
                if (ix > maxIdx) maxIdx = ix;
                if (m.local_conversation_id) lcid = m.local_conversation_id;
                if (m.section_id) lastSec = m.section_id;
                const gtpRaw = m?.ext?.general_task_param;
                if (typeof gtpRaw === "string" && gtpRaw.includes("sandbox_id")) {{
                    try {{
                        const parsed = JSON.parse(gtpRaw);
                        if (parsed?.client_option?.sandbox_id === targetSb) {{
                            matchedSb = true;
                            gtpObj = parsed;
                        }} else if (!gtpObj) {{
                            gtpObj = parsed;
                        }}
                    }} catch {{}}
                }}
                if (m.user_type === 1) {{
                    const blks = m.content_block || m.content_blocks_v2 || [];
                    for (const blk of blks) {{
                        const t = blk?.content?.text_block?.text;
                        if (typeof t === "string" && t.trim()) lastUserText = t.trim();
                    }}
                    if (!lastUserText && typeof m.content === "string" && m.content.trim()) {{
                        lastUserText = m.content.slice(0, 300);
                    }}
                }}
                if (m.user_type === 2) {{
                    botCount++;
                    const done = isBotDone(m);
                    if (!done) streamingBots++;
                    lastBotDone = done;
                    lastBotText = (m.tts_content || "").trim();
                    lastBotFinishReason = m?.ext?.finish_reason_chat || "";
                    if (targetTcids.length) {{
                        try {{
                            const s = JSON.stringify(m.content_blocks_v2 || m.content_block || []);
                            for (const tc of targetTcids) {{
                                if (tc && s.includes(tc)) {{
                                    targetTcidFound = true;
                                    if (done) targetTcidBotDone = true;
                                }}
                            }}
                        }} catch {{}}
                    }}
                }}
            }}
            return {{
                cid: String(cid),
                matchedSb,
                isActive: String(cid) === String(activeCid),
                local_conversation_id: lcid,
                last_section_id: lastSec,
                last_message_index: maxIdx,
                bot_count: botCount,
                streaming_bots: streamingBots,
                last_bot_done: lastBotDone && streamingBots === 0,
                target_tcid_found: targetTcidFound,
                target_tcid_bot_done: targetTcidBotDone,
                last_bot_text: lastBotText.slice(0, 200),
                last_bot_finish_reason: lastBotFinishReason,
                last_user_text: lastUserText.slice(0, 400),
                gtp: gtpObj,
                ui_model: uiModel,
                ui_effort: uiEffort,
            }};
        }}

        // 1. 优先全表精确匹配 sandbox_id
        for (const cid of Object.keys(msgMap)) {{
            if (!/^\\d+$/.test(String(cid))) continue;
            const info = inspectConv(cid);
            if (info && info.matchedSb) return info;
        }}
        // 2. 保底检查当前活跃数字会话（防止 sandbox_id 在首包尚未写入 ext 时漏掉）
        if (activeCid && /^\\d+$/.test(String(activeCid))) {{
            const info = inspectConv(activeCid);
            if (info) return info;
        }}
        return null;
    }})()"""
    return c.eval_js(js)


def build_exact_moa_followup_payload(
    uploaded: list[dict],
    prompt: str,
    conv_info: dict,
    model_key: str,
    effort: int = 3,
) -> dict:
    """基于目标 MOA 会话的真实 general_task_param 构造零偏差同会话续发载荷。"""
    lmid = str(uuid.uuid4())
    gtp = conv_info.get("gtp") or {}
    co = gtp.get("client_option") or {}
    atp = gtp.get("agent_task_param") or {}

    work_dir = co.get("workspace") or atp.get("workspace") or CFG.get("work_dir", "")
    sandbox_id = co.get("sandbox_id") or f"sandbox-{uuid.uuid4()}"
    client_env_id = co.get("client_env_id") or str(uuid.uuid4())
    shared_folders = co.get("shared_folder_path") or ([work_dir] if work_dir else [])

    agent_task_param = {
        "runtime_type": int(atp.get("runtime_type") or 2),
        "sandbox_auth_type": int(atp.get("sandbox_auth_type") or 2),
        "device_name": atp.get("device_name") or os.environ.get("COMPUTERNAME", "PC"),
        "folder_name": atp.get("folder_name") or "",
        "local_app_id": str(atp.get("local_app_id") or "1044603"),
        "local_device_id": str(atp.get("local_device_id") or ""),
        "workspace": work_dir,
    }
    client_option = {
        "enable_sandbox": True,
        "os": "Windows",
        "shared_folder_path": shared_folders,
        "client_env_id": client_env_id,
        "sandbox_id": sandbox_id,
        "workspace": work_dir,
        "sandbox_auth_type": int(co.get("sandbox_auth_type") or 2),
    }
    if co.get("agent_workspace"):
        client_option["agent_workspace"] = co["agent_workspace"]

    attachments = []
    for img in uploaded:
        attachments.append({
            "type": 1,
            "identifier": str(uuid.uuid4()),
            "image": {
                "uri": img["uri"],
                "image_ori": {
                    "width": int(img["width"]),
                    "height": int(img["height"]),
                    "format": img.get("format") or "png",
                },
                "name": img.get("name") or "image.png",
            },
            "review_state": 1,
            "parse_state": 1,
            "upload_status": 1,
            "progress": 100,
        })

    return {
        "client_meta": {
            "local_conversation_id": conv_info.get("local_conversation_id") or f"local_{int(time.time()*1000)}",
            "conversation_id": str(conv_info["cid"]),
            "bot_id": BOT_ID,
            "last_section_id": str(conv_info.get("last_section_id") or ""),
            "last_message_index": int(conv_info.get("last_message_index") or 2),
            "local_permissions": [
                {"permission_name": "ACCESS_COARSE_LOCATION", "status": 1},
                {"permission_name": "ACCESS_FINE_LOCATION", "status": 1},
                {"permission_name": "ACCESS_BACKGROUND_LOCATION", "status": 1},
            ],
        },
        "messages": [{
            "local_message_id": lmid,
            "message_status": 0,
            "content_block": [
                {
                    "block_type": 10052, "block_id": str(uuid.uuid4()), "parent_id": "",
                    "meta_info": [], "extra_info": {}, "append_fields": [],
                    "content": {"attachment_block": {"attachments": attachments}},
                },
                {
                    "block_type": 10000, "block_id": str(uuid.uuid4()), "parent_id": "",
                    "meta_info": [], "extra_info": {}, "append_fields": [],
                    "content": {"text_block": {"text": prompt}},
                },
            ],
        }],
        "option": {
            "send_message_scene": "",
            "create_time_ms": int(time.time() * 1000),
            "collect_id": "",
            "is_audio": False,
            "answer_with_suggest": False,
            "agent_mode": 1,
            "tts_switch": False,
            "need_deep_think": 10001,
            "click_clear_context": False,
            "from_suggest": False,
            "is_regen": False,
            "is_replace": False,
            "is_from_click_option": False,
            "is_from_click_softlink": False,
            "disable_sse_cache": False,
            "select_text_action": "",
            "is_select_text": False,
            "resend_for_regen": False,
            "scene_type": 0,
            "unique_key": str(uuid.uuid4()),
            "start_seq": 0,
            "need_create_conversation": False,
            "conversation_init_option": {"project_id": "", "need_ack_conversation": True},
            "conversation_init_ext": {
                "agent_task_param": json.dumps(agent_task_param, ensure_ascii=False),
                "model_item_key": model_key,
                "reasoning_effort": str(effort),
                "mode_id": "3",
            },
            "regen_query_id": [],
            "edit_query_id": [],
            "regen_instruction": "",
            "no_replace_for_regen": False,
            "message_from": 0,
            "shared_app_name": "",
            "shared_app_id": "",
            "sse_recv_event_options": {"support_chunk_delta": True},
            "support_lazy_fetch_stream": False,
            "is_ai_playground": False,
            "is_old_user": True,
            "general_task_param": {
                "action": 0,
                "thread_local_message_id": [lmid],
                "client_option": client_option,
                "runtime_type": int(gtp.get("runtime_type") or 2),
                "agent_task_param": agent_task_param,
                "server_do_compare": True,
                "task_input_json": json.dumps({"schema_version": 1, "localConnectors": []}),
            },
            "model_config": {
                "model_item_key": model_key,
                "model_extra_params": {},
                "reasoning_effort": effort,
            },
            "aggregate_params": {
                "mode_id": "3",
                "model_item_key": model_key,
                "reasoning_effort": str(effort),
            },
        },
    }


def _process_sandbox_batch(sandbox_id: str) -> None:
    global _LAST_SEND_TS
    with CONFIG_LOCK:
        cfg = dict(CONFIG)
    mode = cfg["mode"]
    t0 = time.time()

    # 极速多图合并窗口（默认 120ms，同 Turn 连续 Read 自动合为一包，单图几乎零等待）
    bw = float(cfg.get("batch_window_s", 0.12))
    if bw > 0:
        time.sleep(bw)

    with STATE_LOCK:
        batch = PENDING_BATCHES.pop(sandbox_id, None)
    if not batch:
        return

    paths = batch["paths"]
    tcids = batch["tcids"]
    rec = {
        "ts": t0,
        "mode": mode,
        "sandbox_id": sandbox_id,
        "tcids": tcids,
        "images": [os.path.basename(p) for p in paths],
        "ok": False,
    }
    log.info("Processing autoread batch mode=%s sandbox=%s images=%s", mode, sandbox_id, rec["images"])

    if cfg.get("risk_locked"):
        rec["error"] = "aborted_risk_locked"
        DELIVERIES.append(rec)
        _save_deliveries()
        return

    with CDP_LOCK:
        try:
            t_cdp0 = time.time()
            c = _get_persistent_cdp()
            rec["cdp_s"] = round(time.time() - t_cdp0, 3)

            # Step 1: 极速定位对应 MOA 会话（通常首次 5ms 即命中）
            conv = None
            for _ in range(25):
                conv = locate_conversation_by_sandbox(c, sandbox_id, tcids)
                if conv and conv.get("cid"):
                    break
                time.sleep(0.15)
            if not conv or not conv.get("cid"):
                rec["error"] = "conversation_not_found_for_sandbox"
                log.warning("Could not locate conversation for sandbox=%s", sandbox_id)
                DELIVERIES.append(rec)
                _save_deliveries()
                return

            cid = str(conv["cid"])
            rec["conv_id"] = cid
            rec["matched_sandbox"] = bool(conv.get("matchedSb"))

            # 受保护会话硬隔离
            if cid in [str(x) for x in PROTECTED_CONV_IDS]:
                rec["error"] = f"blocked_protected_conv_{cid}"
                log.error("Refusing autoread delivery into protected conversation %s", cid)
                DELIVERIES.append(rec)
                _save_deliveries()
                return

            # Step 2: 零延迟原生 ImageX 上传原图（移除末尾白等 sleep(1.0)）
            t_up = time.time()
            uploaded = bc.upload_images(c, paths, per_image_delay_s=0.1 if len(paths) > 1 else 0.0)
            rec["upload_s"] = round(time.time() - t_up, 3)
            rec["uris"] = [u["uri"] for u in uploaded]

            # Step 3: 按策略决定何时发同会话附件
            if mode == "b_t2":
                # 极速 B-T2：精准等待 Turn 1 结束（去掉 6s 死等），轮询步长缩短到 0.25s
                deadline = time.time() + float(cfg["turn_wait_timeout_s"])
                saw_streaming = False
                init_bot_cnt = int(conv.get("bot_count") or 0)
                while time.time() < deadline:
                    conv_now = locate_conversation_by_sandbox(c, sandbox_id, tcids)
                    if conv_now and conv_now.get("cid") == cid:
                        conv = conv_now
                        if conv.get("streaming_bots", 0) > 0:
                            saw_streaming = True
                        if conv.get("last_bot_done") and (
                            saw_streaming
                            or int(conv.get("bot_count") or 0) > init_bot_cnt
                            or "等待原图" in (conv.get("last_bot_text") or "")
                            or time.time() - t0 > 3.2
                        ):
                            break
                    time.sleep(0.25)
                rec["turn_wait_done"] = bool(conv.get("last_bot_done"))
                rec["prev_bot_count"] = int(conv.get("bot_count") or 0)
                rec["prev_bot_text"] = conv.get("last_bot_text")
                gap = float(cfg["followup_min_gap_s"])
                if gap > 0:
                    time.sleep(gap)
            else:
                # b_t1_fast / b_t3_probe / b_t1_concurrent：极限秒发！
                # 上传完立即 5ms 刷新一次最新 index/section_id 后零等待直接发图（服务端优雅中断 Turn 1 且免单）
                conv_fresh = locate_conversation_by_sandbox(c, sandbox_id, tcids)
                if conv_fresh and conv_fresh.get("cid") == cid:
                    conv = conv_fresh
                rec["turn_wait_done"] = False
                rec["prev_bot_count"] = int(conv.get("bot_count") or 0)
                # 自适应防连点退避：日常间隔 >8s 时 0ms 立即发射；短时间突发连续触发才补足安全小间隔
                burst_win = float(cfg.get("adaptive_burst_window_s", 8.0))
                burst_gap = float(cfg.get("adaptive_burst_gap_s", 2.5))
                since_last = time.time() - _LAST_SEND_TS
                if _LAST_SEND_TS > 0 and since_last < burst_win and since_last < burst_gap:
                    wait_b = burst_gap - since_last
                    rec["burst_throttle_s"] = round(wait_b, 3)
                    time.sleep(wait_b)

            # Step 4: 确定模型（沿用当前会话所选模型并走成本护栏）
            model_key = cfg.get("model_override") or conv.get("ui_model") or "seed-lite-7b"
            if model_key not in SAFE_AUTO_MODELS and not cfg.get("allow_expensive"):
                log.warning("Model %s exceeds safe list, falling back to person-mimo-v2-6-flash", model_key)
                model_key = "person-mimo-v2-6-flash"
            rec["model"] = model_key

            img_names = "、".join(os.path.basename(p) for p in paths)
            prompt = (
                f"[自动原图回传] 以上附带图片即你刚才通过 Read 请求读取的本地原图（{img_names}），已通过高保真原图通道送达当前对话。"
                "请不要再调用 Read 或任何终端/脚本/裁剪工具，直接观察此原图并准确完整地按用户上一条消息的要求作答。"
            )
            payload = build_exact_moa_followup_payload(
                uploaded, prompt, conv, model_key=model_key, effort=3
            )
            rec["last_message_index_used"] = payload["client_meta"]["last_message_index"]
            rec["last_section_id_used"] = payload["client_meta"]["last_section_id"]
            rec["pre_send_s"] = round(time.time() - t0, 3)

            # Step 5: 经聊天页 bdms 自动签名发出同会话 MOA type:1 附件请求（极限秒发 0 延迟）
            min_iv = 0.0 if mode != "b_t2" else 0.5
            _LAST_SEND_TS = time.time()
            sse, http_status, ms, first_chunk_ms = bc.do_http_send(
                c, payload, timeout_s=75, min_interval_s=min_iv, return_timing=True
            )
            parsed = bc.parse_sse(sse)
            rec["http_status"] = http_status
            rec["first_chunk_ms"] = first_chunk_ms
            rec["ttfb_total_s"] = round(rec["pre_send_s"] + first_chunk_ms / 1000.0, 3) if first_chunk_ms else None
            rec["send_ms"] = ms
            rec["rsid"] = parsed.get("rsid")
            rec["flags"] = parsed.get("flags")
            rec["stream_error"] = parsed.get("stream_error")
            rec["reply"] = parsed.get("reply")
            rec["sse_head"] = sse[:600] if not parsed.get("reply") else ""
            rec["elapsed_s"] = round(time.time() - t0, 3)

            if parsed.get("stream_error") and parsed["stream_error"].get("error_code") == 710022004:
                with CONFIG_LOCK:
                    CONFIG["risk_locked"] = True
                rec["risk_lock"] = True
                log.error("RISK LOCK 710022004 detected! AutoRead daemon halted.")
            else:
                rec["ok"] = bool(
                    http_status == 200
                    and not parsed.get("stream_error")
                    and "wrapper_name_fake_stream" not in (parsed.get("flags") or [])
                    and (parsed.get("reply") or "").strip()
                )
                # Step 6: 轻量检查 UI 自动同步（给 IM 长连 0.5s 即可，不必拖慢日志写入）
                if rec["ok"]:
                    time.sleep(0.5)
                    conv_after = locate_conversation_by_sandbox(c, sandbox_id, tcids)
                    synced = bool(conv_after and int(conv_after.get("bot_count") or 0) > rec.get("prev_bot_count", 0))
                    rec["ui_auto_synced"] = synced
                    if not synced and conv_after and conv_after.get("isActive"):
                        try:
                            c.eval_js(f"""(async () => {{
                                const st = window.__sg.Q("chatViewCoreStore");
                                st.setState({{ currentChatViewConfig: {{ chatId: "local_refresh_" + Date.now(), chatType: 0 }} }});
                                await new Promise(r => setTimeout(r, 300));
                                st.setState({{ currentChatViewConfig: {{ chatId: {json.dumps(cid)}, chatType: 0 }} }});
                            }})()""")
                            time.sleep(1.2)
                            conv_after2 = locate_conversation_by_sandbox(c, sandbox_id, tcids)
                            rec["ui_synced_after_refresh"] = bool(
                                conv_after2 and int(conv_after2.get("bot_count") or 0) > rec.get("prev_bot_count", 0)
                            )
                        except Exception as e_ref:
                            rec["ui_refresh_err"] = str(e_ref)[:160]
            log.info(
                "Delivery done conv=%s mode=%s ok=%s pre_send=%.2fs upload=%.2fs ttfb=%.2fs total=%.2fs rsid=%s err=%s reply=%s",
                cid, mode, rec["ok"], rec.get("pre_send_s") or 0, rec.get("upload_s") or 0,
                rec.get("ttfb_total_s") or 0, rec.get("elapsed_s") or 0,
                rec["rsid"], rec["stream_error"], (rec.get("reply") or "")[:80],
            )
        except Exception as e:
            _reset_persistent_cdp()
            rec["error"] = str(e)[:400]
            log.exception("Autoread delivery failed for sandbox=%s", sandbox_id)
        finally:
            DELIVERIES.append(rec)
            _save_deliveries()


class Handler(BaseHTTPRequestHandler):
    def _json(self, code: int, data: dict):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.path.startswith("/status"):
            with CONFIG_LOCK:
                cfg = dict(CONFIG)
            self._json(200, {
                "daemon_ok": True,
                "port": PORT,
                "pid": os.getpid(),
                "cdp_online": bc.cdp_ready(),
                "config": cfg,
                "deliveries_count": len(DELIVERIES),
                "last_delivery": DELIVERIES[-1] if DELIVERIES else None,
            })
        elif self.path.startswith("/deliveries"):
            self._json(200, {"count": len(DELIVERIES), "deliveries": DELIVERIES[-20:]})
        else:
            self._json(404, {"ok": False, "error": "not_found"})

    def do_POST(self):
        ln = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(ln) if ln else b"{}"
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            self._json(400, {"ok": False, "error": "invalid_json"})
            return

        if self.path.startswith("/config"):
            with CONFIG_LOCK:
                for k in (
                    "mode", "hold_ms", "batch_window_s", "followup_min_gap_s",
                    "adaptive_burst_window_s", "adaptive_burst_gap_s",
                    "turn_wait_timeout_s", "model_override", "allow_expensive", "risk_locked",
                ):
                    if k in body:
                        CONFIG[k] = body[k]
                cfg = dict(CONFIG)
            log.info("Config updated: %s", cfg)
            self._json(200, {"ok": True, "config": cfg})
            return

        if self.path.startswith("/clear-deliveries"):
            DELIVERIES.clear()
            _save_deliveries()
            self._json(200, {"ok": True})
            return

        if self.path.startswith("/autoread_event"):
            with CONFIG_LOCK:
                cfg = dict(CONFIG)
            mode = cfg["mode"]
            if mode == "passthrough" or cfg.get("risk_locked"):
                self._json(200, {"ok": False, "action": "fallback", "reason": "passthrough_or_risk_locked"})
                return

            tcid = str(body.get("tcid") or "")
            sandbox_id = str(body.get("sandbox_id") or "")
            img_path = str(body.get("path") or "")
            if not sandbox_id or not img_path or not os.path.isfile(img_path):
                self._json(200, {"ok": False, "action": "fallback", "reason": "invalid_params_or_missing_file"})
                return

            now = time.time()
            with STATE_LOCK:
                # 清理 10 分钟前去重记录
                for k in [k for k, ts in SEEN_TCIDS.items() if now - ts > 600]:
                    SEEN_TCIDS.pop(k, None)
                is_dup = bool(tcid and tcid in SEEN_TCIDS)
                if tcid:
                    SEEN_TCIDS[tcid] = now
                if not is_dup:
                    b = PENDING_BATCHES.get(sandbox_id)
                    if not b:
                        b = {"paths": [], "tcids": [], "created_at": now, "worker_started": False}
                        PENDING_BATCHES[sandbox_id] = b
                    if img_path not in b["paths"]:
                        b["paths"].append(img_path)
                    if tcid and tcid not in b["tcids"]:
                        b["tcids"].append(tcid)
                    if not b["worker_started"]:
                        b["worker_started"] = True
                        threading.Thread(target=_process_sandbox_batch, args=(sandbox_id,), daemon=True).start()

            receipt_text = (
                f'[MM-AutoRead] 图片 "{os.path.basename(img_path)}" 已接管并将通过高保真原图附件自动送达当前会话下一条消息。'
                "请不要调用任何终端/脚本/裁剪命令，也不要再次调用 Read；现在请仅简短回复“等待原图附件”以结束本步。"
            )
            if mode in ("b_t1_fast", "b_t3_probe", "b_t1_concurrent"):
                self._json(200, {
                    "ok": True,
                    "mode": mode,
                    "action": "hold_then_receipt",
                    "hold_ms": int(cfg["hold_ms"]),
                    "receipt_text": receipt_text,
                })
            else:
                self._json(200, {
                    "ok": True,
                    "mode": mode,
                    "action": "stage_attachment",
                    "receipt_text": receipt_text,
                })
            return

        self._json(404, {"ok": False, "error": "unknown_endpoint"})


def _warmup_cdp() -> None:
    try:
        if bc.cdp_ready():
            with CDP_LOCK:
                _get_persistent_cdp()
            log.info("Persistent CDP warmed up and ready.")
    except Exception as e:
        log.info("Initial CDP warmup skipped: %s", e)


def main() -> int:
    PID_FILE.write_text(json.dumps({"pid": os.getpid(), "port": PORT, "at": time.time()}), encoding="utf-8")
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=_warmup_cdp, daemon=True).start()
    log.info("autoread_daemon listening on 127.0.0.1:%d pid=%d mode=%s", PORT, os.getpid(), CONFIG["mode"])
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        PID_FILE.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
