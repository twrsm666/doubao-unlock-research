import json, os, pathlib, sys, time
from paths import SCRATCH, WORK_PROBE, CDP_PORT, CHAT_TARGET_KEY, MODEL_LABEL, MODEL_KEY, API_ORIGIN
from cdp_helper import CDPClient, list_targets, ensure_probe_handles
from blind_stamp import make_blind_copy

def click_at(c, x, y):
    c.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
    c.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})

def run_ui_read_test(src_img: str, tag: str, target_label: str = MODEL_LABEL, target_key: str = MODEL_KEY,
                     code: str = None, already_stamped: bool = False, prompt_text: str = None):
    dst = os.path.join(WORK_PROBE, f"p5_{tag}.png")
    if already_stamped:
        import shutil
        if os.path.abspath(src_img) != os.path.abspath(dst):
            shutil.copyfile(src_img, dst)
        assert code, "already_stamped=True 时必须同时传入 code"
    else:
        code = make_blind_copy(src_img, dst)
    chat = next(t for t in list_targets(CDP_PORT) if CHAT_TARGET_KEY in t.get("url", ""))
    c = CDPClient(chat["webSocketDebuggerUrl"], timeout=60)
    try:
        h = ensure_probe_handles(c)
        assert h and h.get("ok"), f"webpack handle init failed: {h}"
        # Close any open menu, click 新工作任务
        click_at(c, 500, 300)
        time.sleep(0.3)
        click_at(c, 82, 67)
        time.sleep(1.2)
        # Click model selector and pick target_label
        mpos = c.eval_js("""(() => {
            for (const e of document.querySelectorAll("span, div, button")) {
                const r = e.getBoundingClientRect(); const t = (e.innerText||"").trim();
                if (r.y > 150 && r.x > 600 && /^(Kimi|豆包 2|DeepSeek|Qwen|GLM|MiMo|MiniMax|Step)/.test(t) && t.length < 28 && r.height > 8 && r.height < 48)
                    return { x: Math.round(r.x+r.width/2), y: Math.round(r.y+r.height/2), t };
            }
        })()""")
        print("Model btn:", mpos)
        if mpos and target_label not in mpos["t"]:
            click_at(c, mpos["x"], mpos["y"])
            time.sleep(0.7)
            # scroll menu if needed to find target_label
            lpos = c.eval_js(f"""(() => {{
                for (const e of document.querySelectorAll("span, div, li")) {{
                    const t = (e.innerText||"").trim();
                    if (t === {json.dumps(target_label)}) {{
                        e.scrollIntoView({{ block: "center" }});
                        const r = e.getBoundingClientRect();
                        if (r.width > 10 && r.height > 10)
                            return {{ x: Math.round(r.x+r.width/2), y: Math.round(r.y+r.height/2) }};
                    }}
                }}
            }})()""")
            print("Target opt:", lpos)
            if lpos:
                click_at(c, lpos["x"], lpos["y"])
                time.sleep(0.7)
        # Ensure 本地运行 & target_key
        st = c.eval_js(f"""(() => {{
            const ci = window.__sg.Q("chatInputStore").getState();
            const btns = Array.from(document.querySelectorAll("span, div, button")).filter(e => {{
                const r = e.getBoundingClientRect(); const t = (e.innerText||"").trim();
                return r.y > 150 && r.y < 900 && r.x > 250 && (t === "云端运行" || t === "本地运行" || t === {json.dumps(target_label)} || t === "自动" || t === "低");
            }}).map(e => {{ const r = e.getBoundingClientRect(); return {{ t: e.innerText.trim(), x: Math.round(r.x+r.width/2), y: Math.round(r.y+r.height/2) }}; }});
            return {{ model: ci.modelSelectValueV2, effort: ci.reasoningEffortValueV2, btns }};
        }})()""")
        print("Before send:", st["model"], st["effort"], [b["t"] for b in st["btns"]])
        assert st["model"] == target_key, f"Refusing wrong model: got {st['model']} want {target_key}"
        cloud_btn = next((b for b in st["btns"] if b["t"] == "云端运行"), None)
        if cloud_btn:
            click_at(c, cloud_btn["x"], cloud_btn["y"])
            time.sleep(0.6)
            loc = c.eval_js("""(() => {
                for (const e of document.querySelectorAll("div, span, li")) {
                    const r = e.getBoundingClientRect(); const t = (e.innerText||"").trim();
                    if (t.startsWith("本地运行") && r.width > 20 && r.height > 10 && r.height < 80 && r.y < 760)
                        return { x: Math.round(r.x+r.width/2), y: Math.round(r.y+r.height/2), t };
                }
            })()""")
            print("Switch local popup:", loc)
            if loc:
                click_at(c, loc["x"], loc["y"])
                time.sleep(0.8)
        # Type prompt and press Enter
        prompt = prompt_text or f"直接用Read工具读取图片 {dst} ，然后只回复图片左上角红框里的6位数字，不要运行其他命令，不要解释。"
        c.eval_js(f"""(() => {{
            const ed = document.querySelector(".ProseMirror");
            ed.focus();
            document.execCommand("selectAll", false);
            document.execCommand("insertText", false, {json.dumps(prompt)});
        }})()""")
        time.sleep(0.4)
        c.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})
        c.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})

        # Poll chatId & bot reply up to 36s
        conv_id, bot_data = None, None
        for i in range(18):
            time.sleep(2.0)
            snap = c.eval_js("""(() => {
                const cv = window.__sg.Q("chatViewCoreStore").getState().currentChatViewConfig;
                const cid = cv?.chatId;
                const req = window.__probeReq;
                let msgs = [];
                for (const id of Object.keys(req.c || {})) {
                    try {
                        const ex = req.c[id]?.exports;
                        if (ex?.useMessageStore?.getState) {
                            const st = ex.useMessageStore.getState();
                            const cmap = st.messageMap?.[cid] || {};
                            msgs = Object.values(cmap);
                            break;
                        }
                    } catch {}
                }
                const bots = msgs.filter(m => m?.user_type === 2);
                const done = bots.some(m => m?.ext?.is_finish === "1" || m?.status === 2 || m?.status === 5 || m?.local_info?.finish_reply || m?.local_info?.finish_async_reply);
                return { cid, done, msgCount: msgs.length, bots };
            })()""")
            conv_id = snap.get("cid")
            bot_data = snap.get("bots")
            blob = json.dumps(bot_data, ensure_ascii=False)
            if snap.get("done") or (code in blob) or ("使用规范" in blob) or ("不合规" in blob):
                if i >= 1:
                    break
        # Save & safely navigate away before deleting test conv (avoid 712017004 on active conv)
        outp = pathlib.Path(SCRATCH) / f"exp5_{tag}.json"
        outp.write_text(json.dumps({"tag": tag, "expected": code, "conv_id": conv_id, "bots": bot_data}, ensure_ascii=False, indent=2), encoding="utf-8")
        click_at(c, 82, 67)
        time.sleep(0.8)
        del_code = None
        if conv_id and str(conv_id).isdigit():
            del_res = c.eval_js(f"""(async () => {{
                const qs = new URLSearchParams(window.__getCommonParams()).toString();
                const r = await fetch("{API_ORIGIN}/samantha/im/conversation/batch_delete?" + qs, {{
                    method: "POST", credentials: "include",
                    headers: {{ "content-type": "application/json", "Agw-Js-Conv": "str" }},
                    body: JSON.stringify({{ conversation_ids: [{json.dumps(conv_id)}], delete_all: false }}),
                }});
                return await r.json();
            }})()""")
            del_code = (del_res or {}).get("code")
        # Audit tool blocks to distinguish genuine single-Read pass from shell-crop cheat
        read_paths = []
        shell_ops = []
        for b in (bot_data or []):
            for blk in (b.get("content_blocks_v2") or []):
                fob = (blk.get("content") or {}).get("file_operation_block") or {}
                ft = fob.get("file_type") or ""
                if ft == "shell":
                    shell_ops.append((fob.get("display_content") or {}).get("operation", "")[:120])
                elif fob.get("path"):
                    read_paths.append(fob.get("path"))
        blob = json.dumps(bot_data, ensure_ascii=False)
        done_flag = bool((bot_data or [{}]) and any(m.get("ext", {}).get("is_finish") == "1" or m.get("status") in (2, 5) or m.get("local_info", {}).get("finish_reply") for m in bot_data))
        matched = code in blob
        direct_pass = bool(matched and len(shell_ops) == 0 and len(read_paths) == 1 and os.path.basename(src_img if already_stamped else dst).lower() in os.path.basename(read_paths[0]).lower())
        print(f"RESULT [{tag}] expected={code} matched={matched} direct_pass={direct_pass} reads={len(read_paths)} shells={len(shell_ops)} done={done_flag} del={del_code} model={st['model']}", flush=True)
        for b in (bot_data or []):
            for blk in (b.get("content_blocks_v2") or []):
                bt = blk.get("block_type")
                cnt = blk.get("content") or {}
                print(f"  blk bt={bt} {json.dumps(cnt, ensure_ascii=False)[:220]}", flush=True)
        tts = [(b.get("tts_content") or "") for b in (bot_data or [])]
        return {
            "tag": tag, "expected": code, "matched": matched, "direct_pass": direct_pass,
            "read_paths": read_paths, "shell_count": len(shell_ops),
            "done": done_flag, "del_code": del_code, "model": st["model"], "tts": tts,
        }
    finally:
        c.close()

if __name__ == "__main__":
    lbl = sys.argv[3] if len(sys.argv) > 3 else MODEL_LABEL
    key = sys.argv[4] if len(sys.argv) > 4 else MODEL_KEY
    run_ui_read_test(sys.argv[1], sys.argv[2], lbl, key)
