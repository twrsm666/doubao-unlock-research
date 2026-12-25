"""优先级 3 通道探针：MOA 模式 (agent_mode:1) 下的 attach 附件通道实测。

步骤：
1. 在 chat 页面启用 CDP Fetch.enable 拦截 */chat/completion*，由 UI 触发一次本地 MOA 发送，
   捕获完整官方请求体模板（含合法 sandbox_id / client_env_id / general_task_param），
   然后立即 Abort 该探测请求并关闭拦截器（不产生云端会话、零推理消耗）。
2. 基于捕获的 MOA 模板，分别对 A_NEG / B_POS1 / C_POS2 构造：
   - attach_type1: block_type=10052, type=1 (AttachmentTypeImage), sceneId="5"
   - attach_type2: block_type=10052, type=2 (AttachmentTypeFile),  sceneId="144"
   直发 /chat/completion（强制 model_item_key=seed-lite-7b, reasoning_effort=3），
   全量读取 SSE 响应并立即 batch_delete 清理会话。
"""
import argparse
import base64
import json
import os
import pathlib
import re
import sys
import threading
import time

from paths import (
    SCRATCH, WORK_PROBE, FIXTURES, CDP_PORT, CHAT_TARGET_KEY,
    MODEL_LABEL, MODEL_KEY, EFFORT, API_ORIGIN,
)
from cdp_helper import CDPClient, list_targets, ensure_probe_handles
from blind_stamp import make_blind_copy
from exp5_local_read_native import click_at


def extract_sse_text_and_meta(raw_sse: str):
    texts, flags, conv_id = [], [], None
    m = re.search(r'"conversation_id"\s*:\s*"(\d+)"', raw_sse)
    if m:
        conv_id = m.group(1)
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
        js_s = json.dumps(obj, ensure_ascii=False)
        for tm in re.finditer(r'"text"\s*:\s*"((?:[^"\\]|\\.)*)"', js_s):
            try:
                val = json.loads('"' + tm.group(1) + '"')
            except Exception:
                continue
            if val and "只回复图片左上角" not in val:
                texts.append(val)
        for kw in ("wrapper_name_fake_stream", "clear_context", "使用规范", "不合规", "无法读取", "error_code", "710025003", "710025004"):
            if kw in js_s and kw not in flags:
                flags.append(kw)
    return "".join(texts), flags, conv_id


def capture_moa_template() -> dict:
    """用 Fetch.enable 拦截一次真实 UI MOA /chat/completion 请求，拿完模板即 Abort。"""
    chat = next(t for t in list_targets(CDP_PORT) if CHAT_TARGET_KEY in t.get("url", ""))
    c_fetch = CDPClient(chat["webSocketDebuggerUrl"], timeout=1.0)
    c_ui = CDPClient(chat["webSocketDebuggerUrl"], timeout=30.0)
    captured = {}
    stop_ev = threading.Event()

    def _listen():
        try:
            c_fetch.call("Fetch.enable", {
                "patterns": [{"urlPattern": "*/chat/completion*", "requestStage": "Request"}]
            })
            captured["enabled"] = True
            while not stop_ev.is_set():
                try:
                    raw = c_fetch._recv_frame()
                except TimeoutError:
                    continue
                except Exception as e:
                    captured["err"] = str(e)
                    break
                msg = json.loads(raw)
                if msg.get("method") == "Fetch.requestPaused":
                    p = msg.get("params") or {}
                    req_id = p["requestId"]
                    req = p.get("request") or {}
                    captured["url"] = req.get("url")
                    captured["headers"] = req.get("headers") or {}
                    captured["postData"] = req.get("postData") or ""
                    # 立即 Abort，不真发给云端
                    c_fetch.call("Fetch.failRequest", {"requestId": req_id, "errorReason": "Aborted"})
                    captured["done"] = True
                    break
        finally:
            try:
                c_fetch.call("Fetch.disable")
            except Exception:
                pass
            c_fetch.close()

    try:
        h = ensure_probe_handles(c_ui)
        assert h and h.get("ok"), f"handles failed: {h}"
        click_at(c_ui, 500, 300); time.sleep(0.3)
        click_at(c_ui, 82, 67); time.sleep(1.2)
        # Ensure seed-lite-7b & 本地运行
        mpos = c_ui.eval_js("""(() => {
            for (const e of document.querySelectorAll("span, div, button")) {
                const r = e.getBoundingClientRect(); const t = (e.innerText||"").trim();
                if (r.y > 150 && r.x > 600 && /^(Kimi|豆包 2|DeepSeek|Qwen|GLM|MiMo|MiniMax|Step)/.test(t) && t.length < 28 && r.height > 8 && r.height < 48)
                    return { x: Math.round(r.x+r.width/2), y: Math.round(r.y+r.height/2), t };
            }
        })()""")
        if mpos and MODEL_LABEL not in mpos["t"]:
            click_at(c_ui, mpos["x"], mpos["y"]); time.sleep(0.7)
            lpos = c_ui.eval_js(f"""(() => {{
                for (const e of document.querySelectorAll("span, div, li")) {{
                    if ((e.innerText||"").trim() === {json.dumps(MODEL_LABEL)}) {{
                        e.scrollIntoView({{ block: "center" }});
                        const r = e.getBoundingClientRect();
                        if (r.width > 10 && r.height > 10)
                            return {{ x: Math.round(r.x+r.width/2), y: Math.round(r.y+r.height/2) }};
                    }}
                }}
            }})()""")
            if lpos:
                click_at(c_ui, lpos["x"], lpos["y"]); time.sleep(0.7)
        st = c_ui.eval_js("""(() => {
            const ci = window.__sg.Q("chatInputStore").getState();
            const btns = Array.from(document.querySelectorAll("span, div, button")).filter(e => {
                const r = e.getBoundingClientRect(); const t = (e.innerText||"").trim();
                return r.y > 150 && r.y < 900 && r.x > 250 && (t === "云端运行" || t === "本地运行");
            }).map(e => { const r = e.getBoundingClientRect(); return { t: e.innerText.trim(), x: Math.round(r.x+r.width/2), y: Math.round(r.y+r.height/2) }; });
            return { model: ci.modelSelectValueV2, btns };
        })()""")
        assert st["model"] == MODEL_KEY, f"Wrong model: {st['model']}"
        cloud_btn = next((b for b in st["btns"] if b["t"] == "云端运行"), None)
        if cloud_btn:
            click_at(c_ui, cloud_btn["x"], cloud_btn["y"]); time.sleep(0.6)
            loc = c_ui.eval_js("""(() => {
                for (const e of document.querySelectorAll("div, span, li")) {
                    const r = e.getBoundingClientRect(); const t = (e.innerText||"").trim();
                    if (t.startsWith("本地运行") && r.width > 20 && r.height > 10 && r.height < 80 && r.y < 760)
                        return { x: Math.round(r.x+r.width/2), y: Math.round(r.y+r.height/2) };
                }
            })()""")
            if loc:
                click_at(c_ui, loc["x"], loc["y"]); time.sleep(0.8)

        th = threading.Thread(target=_listen, daemon=True)
        th.start()
        for _ in range(20):
            if captured.get("enabled"):
                break
            time.sleep(0.1)
        assert captured.get("enabled"), "Fetch.enable failed"

        c_ui.eval_js("""(() => {
            const ed = document.querySelector(".ProseMirror");
            ed.focus();
            document.execCommand("selectAll", false);
            document.execCommand("insertText", false, "TEMPLATE_CAPTURE_PROBE");
        })()""")
        time.sleep(0.3)
        c_ui.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})
        c_ui.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})

        for _ in range(100):
            if captured.get("done") or captured.get("err"):
                break
            time.sleep(0.1)
        stop_ev.set()
        th.join(timeout=3.0)
        # 切新任务清掉本地草稿
        click_at(c_ui, 82, 67); time.sleep(0.8)
    finally:
        stop_ev.set()
        c_ui.close()

    assert captured.get("done") and captured.get("postData"), f"capture failed: {captured}"
    tpl = {
        "url": captured["url"],
        "body": json.loads(captured["postData"]),
    }
    (pathlib.Path(SCRATCH) / "exp8_moa_template.json").write_text(json.dumps(tpl, ensure_ascii=False, indent=2), encoding="utf-8")
    print("CAPTURED MOA TEMPLATE:", tpl["url"][:100], "agent_mode=", (tpl["body"].get("option") or {}).get("agent_mode"), flush=True)
    return tpl


def run_moa_attach_probe(tpl: dict, fixture_key: str, attach_mode: str = "type1_image") -> dict:
    src = FIXTURES[fixture_key]
    tag = f"moa_{fixture_key.lower()}_{attach_mode}"
    dst = os.path.join(WORK_PROBE, f"{tag}.png")
    code = make_blind_copy(src, dst)

    chat = next(t for t in list_targets(CDP_PORT) if CHAT_TARGET_KEY in t.get("url", ""))
    c = CDPClient(chat["webSocketDebuggerUrl"], timeout=60)
    try:
        h = ensure_probe_handles(c)
        assert h and h.get("ok"), f"handles failed: {h}"

        # 深拷贝模板并刷新所有幂等键（unique_key / local_message_id / thread_local_message_id / local_conversation_id）
        body = json.loads(json.dumps(tpl["body"]))
        if "client_meta" in body:
            body["client_meta"]["local_conversation_id"] = f"local_{int(time.time()*1000)}_{os.getpid()}"
            body["client_meta"]["conversation_id"] = ""
            body["client_meta"]["last_section_id"] = ""
            body["client_meta"]["last_message_index"] = None
        opt = body.setdefault("option", {})
        opt["create_time_ms"] = int(time.time() * 1000)
        opt["need_create_conversation"] = True
        opt["model_config"] = {"model_item_key": MODEL_KEY, "model_extra_params": {}, "reasoning_effort": EFFORT}
        if isinstance(opt.get("conversation_init_ext"), dict):
            opt["conversation_init_ext"]["model_item_key"] = MODEL_KEY
            opt["conversation_init_ext"]["reasoning_effort"] = str(EFFORT)
        if isinstance(opt.get("aggregate_params"), dict):
            opt["aggregate_params"]["model_item_key"] = MODEL_KEY
            opt["aggregate_params"]["reasoning_effort"] = str(EFFORT)

        res_type = "image" if attach_mode == "type1_image" else "file"
        scene_id = "5" if attach_mode == "type1_image" else "144"

        # Step 1: uploadResource 独立执行并打印耗时（带 12s 超时保护）
        t0 = time.time()
        print("  [step0 ping]", c.eval_js("1+1"), flush=True)
        up = c.eval_js(f"""(async () => {{
            return await Promise.race([
                window.neotix.imagexUploadNative.uploadResource({{
                    sources: [{{ dataType: "file_path", data: {{ path: {json.dumps(dst)} }}, resourceType: {json.dumps(res_type)}, requireImageMetadata: {json.dumps(res_type == "image")} }}],
                    sceneId: {json.dumps(scene_id)},
                }}),
                new Promise(r => setTimeout(() => r({{ status: "UPLOAD_TIMEOUT" }}), 12000)),
            ]);
        }})()""")
        print(f"  [step1 upload] {time.time()-t0:.2f}s res={str(up)[:200]}", flush=True)
        r0 = ((up or {}).get("results") or [{}])[0]
        assert r0.get("uri"), f"upload_fail: {up}"
        uri = r0["uri"]
        w = (r0.get("imageMetadata") or {}).get("width") or 512
        h = (r0.get("imageMetadata") or {}).get("height") or 512
        sz = r0.get("sizeBytes") or 0

        # Step 2: fetch /chat/completion（Promise.race 强硬 25s 超时，绝不挂死）
        t1 = time.time()
        js = f"""(async () => {{
            const uri = {json.dumps(uri)};
            const w = {int(w)}, h = {int(h)}, sz = {int(sz)};
            const payload = {json.dumps(body, ensure_ascii=False)};
            const lmid = crypto.randomUUID();
            payload.option.unique_key = crypto.randomUUID();
            if (payload.option.general_task_param) {{
                payload.option.general_task_param.thread_local_message_id = [lmid];
            }}
            const attItem = {json.dumps(attach_mode)} === "type1_image" ? {{
                type: 1,
                identifier: crypto.randomUUID(),
                image: {{ uri, image_ori: {{ width: w, height: h, format: "png" }}, name: "img.png" }},
                review_state: 1, parse_state: 1, upload_status: 1, progress: 100,
            }} : {{
                type: 2,
                identifier: crypto.randomUUID(),
                file: {{ key: uri, file_name: "img.png", file_type: 1, size: sz }},
                review_state: 1, parse_state: 1, upload_status: 1, progress: 100,
            }};
            payload.messages = [{{
                local_message_id: lmid,
                message_status: 0,
                content_block: [
                    {{
                        block_type: 10052, block_id: crypto.randomUUID(), parent_id: "",
                        meta_info: [], extra_info: {{}}, append_fields: [],
                        content: {{ attachment_block: {{ attachments: [attItem] }} }}
                    }},
                    {{
                        block_type: 10000, block_id: crypto.randomUUID(), parent_id: "",
                        meta_info: [], extra_info: {{}}, append_fields: [],
                        content: {{ text_block: {{ text: "只回复图片左上角红框中的6位数字，不要运行任何工具或命令，不要其他任何字。" }} }}
                    }}
                ]
            }}];
            const p = window.__getCommonParams();
            const qs = new URLSearchParams({{ ...p, tz_name: "Asia/Shanghai" }}).toString();
            const ac = new AbortController();
            let txt = "", httpStatus = 0, timedOut = false;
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
                        txt += dec.decode(value, {{ stream: true }});
                        if (txt.includes('"end_type":3') || txt.includes("wrapper_name_fake_stream")) {{
                            try {{ reader.cancel(); }} catch {{}}
                            break;
                        }}
                    }}
                }} else {{
                    txt = await resp.text();
                }}
            }})().catch(e => {{ txt += "\\nFETCH_ERR:" + String(e); }});
            await Promise.race([
                runFetch,
                new Promise(res => setTimeout(() => {{ timedOut = true; try {{ ac.abort(); }} catch {{}} res(); }}, 25000)),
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
            return {{ httpStatus, timedOut, uri, convId, delRes, sse: txt }};
        }})()"""
        r = c.eval_js(js)
        print(f"  [step2 fetch] {time.time()-t1:.2f}s http={r.get('httpStatus')} timedOut={r.get('timedOut')} sse_len={len(r.get('sse',''))}", flush=True)
        sse = r.get("sse", "")
        text, flags, conv_id = extract_sse_text_and_meta(sse)
        out = {
            "tag": tag, "fixture": fixture_key, "attach_mode": attach_mode,
            "expected": code, "matched": code in text, "reply_text": text[:300],
            "flags": flags, "httpStatus": r.get("httpStatus"),
            "convId": r.get("convId") or conv_id,
            "del_code": (r.get("delRes") or {}).get("code"),
            "sse_len": len(sse),
        }
        (pathlib.Path(SCRATCH) / f"exp8_{tag}.json").write_text(
            json.dumps({**out, "sse_head": sse[:4000], "sse_tail": sse[-4000:]}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"RESULT [{tag}] expected={code} matched={out['matched']} flags={flags} del={out['del_code']} reply={out['reply_text'][:80]!r}", flush=True)
        return out
    finally:
        c.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixtures", default="A_NEG,B_POS1,C_POS2")
    ap.add_argument("--modes", default="type1_image,type2_file")
    ap.add_argument("--reuse-template", action="store_true")
    args = ap.parse_args()
    tpl_path = pathlib.Path(SCRATCH) / "exp8_moa_template.json"
    if args.reuse_template and tpl_path.is_file():
        tpl = json.loads(tpl_path.read_text(encoding="utf-8"))
        print("REUSED MOA TEMPLATE:", tpl_path.name, flush=True)
    else:
        tpl = capture_moa_template()
    results = []
    for fk in [x.strip() for x in args.fixtures.split(",") if x.strip()]:
        for am in [x.strip() for x in args.modes.split(",") if x.strip()]:
            results.append(run_moa_attach_probe(tpl, fk, am))
    (pathlib.Path(SCRATCH) / "exp8_summary.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== EXP8 SUMMARY ===", flush=True)
    for r in results:
        print(f"{r['fixture']:6s} {r['attach_mode']:12s} matched={str(r['matched']):5s} flags={r['flags']} reply={r['reply_text'][:60]!r}", flush=True)
