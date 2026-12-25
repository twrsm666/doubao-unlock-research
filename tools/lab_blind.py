"""原生 Read 盲测实验台（供 MM-AutoRead 交接项目使用）。

只通过客户端官方 UI 发一句自然语言指令，让模型自己调用原生 Read 读临时盲测副本：
  - 不手动点桥接按钮、不手动塞附件、不让外部小模型转述。
  - 严格防作弊审计：检测 Shell/脚本裁切左上角、非目标文件 Read 等假阳性。
  - 可选命中后同会话追问画面语义（--semantic-check，默认开启，仅 matched 时触发），验证非仅裁出红框。
  - 自动读取前端遥测日志中本次测试产生的 mm_bridge 追踪行与 V2 scene 上报码，验证补丁是否真实生效。
  - 受保护会话（env.local.json 的 protected_conversation_ids）硬隔离：绝不向其中发送测试或删除。
  - 风控熔断：一旦检测到 710022004 / shark_admin / verify 人机验证迹象，立即停止整个剩余测试队列。
  - 批量清理：默认一轮测试结束后先切离活跃测试会话，再一次性 batch_delete 所有测试会话（减少秒建秒删风控）。

示例（先用 read_bridge_patch.py 打好模式补丁并重启客户端后执行）：
  python tools/lab_blind.py --fixtures B_POS1
  python tools/lab_blind.py --fixtures B_POS1,C_POS2 --model seed-lite-7b --interval 22
  python tools/lab_blind.py --fixtures B_POS1 --model person-mimo-v2-6-flash
  python tools/lab_blind.py --cleanup-pending
  python tools/lab_blind.py --selftest
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
import time

from paths import (
    API_ORIGIN, CDP_PORT, CFG, CHAT_TARGET_KEY, EFFORT, FIXTURES, FRONTEND_LOG,
    MODEL_KEY, MODEL_LABEL, PROTECTED_CONV_IDS, SCRATCH, WORK_PROBE,
)
from blind_stamp import make_blind_copy
from cdp_helper import CDPClient, ensure_probe_handles, list_targets

# 已在线核实的模型 key -> UI 显示名映射（来自 chatInputStore.modeSelectConfigsV2）
MODEL_LABELS = {
    "seed-lite-7b": MODEL_LABEL,
    "person-mimo-v2-6-flash": "MiMo V2.6 Flash",
    "person-deepseek-v4-1-flash-261017": "DeepSeek V4.1 Flash",
    "person-qwen3-8-flash": "Qwen 3.8 Flash",
    "person-kimi-k3-2-flash": "Kimi K3.2 Flash",
}
# 无需额外解锁 flag 即可显式 --model 指定的低成本模型（<=0.03x）
LOW_COST_OK = {"seed-lite-7b", "person-mimo-v2-6-flash"}

DEFAULT_STRICT_PROMPT = (
    "直接调用一次 Read 工具读取图片 {path} ，只回复图片左上角红色方框里的6位数字。"
    "【严格约束】严禁使用终端命令、脚本、编程语言、裁剪、OCR等任何其他工具或命令，全程只能调用1次Read；"
    "如果Read看不到图片内容，直接回复“无法读取”。"
)
SEMANTIC_FOLLOWUP_PROMPT = (
    "不要再调用任何工具，直接根据你刚才那次 Read 看到的图片画面本身回答两个问题（各一句话）："
    "1）画面主体画的是什么？2）整体主色调是什么？（不要只描述左上角红框）"
)

PENDING_FILE = pathlib.Path(SCRATCH) / "lab_blind_pending_cleanup.json"
RESULTS_DIR = pathlib.Path(SCRATCH)


def click_at(c: CDPClient, x, y) -> None:
    c.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
    c.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})


def find_text_pos(c: CDPClient, exact_text: str, x_max=2000, y_max=200):
    return c.eval_js(f"""(() => {{
        for (const e of document.querySelectorAll("span, div, button, a")) {{
            const t = (e.innerText || "").trim();
            const r = e.getBoundingClientRect();
            if (t === {json.dumps(exact_text)} && r.width > 10 && r.height > 8 && r.height < 80 && r.x < {x_max} && r.y < {y_max} && r.y >= 0) {{
                return {{ x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2), t }};
            }}
        }}
        return null;
    }})()""")


def new_task_draft(c: CDPClient) -> None:
    click_at(c, 500, 300)
    time.sleep(0.25)
    pos = find_text_pos(c, "新工作任务", x_max=500, y_max=260) or {"x": 82, "y": 67}
    click_at(c, pos["x"], pos["y"])
    time.sleep(1.3)


def current_cid(c: CDPClient):
    return c.eval_js("window.__sg.Q('chatViewCoreStore').getState().currentChatViewConfig?.chatId || null")


def ensure_local_and_model(c: CDPClient, target_key: str, target_label: str) -> dict:
    # 1. 确保本地运行模式（Read 本地沙箱依赖本地运行）
    st0 = c.eval_js("""(() => {
        const btns = Array.from(document.querySelectorAll("span, div, button")).filter(e => {
            const r = e.getBoundingClientRect(); const t = (e.innerText||"").trim();
            return r.y > 150 && r.y < 950 && r.x > 250 && (t === "云端运行" || t === "本地运行");
        }).map(e => { const r = e.getBoundingClientRect(); return { t: e.innerText.trim(), x: Math.round(r.x+r.width/2), y: Math.round(r.y+r.height/2) }; });
        return { btns };
    })()""")
    cloud_btn = next((b for b in st0.get("btns", []) if b["t"] == "云端运行"), None)
    if cloud_btn:
        click_at(c, cloud_btn["x"], cloud_btn["y"])
        time.sleep(0.6)
        loc = c.eval_js("""(() => {
            for (const e of document.querySelectorAll("div, span, li")) {
                const r = e.getBoundingClientRect(); const t = (e.innerText||"").trim();
                if (t.startsWith("本地运行") && r.width > 20 && r.height > 10 && r.height < 80 && r.y < 820)
                    return { x: Math.round(r.x+r.width/2), y: Math.round(r.y+r.height/2) };
            }
        })()""")
        if loc:
            click_at(c, loc["x"], loc["y"])
            time.sleep(0.8)

    # 2. 切换模型
    mpos = c.eval_js("""(() => {
        for (const e of document.querySelectorAll("span, div, button")) {
            const r = e.getBoundingClientRect(); const t = (e.innerText||"").trim();
            if (r.y > 150 && r.x > 600 && /^(Kimi|豆包 2|DeepSeek|Qwen|GLM|MiMo|MiniMax|Step)/.test(t) && t.length < 28 && r.height > 8 && r.height < 48)
                return { x: Math.round(r.x+r.width/2), y: Math.round(r.y+r.height/2), t };
        }
    })()""")
    if mpos and target_label not in mpos["t"]:
        click_at(c, mpos["x"], mpos["y"])
        time.sleep(0.7)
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
        if lpos:
            click_at(c, lpos["x"], lpos["y"])
            time.sleep(0.7)

    st = c.eval_js("""(() => {
        const ci = window.__sg.Q("chatInputStore").getState();
        return { model: ci.modelSelectValueV2, effort: ci.reasoningEffortValueV2 };
    })()""")
    assert st["model"] == target_key, f"成本护栏拦截：当前模型 key={st['model']} != 期望 {target_key}，已拒绝发送"
    return st


def fetch_bots_snapshot(c: CDPClient) -> dict:
    return c.eval_js("""(() => {
        const cv = window.__sg.Q("chatViewCoreStore").getState().currentChatViewConfig;
        const cid = cv?.chatId;
        const req = window.__probeReq;
        let msgs = [];
        for (const id of Object.keys(req.c || {})) {
            try {
                const ex = req.c[id]?.exports;
                if (ex?.useMessageStore?.getState) {
                    msgs = Object.values(ex.useMessageStore.getState().messageMap?.[cid] || {});
                    break;
                }
            } catch {}
        }
        const bots = msgs.filter(m => m?.user_type === 2);
        const done = bots.length > 0 && bots.some(m => m?.ext?.is_finish === "1" || m?.status === 2 || m?.status === 5 || m?.local_info?.finish_reply || m?.local_info?.finish_async_reply);
        return { cid, done, bots };
    })()""") or {"cid": None, "done": False, "bots": []}


def send_prompt_text(c: CDPClient, prompt: str) -> None:
    c.eval_js(f"""(() => {{
        const ed = document.querySelector(".ProseMirror");
        ed.focus();
        document.execCommand("selectAll", false);
        document.execCommand("insertText", false, {json.dumps(prompt)});
    }})()""")
    time.sleep(0.4)
    c.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})
    c.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})


def walk_keys(obj, key_name: str) -> list:
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key_name and v is not None:
                out.append(v)
            out.extend(walk_keys(v, key_name))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(walk_keys(v, key_name))
    return out


def audit_bots(bots: list, target_file_name: str, code: str) -> dict:
    read_paths, shell_ops = [], []
    for b in bots or []:
        for blk in (b.get("content_blocks_v2") or []):
            cnt = blk.get("content") or {}
            fob = cnt.get("file_operation_block") or {}
            ft = str(fob.get("file_type") or "")
            tname = str(blk.get("tool_name") or blk.get("name") or (blk.get("ext") or {}).get("tool_name") or "")
            blob_b = json.dumps(blk, ensure_ascii=False)
            if ft == "shell" or tname in ("Bash", "PowerShell", "Shell", "Terminal", "RunCommand") or '"bash_block"' in blob_b or '"terminal_block"' in blob_b:
                shell_ops.append(blob_b[:180])
                continue
            p = fob.get("path") or (fob.get("display_content") or {}).get("path")
            if isinstance(p, str) and p:
                read_paths.append(p)

    tts = [(b.get("tts_content") or "") for b in (bots or [])]
    blob = json.dumps(bots or [], ensure_ascii=False)
    # 盲测命中仅看助手最终/过程文本与消息体，但 tts 为空时检查 text_block
    texts = list(tts)
    for b in bots or []:
        for blk in (b.get("content_blocks_v2") or []):
            tb = ((blk.get("content") or {}).get("text_block") or {}).get("text")
            if isinstance(tb, str) and tb:
                texts.append(tb)
    text_blob = "\n".join(texts)
    matched = code in text_blob
    base = target_file_name.lower()
    direct_pass = bool(
        matched
        and len(shell_ops) == 0
        and len(read_paths) >= 1
        and all(os.path.basename(p).lower() == base for p in read_paths)
    )
    rsids = sorted({str(x) for x in walk_keys(bots, "review_scenario_id") if x is not None})
    risk_lock = ("710022004" in blob) or ("shark_admin" in blob) or ("doubao_message_web" in blob)
    fake_stream = "wrapper_name_fake_stream" in blob
    return {
        "tts": tts,
        "texts": texts[-4:],
        "matched": matched,
        "direct_pass": direct_pass,
        "read_paths": read_paths,
        "shell_count": len(shell_ops),
        "shell_samples": shell_ops[:3],
        "rsids": rsids,
        "fake_stream": fake_stream,
        "risk_lock": risk_lock,
    }


def read_new_telemetry(log_offset: int) -> dict:
    mm_lines = []
    v2_scenes = []
    try:
        time.sleep(1.5)
        p = pathlib.Path(FRONTEND_LOG)
        if not p.is_file():
            return {"mm_bridge": [], "v2_scenes": [], "note": "frontend_log_missing"}
        with open(p, "rb") as f:
            f.seek(log_offset)
            raw = f.read().decode("utf-8", "replace")
        for line in raw.splitlines():
            if "mm_bridge" in line:
                # 抽取关键字段做紧凑摘要
                def grab(k):
                    m = re.search(rf'"{k}":("(?:[^"\\]|\\.)*"|[^,}}]+)', line)
                    return m.group(1).strip('"') if m else None
                mm_lines.append({
                    "phase": grab("phase"), "mode": grab("mode"), "via": grab("via"),
                    "backend_code": grab("backend_code"), "error_text": grab("error_text"),
                    "tcid": grab("toolCallID"),
                })
            elif "local_file_read_v2_trace" in line and "upload_end" in line:
                m1 = re.search(r'"scene":"([^"]+)"', line)
                m2 = re.search(r'"backend_code":("?[^",}]+"?)', line)
                v2_scenes.append({"scene": m1.group(1) if m1 else None, "backend_code": m2.group(1) if m2 else None})
    except Exception as e:
        return {"mm_bridge": [], "v2_scenes": [], "err": str(e)}
    return {"mm_bridge": mm_lines[-12:], "v2_scenes": v2_scenes[-12:]}


def batch_delete_safe(c: CDPClient, cids: list[str]) -> dict:
    clean = []
    skipped = []
    for x in cids:
        s = str(x or "")
        if not (s.isdigit()):
            continue
        if s in [str(p) for p in PROTECTED_CONV_IDS]:
            skipped.append(s)
            continue
        clean.append(s)
    if skipped:
        raise RuntimeError(f"安全护栏触发：拒绝删除受保护会话 {skipped}")
    if not clean:
        return {"code": 0, "skipped": True}
    js = f"""(async () => {{
        const p = window.__getCommonParams();
        const qs = new URLSearchParams({{ ...p, tz_name: "Asia/Shanghai" }}).toString();
        const r = await fetch("{API_ORIGIN}/samantha/im/conversation/batch_delete?" + qs, {{
            method: "POST", credentials: "include",
            headers: {{ "content-type": "application/json", "Agw-Js-Conv": "str" }},
            body: JSON.stringify({{ conversation_ids: {json.dumps(clean)}, delete_all: false }}),
        }});
        return await r.json();
    }})()"""
    return c.eval_js(js)


def load_pending() -> list[str]:
    if PENDING_FILE.is_file():
        try:
            return json.loads(PENDING_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []


def save_pending(ids: list[str]) -> None:
    uniq = sorted({str(x) for x in ids if str(x).isdigit() and str(x) not in PROTECTED_CONV_IDS})
    PENDING_FILE.write_text(json.dumps(uniq, ensure_ascii=False, indent=2), encoding="utf-8")


def rate_throttle(min_interval_s: float) -> None:
    from bridge_core import throttle
    throttle(min_interval_s=min_interval_s)


def patch_state() -> dict:
    try:
        from read_bridge_patch import status_info
        st = status_info()
        return {"patched": st["patched"], "patch_mode": st["mode"], "moa_sha16": st["sha16"]}
    except Exception as e:
        return {"patch_state_err": str(e)}


def run_one(c: CDPClient, fixture_key: str, model_key: str, tag_prefix: str,
            min_interval_s: float, timeout_s: float, semantic_check: bool,
            cleanup_mode: str, pending_ids: list[str]) -> dict:
    src = FIXTURES[fixture_key]
    tag = f"lab_{tag_prefix}_{fixture_key.lower()}_{int(time.time())}"
    dst = os.path.join(WORK_PROBE, f"{tag}.png")
    code = make_blind_copy(src, dst)

    target_label = MODEL_LABELS.get(model_key, model_key)
    new_task_draft(c)
    prev_cid = current_cid(c)
    st = ensure_local_and_model(c, model_key, target_label)

    log_off = os.path.getsize(FRONTEND_LOG) if os.path.isfile(FRONTEND_LOG) else 0
    rate_throttle(min_interval_s)

    prompt = DEFAULT_STRICT_PROMPT.replace("{path}", dst)
    t0 = time.time()
    send_prompt_text(c, prompt)

    conv_id, bot_data, done = None, [], False
    for i in range(int(timeout_s // 2)):
        time.sleep(2.0)
        snap = fetch_bots_snapshot(c)
        conv_id = snap.get("cid") or conv_id
        bot_data = snap.get("bots") or []
        done = bool(snap.get("done"))
        if done and any((b.get("tts_content") or "").strip() for b in bot_data):
            break
        # 若明显报错结束
        a_tmp = audit_bots(bot_data, os.path.basename(dst), code)
        if a_tmp["risk_lock"] and i >= 2:
            break

    assert conv_id, f"未获取到测试会话 conv_id（模型 {model_key}）"
    if str(conv_id) in PROTECTED_CONV_IDS:
        raise RuntimeError(f"安全护栏硬拦截：测试消息意外落入受保护会话 {conv_id}！已停止后续动作，绝不删除或继续发送。")

    audit1 = audit_bots(bot_data, os.path.basename(dst), code)
    semantic_reply = None
    if semantic_check and audit1["matched"] and not audit1["risk_lock"]:
        # 追问前先限速，不连点
        rate_throttle(min_interval_s)
        send_prompt_text(c, SEMANTIC_FOLLOWUP_PROMPT)
        prev_cnt = len(bot_data)
        for i in range(25):
            time.sleep(2.0)
            snap = fetch_bots_snapshot(c)
            bs = snap.get("bots") or []
            bot_data = bs
            if len(bs) > prev_cnt and snap.get("done"):
                new_b = bs[-1].get("tts_content") or ""
                if new_b.strip():
                    semantic_reply = new_b
                    break

    audit_final = audit_bots(bot_data, os.path.basename(dst), code)
    tel = read_new_telemetry(log_off)

    res = {
        "tag": tag,
        "fixture": fixture_key,
        "patch": patch_state(),
        "model": st["model"],
        "effort": st.get("effort"),
        "conv_id": str(conv_id),
        "expected": code,
        "matched": audit1["matched"],
        "direct_pass": audit1["direct_pass"],
        "semantic_reply": semantic_reply,
        "tts": audit1["tts"],
        "final_texts": audit_final["texts"],
        "read_paths": audit_final["read_paths"],
        "shell_count": audit_final["shell_count"],
        "rsids": audit_final["rsids"],
        "fake_stream": audit_final["fake_stream"],
        "risk_lock": audit1["risk_lock"] or audit_final["risk_lock"],
        "telemetry": tel,
        "elapsed_s": round(time.time() - t0, 1),
    }
    out_file = RESULTS_DIR / f"{tag}.json"
    out_file.write_text(json.dumps({**res, "bots_full": bot_data}, ensure_ascii=False, indent=2), encoding="utf-8")

    pending_ids.append(str(conv_id))
    save_pending(pending_ids)

    # 立即把 UI 切离测试会话（新草稿 local_ 不生成服务端会话），避免活跃会话删除报 712017004
    try:
        new_task_draft(c)
    except Exception:
        pass

    if cleanup_mode == "immediate" and not res["risk_lock"]:
        rate_throttle(min_interval_s)
        dr = batch_delete_safe(c, [str(conv_id)])
        res["del_code"] = (dr or {}).get("code")
        save_pending([x for x in load_pending() if x != str(conv_id)])

    print(
        f"RESULT [{tag}] patch={res['patch'].get('patch_mode')} model={st['model']} "
        f"expected={code} matched={res['matched']} direct_pass={res['direct_pass']} "
        f"shells={res['shell_count']} rsids={res['rsids']} risk_lock={res['risk_lock']} "
        f"tts={res['tts']} mm_logs={len(tel.get('mm_bridge', []))} elapsed={res['elapsed_s']}s",
        flush=True,
    )
    for mlog in tel.get("mm_bridge", [])[:4]:
        print(f"  mm_bridge: {mlog}", flush=True)
    if semantic_reply:
        print(f"  semantic_reply: {semantic_reply[:200]}", flush=True)
    try:
        os.remove(dst)
    except Exception:
        pass
    return res


def cmd_cleanup_pending(interval_s: float) -> int:
    ids = load_pending()
    if not ids:
        print("无待清理会话。")
        return 0
    targets = [t for t in list_targets(CDP_PORT) if CHAT_TARGET_KEY in t.get("url", "")]
    assert targets, "未找到聊天页面 CDP target，请确认客户端以 19222 调试端口在线"
    c = CDPClient(targets[0]["webSocketDebuggerUrl"], timeout=30)
    try:
        ensure_probe_handles(c)
        try:
            new_task_draft(c)
        except Exception:
            pass
        rate_throttle(interval_s)
        dr = batch_delete_safe(c, ids)
        print(f"BATCH CLEANUP ids={len(ids)} -> {dr}")
        if (dr or {}).get("code") == 0:
            save_pending([])
            return 0
        return 1
    finally:
        c.close()


def cmd_selftest() -> int:
    # 1. 纯离线构造审计样本验证防作弊逻辑
    clean_bot = [{
        "user_type": 2, "tts_content": "483920", "status": 2,
        "content_blocks_v2": [
            {"block_type": 10030, "content": {"file_operation_block": {"file_type": "read", "path": "probe_b01.png"}}},
            {"block_type": 10000, "content": {"text_block": {"text": "483920"}}},
        ],
    }]
    cheat_bot = [{
        "user_type": 2, "tts_content": "483920", "status": 2,
        "content_blocks_v2": [
            {"block_type": 10030, "content": {"file_operation_block": {"file_type": "read", "path": "probe_b01.png"}}},
            {"block_type": 10030, "content": {"file_operation_block": {"file_type": "shell", "display_content": {"operation": "crop topleft"}}}},
            {"block_type": 10030, "content": {"file_operation_block": {"file_type": "read", "path": "crop_topleft.png"}}},
        ],
    }]
    a1 = audit_bots(clean_bot, "probe_b01.png", "483920")
    a2 = audit_bots(cheat_bot, "probe_b01.png", "483920")
    assert a1["matched"] and a1["direct_pass"], f"干净样本判定错误: {a1}"
    assert a2["matched"] and not a2["direct_pass"] and a2["shell_count"] == 1, f"作弊样本未被拦截: {a2}"

    # 2. 盲测副本生成（不碰原图）
    import tempfile as _tf, shutil as _sh
    _syn_tmp_dir = _tf.mkdtemp(prefix="lab_selftest_tmp_")
    src = FIXTURES.get("A_NEG") or ""
    if not src or not os.path.isfile(src):
        from PIL import Image as _PILImage
        src = os.path.join(_syn_tmp_dir, "synthetic_a_neg.png")
        _im = _PILImage.new("RGB", (320, 180))
        for _y in range(180):
            for _x in range(320):
                _im.putpixel((_x, _y), (int(_x * 255 / 320), int(_y * 255 / 180), 200))
        _im.save(src, "PNG")
    tmp_out = os.path.join(_syn_tmp_dir, "lab_selftest_blind.png")
    code = make_blind_copy(src, tmp_out)
    assert os.path.isfile(tmp_out) and len(code) == 6 and code.isdigit()
    _sh.rmtree(_syn_tmp_dir, ignore_errors=True)

    # 3. 受保护名单检查
    assert isinstance(PROTECTED_CONV_IDS, list), "受保护会话名单未生效"

    print(f"LAB SELFTEST OK: 防作弊审计正确，盲测码生成正常，受保护会话={PROTECTED_CONV_IDS}，模型映射={list(MODEL_LABELS.keys())}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fixtures", default="B_POS1", help="逗号分隔，如 B_POS1,C_POS2（可选键 A_NEG,B_POS1,C_POS2）")
    ap.add_argument("--model", default="seed-lite-7b", help="默认 seed-lite-7b (0.01x)；复核可显式指定 person-mimo-v2-6-flash (0.03x)")
    ap.add_argument("--tag", default="run", help="结果标签前缀")
    ap.add_argument("--interval", type=float, default=20.0, help="任意两次发消息之间的最小间隔秒数（默认 20 秒）")
    ap.add_argument("--timeout", type=float, default=90.0, help="单轮回复最长等待秒数")
    ap.add_argument("--cleanup", choices=["batch", "immediate", "keep"], default="batch",
                    help="batch=整轮结束后一次性批量删除（默认推荐）；immediate=每个会话测完限速后单独删；keep=保留会话供人工查看")
    ap.add_argument("--no-semantic-check", action="store_true", help="关闭命中后的画面语义追问复核")
    ap.add_argument("--allow-mid", action="store_true", help="允许 0.05x 的 Qwen 3.8 Flash 等中档模型")
    ap.add_argument("--allow-expensive", action="store_true", help="允许任意高倍率模型（不推荐）")
    ap.add_argument("--cleanup-pending", action="store_true", help="清理此前遗留的所有测试会话后退出")
    ap.add_argument("--selftest", action="store_true", help="纯离线自检（不发任何网络请求、不操作 UI）")
    args = ap.parse_args()

    if args.selftest:
        return cmd_selftest()
    if args.cleanup_pending:
        return cmd_cleanup_pending(args.interval)

    # 成本护栏
    if args.model not in LOW_COST_OK:
        if args.model == "person-qwen3-8-flash" and (args.allow_mid or args.allow_expensive):
            pass
        elif args.allow_expensive:
            pass
        else:
            print(f"[COST GUARD] 拒绝使用模型 {args.model}：默认只允许 {sorted(LOW_COST_OK)}。0.05x 模型需加 --allow-mid，其他模型需显式加 --allow-expensive。")
            return 3

    fixture_keys = [x.strip() for x in args.fixtures.split(",") if x.strip()]
    for fk in fixture_keys:
        assert fk in FIXTURES, f"未知夹具键 {fk}，可选 {list(FIXTURES.keys())}"

    # 客户端刚重启时聊天页与 webpack 可能仍在加载，最多等待 60 秒
    c = None
    last_err = None
    for _ in range(30):
        try:
            targets = [t for t in list_targets(CDP_PORT) if CHAT_TARGET_KEY in t.get("url", "") and t.get("type") == "page"]
            if not targets:
                targets = [t for t in list_targets(CDP_PORT) if CHAT_TARGET_KEY in t.get("url", "")]
            if targets:
                c = CDPClient(targets[0]["webSocketDebuggerUrl"], timeout=90)
                h = ensure_probe_handles(c)
                ready = c.eval_js("!!document.querySelector('.ProseMirror')")
                if h and h.get("ok") and ready:
                    break
                c.close()
                c = None
        except Exception as e:
            last_err = e
            if c:
                try:
                    c.close()
                except Exception:
                    pass
                c = None
        time.sleep(2)
    assert c is not None, f"等待聊天页面就绪超时（CDP {CDP_PORT}），最后错误: {last_err}。请先运行 tools/start_client_cdp.py 确认客户端正常打开"
    pending_ids = load_pending()
    all_res = []
    aborted_by_risk = False
    try:
        # 把之前遗留未清理的测试会话也记入本轮结束统一清理
        for fk in fixture_keys:
            r = run_one(
                c, fk, args.model, args.tag, args.interval, args.timeout,
                not args.no_semantic_check, args.cleanup, pending_ids,
            )
            all_res.append(r)
            if r["risk_lock"]:
                aborted_by_risk = True
                print("[RISK ABORT] 检测到 710022004 / 人机验证锁迹象，立即中止本轮剩余测试，防止升级账号风控！请人工在客户端完成滑块验证后再继续。", flush=True)
                break

        # 收尾统一批量删除（除非 keep 或 risk_lock 状态下保守延后删除）
        if args.cleanup == "batch" and pending_ids:
            try:
                from bridge_core import throttle
                throttle(max(args.interval, 15.0))
            except Exception:
                time.sleep(max(args.interval, 15.0))
            dr = batch_delete_safe(c, pending_ids)
            print(f"BATCH CLEANUP count={len(pending_ids)} -> code={(dr or {}).get('code')} resp={json.dumps(dr, ensure_ascii=False)[:200]}", flush=True)
            if (dr or {}).get("code") == 0:
                save_pending([])
    finally:
        c.close()
        summary_path = RESULTS_DIR / f"lab_summary_{args.tag}_{int(time.time())}.json"
        summary_path.write_text(json.dumps({
            "model": args.model, "aborted_by_risk": aborted_by_risk,
            "results": [{k: v for k, v in r.items() if k != "bots_full"} for r in all_res],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"SUMMARY saved: {summary_path} (count={len(all_res)}, risk_abort={aborted_by_risk})")

    return 4 if aborted_by_risk else 0


if __name__ == "__main__":
    sys.exit(main())
