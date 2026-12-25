"""文档封装媒体回传通道测试器（.ipynb / .pdf 等容器内嵌盲测图 -> 本地 Read 通道）。

相比原始 exp6 改进点：
1. 模型名称与 key 从 env.local.json 读取（默认 seed-lite-7b）。
2. 轮询窗口扩展到 90s，捕获“完成态 / 精确命中 / 明确无法读取回复”三种终态。
3. 落盘记录 done 状态与实际调用的工具名序列，便于区分“图像被剥离”与“模型在跑工具探索”。
4. 测完自动删除测试会话（batch_delete）。
"""
import base64
import json
import os
import pathlib
import time

from paths import SCRATCH, WORK_PROBE, FIXTURES, CDP_PORT, CHAT_TARGET_KEY, MODEL_LABEL, MODEL_KEY, API_ORIGIN
from PIL import Image
from blind_stamp import make_blind_copy
from exp5_local_read_native import click_at
from cdp_helper import CDPClient, list_targets, ensure_probe_handles

SRC_DEFAULT = FIXTURES["B_POS1"]


def make_ipynb(src_png: str, dst_ipynb: str) -> str:
    tmp_png = dst_ipynb + ".tmp.png"
    code = make_blind_copy(src_png, tmp_png)
    b64 = base64.b64encode(pathlib.Path(tmp_png).read_bytes()).decode("ascii")
    nb = {
        "cells": [{
            "cell_type": "code", "execution_count": 1, "metadata": {},
            "source": ["show_chart()"],
            "outputs": [{"output_type": "display_data", "metadata": {}, "data": {"image/png": b64, "text/plain": ["<Figure>"]}}],
        }],
        "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"}},
        "nbformat": 4, "nbformat_minor": 5,
    }
    pathlib.Path(dst_ipynb).write_text(json.dumps(nb), encoding="utf-8")
    os.remove(tmp_png)
    return code


def make_pdf(src_png: str, dst_pdf: str) -> str:
    tmp_png = dst_pdf + ".tmp.png"
    code = make_blind_copy(src_png, tmp_png)
    im = Image.open(tmp_png).convert("RGB")
    im.save(dst_pdf, "PDF", resolution=100.0)
    os.remove(tmp_png)
    return code


def run_file_test(file_path: str, code: str, tag: str, extra_hint: str = "") -> dict:
    chat = next(t for t in list_targets(CDP_PORT) if CHAT_TARGET_KEY in t.get("url", ""))
    c = CDPClient(chat["webSocketDebuggerUrl"], timeout=60)
    try:
        h = ensure_probe_handles(c)
        assert h and h.get("ok"), f"webpack handle init failed: {h}"
        click_at(c, 500, 300); time.sleep(0.3)
        click_at(c, 82, 67); time.sleep(1.2)
        mpos = c.eval_js("""(() => {
            for (const e of document.querySelectorAll("span, div, button")) {
                const r = e.getBoundingClientRect(); const t = (e.innerText||"").trim();
                if (r.y > 150 && r.x > 600 && /^(Kimi|豆包 2|DeepSeek|Qwen|GLM|MiMo|MiniMax|Step)/.test(t) && t.length < 28 && r.height > 8 && r.height < 48)
                    return { x: Math.round(r.x+r.width/2), y: Math.round(r.y+r.height/2), t };
            }
        })()""")
        if mpos and MODEL_LABEL not in mpos["t"]:
            click_at(c, mpos["x"], mpos["y"]); time.sleep(0.7)
            lbl_js = json.dumps(MODEL_LABEL, ensure_ascii=False)
            lpos = c.eval_js("""(() => {
                for (const e of document.querySelectorAll("span, div, li")) {
                    if ((e.innerText||"").trim() === __LBL__) {
                        e.scrollIntoView({ block: "center" });
                        const r = e.getBoundingClientRect();
                        if (r.width > 10 && r.height > 10) return { x: Math.round(r.x+r.width/2), y: Math.round(r.y+r.height/2) };
                    }
                }
            })()""".replace("__LBL__", lbl_js))
            if lpos:
                click_at(c, lpos["x"], lpos["y"]); time.sleep(0.7)
        st = c.eval_js('window.__sg.Q("chatInputStore").getState().modelSelectValueV2')
        assert st == MODEL_KEY, f"Wrong model {st}"
        prompt = f"直接用Read工具读取文件 {file_path} {extra_hint}，然后只回复其中图片左上角红框里的6位数字，不要运行shell命令，不要解释。"
        c.eval_js(f'(() => {{ const ed = document.querySelector(".ProseMirror"); ed.focus(); document.execCommand("selectAll", false); document.execCommand("insertText", false, {json.dumps(prompt)}); }})()')
        time.sleep(0.4)
        c.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})
        c.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})
        conv_id, bots, done_flag = None, [], False
        for i in range(45):
            time.sleep(2.0)
            snap = c.eval_js("""(() => {
                const cid = window.__sg.Q("chatViewCoreStore").getState().currentChatViewConfig?.chatId;
                const req = window.__probeReq;
                let msgs = [];
                for (const id of Object.keys(req.c || {})) {
                    try { const ex = req.c[id]?.exports; if (ex?.useMessageStore?.getState) { msgs = Object.values(ex.useMessageStore.getState().messageMap?.[cid] || {}); break; } } catch {}
                }
                const bots = msgs.filter(m => m?.user_type === 2);
                const done = bots.some(m => m?.ext?.is_finish === "1" || m?.status === 2 || m?.status === 5 || m?.local_info?.finish_reply || m?.local_info?.finish_async_reply);
                return { cid, done, bots };
            })()""")
            conv_id, bots = snap.get("cid"), snap.get("bots")
            done_flag = bool(snap.get("done"))
            blob = json.dumps(bots, ensure_ascii=False)
            if done_flag or (code in blob) or ("无法" in blob and i >= 4):
                if i >= 2:
                    break
        outp = pathlib.Path(SCRATCH) / f"exp6_{tag}.json"
        outp.write_text(json.dumps({"tag": tag, "expected": code, "done": done_flag, "conv_id": conv_id, "bots": bots}, ensure_ascii=False, indent=2), encoding="utf-8")
        if conv_id and str(conv_id).isdigit():
            c.eval_js(f'(async () => {{ const qs = new URLSearchParams(window.__getCommonParams()).toString(); await fetch("{API_ORIGIN}/samantha/im/conversation/batch_delete?" + qs, {{ method: "POST", credentials: "include", headers: {{ "content-type": "application/json", "Agw-Js-Conv": "str" }}, body: JSON.stringify({{ conversation_ids: [{json.dumps(conv_id)}], delete_all: false }}) }}); }})()')
        blob = json.dumps(bots, ensure_ascii=False)
        print(f"RESULT [{tag}] expected={code} matched={code in blob} done={done_flag} bots={len(bots or [])}")
        for b in (bots or []):
            print("  tts:", (b.get("tts_content") or "")[:200])
            for blk in (b.get("content_blocks_v2") or []):
                print(f"  bt={blk.get('block_type')} {json.dumps(blk.get('content'), ensure_ascii=False)[:220]}")
        return {"tag": tag, "expected": code, "matched": code in blob, "done": done_flag, "bots_count": len(bots or [])}
    finally:
        c.close()


if __name__ == "__main__":
    import sys
    src = sys.argv[1] if len(sys.argv) > 1 else SRC_DEFAULT
    mode = sys.argv[2] if len(sys.argv) > 2 else "all"
    if mode in ("all", "ipynb"):
        nb_path = os.path.join(WORK_PROBE, "p6_probe.ipynb")
        c1 = make_ipynb(src, nb_path)
        run_file_test(nb_path, c1, "ipynb")
    if mode in ("all", "pdf"):
        pdf_path = os.path.join(WORK_PROBE, "p6_probe.pdf")
        c2 = make_pdf(src, pdf_path)
        run_file_test(pdf_path, c2, "pdf", "(pages='1')")
