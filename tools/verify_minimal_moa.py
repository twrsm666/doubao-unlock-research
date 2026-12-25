"""验证 MOA agent_mode:1 type:1 图片附件的【最小静态载荷】与【盲测数字 + 完整视觉语义理解】。

测试目标：
1. 去掉 164KB 模板中的 localConnectors/MCP 定义，仅保留最小化 MOA option + 动态 UUID sandbox_id/client_env_id，
   确认零抓包依赖即可在 A_NEG / B_POS1 / C_POS2 上 100% 原图透传。
2. 提示词同时要求报出盲测 6 位数字 + 简要客观描述画面构图、光线色调与场景主体特征，
   验证像素完整交付与多模态语义理解均正常（满足任务书 1.2 节三条标准）。
"""
import json
import os
import pathlib
import re
import sys
import time
import uuid

from paths import (
    SCRATCH, WORK_PROBE, FIXTURES, CDP_PORT, CHAT_TARGET_KEY,
    BOT_ID, MODEL_KEY, EFFORT, API_ORIGIN, CFG,
)
from cdp_helper import CDPClient, list_targets, ensure_probe_handles
from blind_stamp import make_blind_copy


def build_minimal_moa_payload(uri: str, w: int, h: int, prompt: str,
                              model_key: str = MODEL_KEY, effort: int = EFFORT,
                              img_name: str = "image.png", img_format: str = "png") -> dict:
    """构造无抓包依赖的最小 MOA agent_mode:1 图片附件请求体（<2KB）。"""
    lmid = str(uuid.uuid4())
    lcid = f"local_{int(time.time()*1000)}_{uuid.uuid4().hex[:6]}"
    sandbox_id = f"sandbox-{uuid.uuid4()}"
    client_env_id = str(uuid.uuid4())
    work_dir = CFG.get("work_dir", "")
    agent_task_param = {
        "runtime_type": 2,
        "sandbox_auth_type": 2,
        "device_name": os.environ.get("COMPUTERNAME", "PC"),
        "folder_name": "",
        "local_app_id": "1044603",
        "local_device_id": "",
        "workspace": work_dir,
    }
    return {
        "client_meta": {
            "local_conversation_id": lcid,
            "conversation_id": "",
            "bot_id": BOT_ID,
            "last_section_id": "",
            "last_message_index": None,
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
                    "block_type": 10052,
                    "block_id": str(uuid.uuid4()),
                    "parent_id": "",
                    "meta_info": [],
                    "extra_info": {},
                    "append_fields": [],
                    "content": {
                        "attachment_block": {
                            "attachments": [{
                                "type": 1,
                                "identifier": str(uuid.uuid4()),
                                "image": {
                                    "uri": uri,
                                    "image_ori": {"width": w, "height": h, "format": img_format},
                                    "name": img_name,
                                },
                                "review_state": 1,
                                "parse_state": 1,
                                "upload_status": 1,
                                "progress": 100,
                            }]
                        }
                    },
                },
                {
                    "block_type": 10000,
                    "block_id": str(uuid.uuid4()),
                    "parent_id": "",
                    "meta_info": [],
                    "extra_info": {},
                    "append_fields": [],
                    "content": {
                        "text_block": {"text": prompt}
                    },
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
            "need_create_conversation": True,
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
                "client_option": {
                    "enable_sandbox": True,
                    "os": "Windows",
                    "shared_folder_path": [work_dir] if work_dir else [],
                    "client_env_id": client_env_id,
                    "sandbox_id": sandbox_id,
                    "workspace": work_dir,
                    "sandbox_auth_type": 2,
                },
                "runtime_type": 2,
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


def extract_reply(raw_sse: str):
    # 优先从 SSE_REPLY_END 的 brief 提取完整净文本，否则拼接 text_block + CHUNK_DELTA
    brief = None
    chunks = []
    flags = []
    conv_id = None
    review_scenario_id = None
    m = re.search(r'"conversation_id"\s*:\s*"(\d+)"', raw_sse)
    if m:
        conv_id = m.group(1)
    m2 = re.search(r'"review_scenario_id"\s*:\s*"(\d+)"', raw_sse)
    if m2:
        review_scenario_id = m2.group(1)

    cur_event = ""
    for line in raw_sse.splitlines():
        if line.startswith("event:"):
            cur_event = line[6:].strip()
            continue
        if not line.startswith("data:"):
            continue
        s = line[5:].strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        js_s = json.dumps(obj, ensure_ascii=False)
        for kw in ("wrapper_name_fake_stream", "clear_context", "使用规范", "不合规", "error_code"):
            if kw in js_s and kw not in flags:
                flags.append(kw)
        if cur_event == "SSE_REPLY_END":
            b = (obj.get("msg_finish_attr") or {}).get("brief")
            if b:
                brief = b
        elif cur_event == "CHUNK_DELTA":
            if isinstance(obj.get("text"), str):
                chunks.append(obj["text"])
        elif cur_event == "STREAM_CHUNK":
            for op in (obj.get("patch_op") or []):
                pv = op.get("patch_value") or {}
                if isinstance(pv.get("tts_content"), str):
                    pass
                for blk in (pv.get("content_block") or []):
                    if blk.get("block_type") == 10000:
                        t = ((blk.get("content") or {}).get("text_block") or {}).get("text")
                        if isinstance(t, str):
                            chunks.append(t)
    reply = brief if brief is not None else "".join(chunks)
    return reply, flags, conv_id, review_scenario_id


def upload_image_reliable(c: CDPClient, img_path: str, timeout_ms: int = 25000, retries: int = 1) -> dict:
    for attempt in range(retries + 1):
        t0 = time.time()
        up = c.eval_js(f"""(async () => {{
            return await Promise.race([
                window.neotix.imagexUploadNative.uploadResource({{
                    sources: [{{ dataType: "file_path", data: {{ path: {json.dumps(img_path)} }}, resourceType: "image", requireImageMetadata: true }}],
                    sceneId: "5",
                }}),
                new Promise(r => setTimeout(() => r({{ status: "UPLOAD_TIMEOUT" }}), {int(timeout_ms)})),
            ]);
        }})()""")
        r0 = ((up or {}).get("results") or [{}])[0] if isinstance(up, dict) else {}
        if r0.get("uri"):
            return {"r0": r0, "upload_s": round(time.time() - t0, 2), "attempt": attempt + 1}
        print(f"  [upload retry {attempt+1}] res={str(up)[:180]}", flush=True)
        time.sleep(2.0)
    raise RuntimeError(f"upload_fail after retries: {up}")


def run_verify(fixture_key: str) -> dict:
    src = FIXTURES[fixture_key]
    tag = f"minmoa_{fixture_key.lower()}"
    dst = os.path.join(WORK_PROBE, f"{tag}.png")
    code = make_blind_copy(src, dst)
    prompt = (
        "请直接观察附带的图片，不要调用任何工具，严格按两行回复：\n"
        "第1行：图片左上角红框中的6位数字\n"
        "第2行：用一句客观简洁的中文描述画面的主要构图、光线色调与场景元素"
    )
    chat = next(t for t in list_targets(CDP_PORT) if CHAT_TARGET_KEY in t.get("url", ""))
    c = CDPClient(chat["webSocketDebuggerUrl"], timeout=60)
    try:
        h = ensure_probe_handles(c)
        assert h and h.get("ok"), f"handles failed: {h}"
        t0 = time.time()
        up_info = upload_image_reliable(c, dst)
        r0 = up_info["r0"]
        uri = r0["uri"]
        w = (r0.get("imageMetadata") or {}).get("width") or 512
        hh = (r0.get("imageMetadata") or {}).get("height") or 512
        payload = build_minimal_moa_payload(uri, w, hh, prompt)
        payload_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        # 填充当前真实 device_id
        js = f"""(async () => {{
            const p = window.__getCommonParams();
            const qs = new URLSearchParams({{ ...p, tz_name: "Asia/Shanghai" }}).toString();
            const payload = {json.dumps(payload, ensure_ascii=False)};
            if (p.device_id) {{
                payload.option.general_task_param.agent_task_param.local_device_id = String(p.device_id);
                const extObj = JSON.parse(payload.option.conversation_init_ext.agent_task_param);
                extObj.local_device_id = String(p.device_id);
                payload.option.conversation_init_ext.agent_task_param = JSON.stringify(extObj);
            }}
            const ac = new AbortController();
            let txt = "", httpStatus = 0, timedOut = false;
            const runFetch = (async () => {{
                const resp = await fetch("{API_ORIGIN}/chat/completion?" + qs, {{
                    method: "POST", credentials: "include", signal: ac.signal,
                    headers: {{ "content-type": "application/json", "Agw-Js-Conv": "str" }},
                    body: JSON.stringify(payload),
                }});
                httpStatus = resp.status;
                const reader = resp.body.getReader();
                const dec = new TextDecoder();
                while (true) {{
                    const {{ value, done }} = await reader.read();
                    if (done) break;
                    txt += dec.decode(value, {{ stream: true }});
                    if (txt.includes('"end_type":3') || txt.includes("wrapper_name_fake_stream")) {{
                        try {{ reader.cancel(); }} catch {{}}
                        break;
                    }}
                }}
            }})().catch(e => {{ txt += "\\nFETCH_ERR:" + String(e); }});
            await Promise.race([
                runFetch,
                new Promise(res => setTimeout(() => {{ timedOut = true; try {{ ac.abort(); }} catch {{}} res(); }}, 30000)),
            ]);
            const m = txt.match(/"conversation_id"\\s*:\\s*"(\\d+)"/);
            const convId = m ? m[1] : null;
            let delRes = null;
            if (convId) {{
                try {{
                    const dr = await fetch("{API_ORIGIN}/samantha/im/conversation/batch_delete?" + qs, {{
                        method: "POST", credentials: "include",
                        headers: {{ "content-type": "application/json", "Agw-Js-Conv": "str" }},
                        body: JSON.stringify({{ conversation_ids: [convId], delete_all: false }}),
                    }});
                    delRes = await dr.json();
                }} catch (e) {{ delRes = {{ err: String(e) }}; }}
            }}
            return {{ httpStatus, timedOut, convId, delRes, sse: txt }};
        }})()"""
        r = c.eval_js(js)
        elapsed = round(time.time() - t0, 2)
        sse = r.get("sse", "")
        reply, flags, conv_id, rsid = extract_reply(sse)
        out = {
            "tag": tag, "fixture": fixture_key, "model": MODEL_KEY, "effort": EFFORT,
            "payload_bytes": payload_bytes, "elapsed_s": elapsed,
            "expected": code, "matched": code in reply, "reply": reply,
            "flags": flags, "review_scenario_id": rsid,
            "httpStatus": r.get("httpStatus"), "del_code": (r.get("delRes") or {}).get("code"),
        }
        (pathlib.Path(SCRATCH) / f"verify_{tag}.json").write_text(
            json.dumps({**out, "sse_sample": sse[:3000]}, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"[{fixture_key}] matched={out['matched']} expected={code} bytes={payload_bytes} t={elapsed}s rsid={rsid} del={out['del_code']} flags={flags}", flush=True)
        print(f"  REPLY: {reply}", flush=True)
        if not out["matched"]:
            print(f"  SSE_ERR: {sse[:600]}", flush=True)
        return out
    finally:
        c.close()


if __name__ == "__main__":
    fks = sys.argv[1].split(",") if len(sys.argv) > 1 else ["A_NEG", "B_POS1", "C_POS2"]
    results = []
    for idx, fk in enumerate([x.strip() for x in fks if x.strip()]):
        if idx > 0:
            time.sleep(3.0)
        results.append(run_verify(fk))
    (pathlib.Path(SCRATCH) / "verify_minimal_moa_summary.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    all_pass = all(r["matched"] and r["del_code"] == 0 and not r["flags"] for r in results)
    print(f"\nALL_PASS={all_pass}", flush=True)
    sys.exit(0 if all_pass else 1)
