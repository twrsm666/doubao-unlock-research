import json, pathlib, re, sys
from paths import SCRATCH, FIXTURES, CDP_PORT, CHAT_TARGET_KEY, BOT_ID, API_ORIGIN
from cdp_helper import CDPClient, list_targets, ensure_probe_handles
from blind_stamp import make_blind_copy

def extract_sse_summary(raw_sse: str):
    texts, errs, models = [], [], []
    for line in raw_sse.splitlines():
        if not line.startswith("data:"):
            continue
        s = line[5:].strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except Exception:
            continue
        # collect text deltas & errors & model_config
        js_s = json.dumps(obj, ensure_ascii=False)
        for m in re.finditer(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)"', js_s):
            val = json.loads('"' + m.group(1) + '"')
            if val and not val.startswith("只回复图片左上角"):
                texts.append(val)
        if any(k in js_s for k in ("error_code", "IMAGE_SAFETY", "NotCompliant", "710025003", "710025004", "4016", "risk", "不合规", "撤回", "无法回答")):
            errs.append(js_s[:400])
        for m in re.finditer(r'"model_item_key"\s*:\s*"([^"]+)"', js_s):
            models.append(m.group(1))
    return "".join(texts), errs, sorted(set(models))

def run_probe(img_path: str, tag: str, model_key: str = "seed-lite-7b", reasoning_effort: int = 3, conv_mode: int = 2, do_prehandle: bool = False):
    dst = f"{SCRATCH}\\tmp_probe_{tag}.png"
    code = make_blind_copy(img_path, dst)
    chat = next(t for t in list_targets(CDP_PORT) if CHAT_TARGET_KEY in t.get("url", ""))
    c = CDPClient(chat["webSocketDebuggerUrl"], timeout=60)
    try:
        h = ensure_probe_handles(c)
        assert h and h.get("ok"), f"webpack handle init failed: {h}"
        BOT_ID_JS = json.dumps(BOT_ID)
        js = f"""(async () => {{
            const req = window.__probeReq;
            const up = await window.neotix.imagexUploadNative.uploadResource({{
                sources: [{{ dataType: "file_path", data: {{ path: {json.dumps(dst)} }}, resourceType: "image", requireImageMetadata: true }}],
                sceneId: "5",
            }});
            const r0 = up?.results?.[0];
            if (!r0?.uri) return {{ stage: "upload_fail", up }};
            const uri = r0.uri;
            const w = r0.imageMetadata?.width || 512, h = r0.imageMetadata?.height || 512;
            const lcid = "local_" + Date.now() + Math.floor(Math.random()*1000);
            const lmid = crypto.randomUUID();
            const p = window.__getCommonParams();
            const qs = new URLSearchParams({{ ...p, tz_name: "Asia/Shanghai" }}).toString();
            const payload = {{
                client_meta: {{ local_conversation_id: lcid, conversation_id: "", bot_id: {BOT_ID_JS}, last_section_id: "", last_message_index: 0, local_permissions: [] }},
                messages: [{{
                    local_message_id: lmid, message_status: 0,
                    content_block: [
                        {{ block_type: 10052, block_id: crypto.randomUUID(), parent_id: "", meta_info: [], extra_info: {{}}, append_fields: [], content: {{
                            attachment_block: {{ attachments: [{{
                                type: 1, identifier: crypto.randomUUID(),
                                image: {{ uri, image_ori: {{ width: w, height: h, format: "png" }}, name: "img.png" }},
                                review_state: 1, parse_state: 1, upload_status: 1, progress: 100
                            }}] }}
                        }} }},
                        {{ block_type: 10000, block_id: crypto.randomUUID(), parent_id: "", meta_info: [], extra_info: {{}}, append_fields: [], content: {{
                            text_block: {{ text: "只回复图片左上角红框中的6位数字，不要其他任何字。" }}
                        }} }}
                    ]
                }}],
                option: {{
                    send_message_scene: "", create_time_ms: Date.now(), is_audio: false, answer_with_suggest: false,
                    agent_mode: 0, tts_switch: false, need_deep_think: 0, need_create_conversation: true,
                    scene_type: 0, start_seq: 0, sse_recv_event_options: {{ support_chunk_delta: true }},
                    conversation_mode: {conv_mode},
                    model_config: {{ model_item_key: {json.dumps(model_key)}, model_extra_params: {{}}, reasoning_effort: {reasoning_effort} }},
                    aggregate_params: {{ conversation_mode: String({conv_mode}), mode_id: "3", model_item_key: {json.dumps(model_key)}, reasoning_effort: String({reasoning_effort}) }},
                }},
            }};
            const resp = await fetch("{API_ORIGIN}/chat/completion?" + qs, {{
                method: "POST", credentials: "include",
                headers: {{ "content-type": "application/json", "Agw-Js-Conv": "str" }},
                body: JSON.stringify(payload),
            }});
            const txt = await resp.text();
            const m = txt.match(/"conversation_id"\\s*:\\s*"(\\d+)"/);
            const convId = m ? m[1] : null;
            let delRes = null;
            if (convId) {{
                const dr = await fetch("{API_ORIGIN}/samantha/im/conversation/batch_delete?" + qs, {{
                    method: "POST", credentials: "include",
                    headers: {{ "content-type": "application/json", "Agw-Js-Conv": "str" }},
                    body: JSON.stringify({{ conversation_ids: [convId], delete_all: false }}),
                }});
                delRes = await dr.json();
            }}
            return {{ httpStatus: resp.status, uri, convId, delRes, sse: txt }};
        }})()"""
        res = c.eval_js(js)
        text, errs, models = extract_sse_summary(res.get("sse", ""))
        out = {
            "tag": tag, "model_req": model_key, "models_seen": models, "conv_mode": conv_mode,
            "expected": code, "reply_text": text, "matched": (code in text),
            "httpStatus": res.get("httpStatus"), "uri": res.get("uri"),
            "convId": res.get("convId"), "del_code": (res.get("delRes") or {}).get("code"),
            "sse_len": len(res.get("sse", "")), "errs": errs[:8],
        }
        (pathlib.Path(SCRATCH) / f"probe_full_{tag}.json").write_text(json.dumps({**out, "sse_sample": res.get("sse","")[:5000]}, ensure_ascii=False, indent=2), encoding="utf-8")
        return out
    finally:
        c.close()

if __name__ == "__main__":
    # 默认跑三张夹具；也可单独运行单样本 probe：python exp2_matrix_attach.py <img> <tag>
    import sys
    if len(sys.argv) >= 3:
        r = run_probe(sys.argv[1], sys.argv[2])
        print(json.dumps({k: v for k, v in r.items() if k != "sse_sample"}, ensure_ascii=False))
    else:
        for tag, key in (("a01_neg", "A_NEG"), ("b01_pos1", "B_POS1"), ("krea_pos2", "C_POS2")):
            r = run_probe(FIXTURES[key], tag)
            print(f"[{tag}] expected={r['expected']} reply={r['reply_text']!r} matched={r['matched']} http={r['httpStatus']} del={r['del_code']}")
