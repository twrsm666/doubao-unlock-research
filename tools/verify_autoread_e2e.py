"""MM-AutoRead-Bridge 路线 B（形态 C：模型自主 Read -> 自动同会话原图附件直达）端到端验证台。

严格验收口径：
1. 仅通过官方客户端 UI 输入自然语言指令，让模型自主发起原生 Read(图片) 调用；
   绝不点手动直通按钮、绝不手动传附件、绝不调用后台小模型转述。
2. 全面验证：
   - --phase bt3       : B-T3 并发冲突探测（测试工具回执暂缓期间并发同会话附件的服务端行为）。
   - --phase single    : B-T2 单图自主 Read + 自动同会话原图附件送达 + 防作弊审计 + 同会话语义追问。
   - --phase multiturn : 同一 MOA 会话连续自主 Read B_POS1 -> (>=22s) -> Read C_POS2 并同时回忆两张图的 6 位盲测码与画面主体/色彩。
3. 安全护栏：
   - 严格隔绝 env.local.json 中的 protected_conversation_ids。
   - 任意两次云端交互遵守 >= 22s 间隔；遇 710022004 立即熔断退出码 4。
   - 整轮测试结束后先切离活跃测试会话，再统一 batch_delete，并清理 WORK_PROBE 临时盲测图。
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time
import urllib.request

from paths import (
    CDP_PORT, CFG, CHAT_TARGET_KEY, FIXTURES, FRONTEND_LOG,
    PROTECTED_CONV_IDS, SCRATCH, WORK_PROBE,
)
from blind_stamp import make_blind_copy
from cdp_helper import CDPClient, ensure_probe_handles, list_targets
import lab_blind as lb

AR_PORT = int(CFG.get("autoread_api_port", 50195))
AR_BASE = f"http://127.0.0.1:{AR_PORT}"


def ar_get(path: str, timeout: float = 5.0) -> dict:
    with urllib.request.urlopen(AR_BASE + path, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def ar_post(path: str, data: dict | None = None, timeout: float = 5.0) -> dict:
    body = json.dumps(data or {}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        AR_BASE + path, data=body, method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def connect_ready_chat(timeout_s: float = 60.0) -> CDPClient:
    deadline = time.time() + timeout_s
    last_err = None
    while time.time() < deadline:
        c = None
        try:
            targets = [t for t in list_targets(CDP_PORT) if CHAT_TARGET_KEY in t.get("url", "") and t.get("type") == "page"]
            if not targets:
                targets = [t for t in list_targets(CDP_PORT) if CHAT_TARGET_KEY in t.get("url", "")]
            if targets:
                c = CDPClient(targets[0]["webSocketDebuggerUrl"], timeout=90)
                h = ensure_probe_handles(c)
                ready = c.eval_js("!!document.querySelector('.ProseMirror')")
                if h and h.get("ok") and ready:
                    return c
                c.close()
        except Exception as e:
            last_err = e
            if c:
                try:
                    c.close()
                except Exception:
                    pass
        time.sleep(2.0)
    raise RuntimeError(f"等待聊天页面就绪超时（CDP {CDP_PORT}）: {last_err}")


def inspect_visible_dom(c: CDPClient, expected_codes: list[str]) -> dict:
    """检查当前可见聊天窗口 DOM 是否真实渲染出目标盲测码与图片元素。"""
    return c.eval_js(f"""(() => {{
        const codes = {json.dumps(expected_codes)};
        const txt = (document.body.innerText || "");
        const codeHits = {{}};
        for (const cd of codes) {{
            codeHits[cd] = txt.includes(cd);
        }}
        // 统计聊天主区域可见 <img>（排除极小图标）
        const imgs = Array.from(document.querySelectorAll("img")).filter(im => {{
            const r = im.getBoundingClientRect();
            return r.x > 220 && r.width >= 60 && r.height >= 60;
        }});
        return {{
            code_hits_in_dom: codeHits,
            all_codes_in_dom: codes.every(cd => txt.includes(cd)),
            visible_chat_images: imgs.length,
            active_cid: window.__sg?.Q?.("chatViewCoreStore")?.getState?.()?.currentChatViewConfig?.chatId || "",
        }};
    }})()""") or {}


def wait_for_delivery(conv_id: str | None, prev_count: int, timeout_s: float = 95.0) -> dict | None:
    """等待 autoread_daemon 完成本轮投递并返回 delivery 记录。"""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            d = ar_get("/deliveries")
            items = d.get("deliveries") or []
            if len(items) > prev_count:
                # 取新增里匹配 conv_id 的（若 conv_id 为空则取最新）
                for it in reversed(items[prev_count:]):
                    if not conv_id or not it.get("conv_id") or str(it.get("conv_id")) == str(conv_id):
                        return it
        except Exception:
            pass
        time.sleep(1.0)
    return None


def audit_all_bots(
    bots: list,
    allowed_filenames: list[str],
    expected_codes: list[str],
    extra_replies: list[str],
    delivered_images: list[str] | None = None,
) -> dict:
    """严格防作弊审计（支持 b_t2 与 b_t1_fast 并发优雅中断模式的单图/多图累积审计）。"""
    read_paths, shell_ops = [], []
    read_blocks_seen = 0
    for b in bots or []:
        for blk in (b.get("content_blocks_v2") or []):
            cnt = blk.get("content") or {}
            fob = cnt.get("file_operation_block") or {}
            ft = str(fob.get("file_type") or "")
            tname = str(blk.get("tool_name") or blk.get("name") or (blk.get("ext") or {}).get("tool_name") or "")
            blob_b = json.dumps(blk, ensure_ascii=False)
            if (
                ft == "shell"
                or tname in ("Bash", "PowerShell", "Shell", "Terminal", "RunCommand")
                or '"bash_block"' in blob_b
                or '"terminal_block"' in blob_b
            ):
                shell_ops.append(blob_b[:200])
                continue
            if fob:
                read_blocks_seen += 1
            p = fob.get("path") or (fob.get("display_content") or {}).get("path")
            if isinstance(p, str) and p:
                read_paths.append(p)

    texts = []
    for b in bots or []:
        if (b.get("tts_content") or "").strip():
            texts.append(b["tts_content"].strip())
        for blk in (b.get("content_blocks_v2") or []):
            tb = ((blk.get("content") or {}).get("text_block") or {}).get("text")
            if isinstance(tb, str) and tb.strip():
                texts.append(tb.strip())
    for r in extra_replies or []:
        if r and r.strip():
            texts.append(r.strip())

    combined = "\n".join(texts)
    blob = json.dumps(bots or [], ensure_ascii=False)
    allowed_set = {os.path.basename(x).lower() for x in allowed_filenames}
    code_hits = {cd: (cd in combined) for cd in expected_codes}
    all_matched = all(code_hits.values())
    # b_t2 下 file_operation_block.path 有完整路径；b_t1_fast 优雅中断 Turn 1 时 path 为空，结合 daemon 实收的 delivered_images 精确核验
    delivered_set = {os.path.basename(x).lower() for x in (delivered_images or []) if x}
    no_foreign_reads = all(os.path.basename(p).lower() in allowed_set for p in read_paths)
    has_required_reads = (
        len(read_paths) >= len(allowed_set)
        or (read_blocks_seen >= len(allowed_set) and allowed_set.issubset(delivered_set))
    )
    direct_pass = bool(all_matched and len(shell_ops) == 0 and no_foreign_reads and has_required_reads)
    rsids = sorted({str(x) for x in lb.walk_keys(bots, "review_scenario_id") if x is not None})
    risk_lock = ("710022004" in blob) or ("shark_admin" in blob)
    fake_stream = "wrapper_name_fake_stream" in blob
    return {
        "code_hits": code_hits,
        "all_matched": all_matched,
        "direct_pass": direct_pass,
        "read_paths": read_paths,
        "read_blocks_seen": read_blocks_seen,
        "delivered_images": sorted(delivered_set),
        "shell_count": len(shell_ops),
        "shell_samples": shell_ops[:3],
        "store_rsids": rsids,
        "fake_stream": fake_stream,
        "risk_lock": risk_lock,
        "latest_texts": texts[-4:],
    }


def run_bt3_probe(c: CDPClient, model_key: str, interval_s: float, out_dir: pathlib.Path, pending_ids: list[str]) -> dict:
    """B-T3 并发冲突探测：在 tool call 暂缓回执期间并发向活跃会话发一次 type:1 附件请求，实证服务端行为。"""
    ar_post("/clear-deliveries")
    ar_post("/config", {"mode": "b_t3_probe", "hold_ms": 6000, "risk_locked": False})

    src = FIXTURES["B_POS1"]
    tag = f"bt3_probe_b_pos1_{int(time.time())}"
    dst = os.path.join(WORK_PROBE, f"{tag}.png")
    code = make_blind_copy(src, dst)

    target_label = lb.MODEL_LABELS.get(model_key, model_key)
    lb.new_task_draft(c)
    st = lb.ensure_local_and_model(c, model_key, target_label)
    log_off = os.path.getsize(FRONTEND_LOG) if os.path.isfile(FRONTEND_LOG) else 0
    lb.rate_throttle(interval_s)

    prompt = lb.DEFAULT_STRICT_PROMPT.replace("{path}", dst)
    t0 = time.time()
    lb.send_prompt_text(c, prompt)

    delivery = wait_for_delivery(None, 0, timeout_s=90.0)
    # 再等片刻让工具回执完成后整个 Turn 落定
    time.sleep(6.0)
    snap = lb.fetch_bots_snapshot(c)
    conv_id = str(snap.get("cid") or (delivery or {}).get("conv_id") or "")
    if conv_id and conv_id in [str(x) for x in PROTECTED_CONV_IDS]:
        raise RuntimeError(f"受保护会话硬拦截: {conv_id}")

    bot_data = snap.get("bots") or []
    tel = lb.read_new_telemetry(log_off)
    dom = inspect_visible_dom(c, [code])

    # 还原守护桥回默认 b_t2 模式
    ar_post("/config", {"mode": "b_t2", "hold_ms": 5000})

    res = {
        "phase": "bt3_probe",
        "tag": tag,
        "fixture": "B_POS1",
        "model": st["model"],
        "conv_id": conv_id,
        "expected": code,
        "delivery": delivery,
        "delivery_matched": bool(delivery and code in (delivery.get("reply") or "")),
        "dom": dom,
        "telemetry": tel,
        "risk_lock": bool((delivery or {}).get("risk_lock")) or ("710022004" in json.dumps(bot_data)),
        "elapsed_s": round(time.time() - t0, 1),
    }
    out_file = out_dir / f"{tag}.json"
    out_file.write_text(json.dumps({**res, "bots_full": bot_data}, ensure_ascii=False, indent=2), encoding="utf-8")

    if conv_id and conv_id.isdigit():
        pending_ids.append(conv_id)
        lb.save_pending(pending_ids)
    try:
        lb.new_task_draft(c)
    except Exception:
        pass
    try:
        os.remove(dst)
    except Exception:
        pass

    print(
        f"[B-T3 PROBE] model={st['model']} conv={conv_id} expected={code} "
        f"delivery_ok={(delivery or {}).get('ok')} http={(delivery or {}).get('http_status')} "
        f"rsid={(delivery or {}).get('rsid')} stream_err={(delivery or {}).get('stream_error')} "
        f"reply={((delivery or {}).get('reply') or '')[:100]}",
        flush=True,
    )
    return res


def run_single_e2e(
    c: CDPClient,
    fixture_key: str,
    model_key: str,
    round_idx: int,
    interval_s: float,
    semantic_check: bool,
    out_dir: pathlib.Path,
    pending_ids: list[str],
    ar_mode: str = "b_t1_fast",
) -> dict:
    ar_post("/config", {"mode": ar_mode, "risk_locked": False})
    prev_deliv = len((ar_get("/deliveries").get("deliveries") or []))

    src = FIXTURES[fixture_key]
    tag = f"e2e_{ar_mode}_r{round_idx}_{fixture_key.lower()}_{model_key.replace('-', '_')}_{int(time.time())}"
    dst = os.path.join(WORK_PROBE, f"{tag}.png")
    code = make_blind_copy(src, dst)

    target_label = lb.MODEL_LABELS.get(model_key, model_key)
    lb.new_task_draft(c)
    st = lb.ensure_local_and_model(c, model_key, target_label)
    log_off = os.path.getsize(FRONTEND_LOG) if os.path.isfile(FRONTEND_LOG) else 0
    lb.rate_throttle(interval_s)

    prompt = lb.DEFAULT_STRICT_PROMPT.replace("{path}", dst)
    t0 = time.time()
    lb.send_prompt_text(c, prompt)

    # 先等到会话 ID 出现
    conv_id = None
    for _ in range(25):
        time.sleep(1.0)
        cid = lb.current_cid(c)
        if cid and str(cid).isdigit():
            conv_id = str(cid)
            break

    # 等 autoread_daemon 完成同会话原图附件送达
    delivery = wait_for_delivery(conv_id, prev_deliv, timeout_s=95.0)
    if delivery and delivery.get("conv_id"):
        conv_id = str(delivery["conv_id"])
    assert conv_id, f"未获取到测试会话 conv_id（{tag}）"
    if conv_id in [str(x) for x in PROTECTED_CONV_IDS]:
        raise RuntimeError(f"受保护会话硬拦截: {conv_id}")

    # 再留 2 秒等前端刷新与 store 同步完
    time.sleep(2.0)
    snap = lb.fetch_bots_snapshot(c)
    bot_data = snap.get("bots") or []
    dom_turn1 = inspect_visible_dom(c, [code])

    deliv_reply = (delivery or {}).get("reply") or ""
    deliv_imgs = (delivery or {}).get("images") or []
    audit1 = audit_all_bots(bot_data, [os.path.basename(dst)], [code], [deliv_reply], delivered_images=deliv_imgs)
    deliv_ok = bool(delivery and delivery.get("ok") and str(delivery.get("conv_id")) == conv_id)
    deliv_rsid = (delivery or {}).get("rsid")
    deliv_fake = "wrapper_name_fake_stream" in ((delivery or {}).get("flags") or [])
    risk_lock = bool((delivery or {}).get("risk_lock")) or audit1["risk_lock"]

    semantic_reply = None
    if semantic_check and audit1["direct_pass"] and deliv_ok and not risk_lock:
        # 严格等待 >= interval_s 后在同一会话通过 UI 追问画面语义
        lb.rate_throttle(interval_s)
        prev_bot_ids = {b.get("message_id") for b in bot_data if b.get("message_id")}
        lb.send_prompt_text(c, lb.SEMANTIC_FOLLOWUP_PROMPT)
        for _ in range(30):
            time.sleep(2.0)
            snap2 = lb.fetch_bots_snapshot(c)
            bs2 = snap2.get("bots") or []
            bot_data = bs2
            new_bots = [b for b in bs2 if b.get("message_id") and b.get("message_id") not in prev_bot_ids]
            if new_bots:
                last_b = sorted(new_bots, key=lambda x: (int(x.get("create_time") or 0), int(x.get("index") or 0)))[-1]
                done_b = bool(
                    last_b.get("ext", {}).get("is_finish") == "1"
                    or last_b.get("status") in (2, 5)
                    or last_b.get("local_info", {}).get("finish_reply")
                )
                txt_b = (last_b.get("tts_content") or "").strip()
                if done_b and txt_b:
                    semantic_reply = txt_b
                    break

    audit_final = audit_all_bots(bot_data, [os.path.basename(dst)], [code], [deliv_reply], delivered_images=deliv_imgs)
    tel = lb.read_new_telemetry(log_off)
    risk_lock = risk_lock or audit_final["risk_lock"]
    passed = bool(
        deliv_ok
        and audit_final["direct_pass"]
        and (code in deliv_reply)
        and deliv_rsid == "200000000279"
        and not deliv_fake
        and not audit_final["fake_stream"]
        and not risk_lock
    )

    res = {
        "phase": "single_e2e",
        "ar_mode": ar_mode,
        "tag": tag,
        "round": round_idx,
        "fixture": fixture_key,
        "model": st["model"],
        "conv_id": conv_id,
        "expected": code,
        "passed": passed,
        "direct_pass": audit_final["direct_pass"],
        "delivery_ok": deliv_ok,
        "delivery_rsid": deliv_rsid,
        "delivery_reply": deliv_reply,
        "delivery_pre_send_s": (delivery or {}).get("pre_send_s"),
        "delivery_upload_s": (delivery or {}).get("upload_s"),
        "delivery_ttfb_total_s": (delivery or {}).get("ttfb_total_s"),
        "delivery_send_ms": (delivery or {}).get("send_ms"),
        "delivery_elapsed_s": (delivery or {}).get("elapsed_s"),
        "delivery_ui_auto_synced": (delivery or {}).get("ui_auto_synced"),
        "delivery_ui_synced_after_refresh": (delivery or {}).get("ui_synced_after_refresh"),
        "delivery_stream_error": (delivery or {}).get("stream_error"),
        "dom_after_delivery": dom_turn1,
        "semantic_reply": semantic_reply,
        "read_paths": audit_final["read_paths"],
        "delivered_images": audit_final["delivered_images"],
        "shell_count": audit_final["shell_count"],
        "fake_stream": deliv_fake or audit_final["fake_stream"],
        "risk_lock": risk_lock,
        "telemetry": tel,
        "elapsed_s": round(time.time() - t0, 1),
    }
    out_file = out_dir / f"{tag}.json"
    out_file.write_text(
        json.dumps({**res, "delivery_full": delivery, "bots_full": bot_data}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    pending_ids.append(conv_id)
    lb.save_pending(pending_ids)
    try:
        lb.new_task_draft(c)
    except Exception:
        pass
    try:
        os.remove(dst)
    except Exception:
        pass

    print(
        f"[E2E SINGLE] {tag} model={st['model']} expected={code} PASS={passed} "
        f"pre_send={res['delivery_pre_send_s']}s upload={res['delivery_upload_s']}s "
        f"ttfb={res['delivery_ttfb_total_s']}s total={res['delivery_elapsed_s']}s "
        f"shells={audit_final['shell_count']} rsid={deliv_rsid} "
        f"dom_hit={dom_turn1.get('all_codes_in_dom')} imgs={dom_turn1.get('visible_chat_images')} "
        f"reply={deliv_reply[:80]}",
        flush=True,
    )
    if semantic_reply:
        print(f"  semantic_reply: {semantic_reply[:180]}", flush=True)
    return res


def run_multiturn_cross_image(
    c: CDPClient,
    model_key: str,
    interval_s: float,
    out_dir: pathlib.Path,
    pending_ids: list[str],
    ar_mode: str = "b_t1_fast",
) -> dict:
    """同一 MOA 会话连续自主 Read B_POS1 -> (>=22s) -> Read C_POS2 并同时回忆两张图的 6 位盲测码与画面。"""
    ar_post("/config", {"mode": ar_mode, "risk_locked": False})
    prev_deliv = len((ar_get("/deliveries").get("deliveries") or []))

    ts = int(time.time())
    tag = f"multiturn_{ar_mode}_b_then_c_{model_key.replace('-', '_')}_{ts}"
    dst1 = os.path.join(WORK_PROBE, f"{tag}_img1_b.png")
    dst2 = os.path.join(WORK_PROBE, f"{tag}_img2_c.png")
    code1 = make_blind_copy(FIXTURES["B_POS1"], dst1)
    code2 = make_blind_copy(FIXTURES["C_POS2"], dst2)

    target_label = lb.MODEL_LABELS.get(model_key, model_key)
    lb.new_task_draft(c)
    st = lb.ensure_local_and_model(c, model_key, target_label)
    log_off = os.path.getsize(FRONTEND_LOG) if os.path.isfile(FRONTEND_LOG) else 0
    lb.rate_throttle(interval_s)

    t0 = time.time()
    # --- Turn 1: Read B_POS1 ---
    p1 = (
        f"第一轮任务：直接调用一次 Read 工具读取图片 {dst1} ，只回复图片左上角红色方框里的6位数字，并记住这个数字和画面内容。"
        "【严格约束】严禁使用终端命令、脚本、编程语言、裁剪、OCR等任何其他工具或命令，全程只能调用1次Read。"
    )
    lb.send_prompt_text(c, p1)
    conv_id = None
    for _ in range(25):
        time.sleep(1.0)
        cid = lb.current_cid(c)
        if cid and str(cid).isdigit():
            conv_id = str(cid)
            break

    deliv1 = wait_for_delivery(conv_id, prev_deliv, timeout_s=95.0)
    if deliv1 and deliv1.get("conv_id"):
        conv_id = str(deliv1["conv_id"])
    assert conv_id, "多轮测试 Turn 1 未获取到 conv_id"
    if conv_id in [str(x) for x in PROTECTED_CONV_IDS]:
        raise RuntimeError(f"受保护会话硬拦截: {conv_id}")

    time.sleep(2.0)
    dom1 = inspect_visible_dom(c, [code1])
    deliv1_reply = (deliv1 or {}).get("reply") or ""
    risk_lock = bool((deliv1 or {}).get("risk_lock"))

    deliv2 = None
    deliv2_reply = ""
    dom2 = {}
    if not risk_lock:
        # --- Turn 2 (>= interval_s later, SAME conversation): Read C_POS2 & recall BOTH codes ---
        lb.rate_throttle(max(interval_s, 22.0))
        prev_deliv2 = len((ar_get("/deliveries").get("deliveries") or []))
        # 确保仍停留在同一个 conv_id
        assert str(lb.current_cid(c)) == conv_id, f"会话发生漂移: current={lb.current_cid(c)} != {conv_id}"
        p2 = (
            f"第二轮任务（同一会话继续）：直接调用一次 Read 工具读取新图片 {dst2} 。"
            "【严格约束】严禁使用终端命令、脚本、编程语言、裁剪、OCR等任何其他工具或命令。"
            "读完后请在同一段回复里依次明确写出：1）第一张图红框里的6位数字；2）这张新图红框里的6位数字；3）分别用一句话描述两张图片的画面主体与主色调。"
        )
        lb.send_prompt_text(c, p2)
        deliv2 = wait_for_delivery(conv_id, prev_deliv2, timeout_s=95.0)
        time.sleep(2.5)
        dom2 = inspect_visible_dom(c, [code1, code2])
        deliv2_reply = (deliv2 or {}).get("reply") or ""
        risk_lock = risk_lock or bool((deliv2 or {}).get("risk_lock"))

    snap_end = lb.fetch_bots_snapshot(c)
    bot_data = snap_end.get("bots") or []
    tel = lb.read_new_telemetry(log_off)

    deliv_imgs_all = list((deliv1 or {}).get("images") or []) + list((deliv2 or {}).get("images") or [])
    audit = audit_all_bots(
        bot_data,
        [os.path.basename(dst1), os.path.basename(dst2)],
        [code1, code2],
        [deliv1_reply, deliv2_reply],
        delivered_images=deliv_imgs_all,
    )
    risk_lock = risk_lock or audit["risk_lock"]

    same_conv = bool(
        deliv1 and deliv2
        and str(deliv1.get("conv_id")) == conv_id
        and str(deliv2.get("conv_id")) == conv_id
    )
    turn1_hit = code1 in deliv1_reply
    turn2_both_hit = (code1 in deliv2_reply) and (code2 in deliv2_reply)
    rsids_ok = (
        (deliv1 or {}).get("rsid") == "200000000279"
        and (deliv2 or {}).get("rsid") == "200000000279"
    )
    passed = bool(
        same_conv
        and turn1_hit
        and turn2_both_hit
        and rsids_ok
        and audit["direct_pass"]
        and not audit["fake_stream"]
        and not risk_lock
    )

    res = {
        "phase": "multiturn_cross_image",
        "ar_mode": ar_mode,
        "tag": tag,
        "model": st["model"],
        "conv_id": conv_id,
        "same_conv_verified": same_conv,
        "expected_b_pos1": code1,
        "expected_c_pos2": code2,
        "turn1_hit": turn1_hit,
        "turn2_both_codes_hit": turn2_both_hit,
        "passed": passed,
        "direct_pass": audit["direct_pass"],
        "shell_count": audit["shell_count"],
        "read_paths": audit["read_paths"],
        "delivered_images": audit["delivered_images"],
        "turn1_pre_send_s": (deliv1 or {}).get("pre_send_s"),
        "turn1_upload_s": (deliv1 or {}).get("upload_s"),
        "turn1_ttfb_total_s": (deliv1 or {}).get("ttfb_total_s"),
        "turn1_elapsed_s": (deliv1 or {}).get("elapsed_s"),
        "turn2_pre_send_s": (deliv2 or {}).get("pre_send_s"),
        "turn2_upload_s": (deliv2 or {}).get("upload_s"),
        "turn2_ttfb_total_s": (deliv2 or {}).get("ttfb_total_s"),
        "turn2_elapsed_s": (deliv2 or {}).get("elapsed_s"),
        "turn1_rsid": (deliv1 or {}).get("rsid"),
        "turn2_rsid": (deliv2 or {}).get("rsid"),
        "turn1_reply": deliv1_reply,
        "turn2_reply": deliv2_reply,
        "dom_after_turn1": dom1,
        "dom_after_turn2": dom2,
        "fake_stream": audit["fake_stream"],
        "risk_lock": risk_lock,
        "telemetry": tel,
        "elapsed_s": round(time.time() - t0, 1),
    }
    out_file = out_dir / f"{tag}.json"
    out_file.write_text(
        json.dumps(
            {**res, "deliv1_full": deliv1, "deliv2_full": deliv2, "bots_full": bot_data},
            ensure_ascii=False, indent=2,
        ),
        encoding="utf-8",
    )

    pending_ids.append(conv_id)
    lb.save_pending(pending_ids)
    try:
        lb.new_task_draft(c)
    except Exception:
        pass
    for p in (dst1, dst2):
        try:
            os.remove(p)
        except Exception:
            pass

    print(
        f"[MULTITURN B->C] {tag} model={st['model']} conv={conv_id} PASS={passed} "
        f"t1(pre={res['turn1_pre_send_s']}s,up={res['turn1_upload_s']}s,ttfb={res['turn1_ttfb_total_s']}s,tot={res['turn1_elapsed_s']}s) "
        f"t2(pre={res['turn2_pre_send_s']}s,up={res['turn2_upload_s']}s,ttfb={res['turn2_ttfb_total_s']}s,tot={res['turn2_elapsed_s']}s) "
        f"shells={audit['shell_count']} rsids=[{res['turn1_rsid']},{res['turn2_rsid']}] "
        f"dom2_both={dom2.get('all_codes_in_dom')} imgs2={dom2.get('visible_chat_images')}",
        flush=True,
    )
    print(f"  turn2_reply: {deliv2_reply[:240]}", flush=True)
    return res


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--phase", choices=["bt3", "single", "multiturn"], required=True)
    ap.add_argument("--mode", choices=["b_t1_fast", "b_t2"], default="b_t1_fast")
    ap.add_argument("--fixtures", default="B_POS1,C_POS2")
    ap.add_argument("--model", default="seed-lite-7b")
    ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument("--interval", type=float, default=22.0)
    ap.add_argument("--no-semantic-check", action="store_true")
    ap.add_argument("--out-dir", default=str(pathlib.Path(SCRATCH) / "autoread_final"))
    ap.add_argument("--cleanup", choices=["batch", "keep"], default="batch")
    args = ap.parse_args()

    if args.model not in lb.LOW_COST_OK:
        print(f"[COST GUARD] 仅允许低成本模型 {sorted(lb.LOW_COST_OK)}，当前请求 {args.model} 被拦截")
        return 3

    st_ar = ar_get("/status")
    assert st_ar.get("daemon_ok"), f"autoread_daemon 未在线: {st_ar}"

    out_dir = pathlib.Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    c = connect_ready_chat(timeout_s=60.0)
    pending_ids = lb.load_pending()
    results = []
    aborted = False
    try:
        if args.phase == "bt3":
            r = run_bt3_probe(c, args.model, args.interval, out_dir, pending_ids)
            results.append(r)
            aborted = bool(r.get("risk_lock"))
        elif args.phase == "single":
            fks = [x.strip() for x in args.fixtures.split(",") if x.strip()]
            for rnd in range(1, args.rounds + 1):
                for fk in fks:
                    r = run_single_e2e(
                        c, fk, args.model, rnd, args.interval,
                        not args.no_semantic_check, out_dir, pending_ids, ar_mode=args.mode,
                    )
                    results.append(r)
                    if r.get("risk_lock"):
                        aborted = True
                        break
                if aborted:
                    break
        elif args.phase == "multiturn":
            r = run_multiturn_cross_image(c, args.model, args.interval, out_dir, pending_ids, ar_mode=args.mode)
            results.append(r)
            aborted = bool(r.get("risk_lock"))

        if args.cleanup == "batch" and pending_ids and not aborted:
            lb.rate_throttle(max(args.interval, 15.0))
            dr = lb.batch_delete_safe(c, pending_ids)
            print(f"BATCH CLEANUP ids={len(pending_ids)} -> code={(dr or {}).get('code')}", flush=True)
            if (dr or {}).get("code") == 0:
                lb.save_pending([])
    finally:
        c.close()
        sum_file = out_dir / f"summary_{args.phase}_{int(time.time())}.json"
        sum_file.write_text(json.dumps({"phase": args.phase, "aborted": aborted, "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"SUMMARY saved: {sum_file}", flush=True)

    return 4 if aborted else 0


if __name__ == "__main__":
    sys.exit(main())
