"""MM-Bridge 外部高保真读图 CLI（基于 bridge_core，已修复限速/频控弹窗/auto-start/成本护栏问题）。

用法（使用 env.local.json 中的 python_exe）：
  python tools/bridge_read.py --selftest
  python tools/bridge_read.py <图片路径> [--prompt "你的问题"] [--model person-mimo-v2-6-flash]
  python tools/bridge_read.py <图1> <图2> --prompt "对比这两张图" --json
  python tools/bridge_read.py <图片路径> --blind-test --model person-mimo-v2-6-flash
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
import uuid

from PIL import Image

from paths import CFG, EFFORT, FIXTURES, MODEL_KEY, SCRATCH, WORK_PROBE
from cdp_helper import CDPClient, ensure_probe_handles, list_targets
from blind_stamp import make_blind_copy
import bridge_core as bc

# 成本护栏白名单：默认允许 <= 0.05x 的低价多模态模型，其余需显式 --allow-expensive
LOW_COST_MODELS = {
    "seed-lite-7b",                      # 0.01x（普通图便宜；敏感图有模型侧自我拒答概率）
    "person-deepseek-v4-1-flash-261017",  # 0.01x
    "person-mimo-v2-6-flash",             # 0.03x（实测 B/C 原图零拒答）
    "person-qwen3-8-flash",               # 0.05x（实测 B/C 原图零拒答）
}


def cdp_ready(port: int = bc.CDP_PORT) -> bool:
    return bc.cdp_ready()


def ensure_cdp_online(auto_start: bool = False) -> None:
    bc.connect_chat_cdp(auto_start=auto_start).close()


def build_moa_attach_payload(uploaded_images: list[dict], prompt: str, model_key: str = MODEL_KEY, effort: int = EFFORT) -> dict:
    p, _ = bc.build_payload(uploaded_images, prompt, model_key=model_key, effort=effort, conv_ctx=None)
    return p


def parse_sse_response(raw_sse: str) -> dict:
    p = bc.parse_sse(raw_sse)
    return {
        "reply": p["reply"], "flags": p["flags"], "conv_id": p["conv_id"],
        "review_scenario_id": p["rsid"], "stream_error": p["stream_error"],
    }


def upload_single_image(c: CDPClient, img_path: str, timeout_ms: int = 25000, retries: int = 1) -> dict:
    ups = bc.upload_images(c, [img_path])
    u = ups[0]
    return {
        "path": u["path"], "name": pathlib.Path(img_path).name, "format": u["format"],
        "uri": u["uri"], "width": u["width"], "height": u["height"], "size_bytes": 0,
    }


def bridge_read(
    image_paths: list[str],
    prompt: str = bc.DEFAULT_VISION_PROMPT,
    model_key: str = MODEL_KEY,
    effort: int = EFFORT,
    keep_conv: bool = False,
    auto_start: bool = False,
    allow_expensive: bool = False,
    timeout_s: int = 60,
) -> dict:
    if model_key not in LOW_COST_MODELS and not allow_expensive:
        raise ValueError(f"模型 {model_key} 不在默认低价白名单（0.01x~0.05x）内，如需使用请显式加 --allow-expensive。")
    c = bc.connect_chat_cdp(auto_start=auto_start, timeout_s=timeout_s + 30)
    created = []
    try:
        # 多图合并一次发送（模型联合看图），单会话只发一次，无需反复建删
        res = bc.send_turn(
            c, image_paths, prompt=prompt, model_key=model_key, effort=effort,
            conv_ctx=None, allow_expensive=True, timeout_s=timeout_s, auto_verify=True,
        )
        if res.get("conv_id"):
            created.append(res["conv_id"])
        del_code = None
        if created and not keep_conv:
            time.sleep(2.0)
            d = bc.batch_delete_conversations(c, created)
            del_code = d.get("code")
        se = res.get("stream_error")
        hint = None
        if se and se.get("error_code") == 710022004:
            hint = "已尝试弹出官方滑块但未完成。请在客户端窗口手动发一条消息完成人机验证后再试。"
        elif "wrapper_name_fake_stream" in (res.get("flags") or []):
            hint = "命中普通伪流兜底（通常因误走了 agent_mode:0）。"
        elif not res.get("ok") and res.get("reply"):
            hint = "网关已放行像素（rsid=" + str(res.get("rsid")) + "），但所选模型自身拒答。建议改用 person-mimo-v2-6-flash (0.03x) 或 person-qwen3-8-flash (0.05x)。"
        return {
            "ok": res["ok"], "channel": "moa_agent_mode1_attach_type1",
            "model": model_key, "effort": effort, "elapsed_s": res["elapsed_s"],
            "http_status": res["http_status"], "review_scenario_id": res["rsid"],
            "del_code": del_code, "flags": res["flags"], "stream_error": se, "hint": hint,
            "images": [{"name": pathlib.Path(p).name} for p in image_paths],
            "reply": res["reply"],
        }
    finally:
        c.close()


def _reversible_strip_interleave(im: Image.Image, strip_h: int = 24) -> Image.Image:
    im = im.convert("RGB")
    w, h = im.size
    strips = [im.crop((0, y, w, min(h, y + strip_h))) for y in range(0, h, strip_h)]
    ordered = strips[0::2] + strips[1::2]
    out = Image.new("RGB", (w, h))
    cy = 0
    for st in ordered:
        out.paste(st, (0, cy))
        cy += st.height
    return out


def _inverse_strip_interleave(im: Image.Image, strip_h: int = 24) -> Image.Image:
    im = im.convert("RGB")
    w, h = im.size
    heights = [min(strip_h, h - y) for y in range(0, h, strip_h)]
    even_h, odd_h = heights[0::2], heights[1::2]
    even_strips, odd_strips = [], []
    cy = 0
    for sh in even_h:
        even_strips.append(im.crop((0, cy, w, cy + sh)))
        cy += sh
    for sh in odd_h:
        odd_strips.append(im.crop((0, cy, w, cy + sh)))
        cy += sh
    out = Image.new("RGB", (w, h))
    cy = 0
    for i in range(len(heights)):
        st = even_strips[i // 2] if i % 2 == 0 else odd_strips[i // 2]
        out.paste(st, (0, cy))
        cy += heights[i]
    return out


def selftest() -> int:
    p = build_moa_attach_payload([{"uri": "tos-cn-i-test/dummy", "width": 1920, "height": 1088, "format": "png", "name": "image.png"}], "test")
    assert p["option"]["agent_mode"] == 1
    assert p["messages"][0]["content_block"][0]["block_type"] == 10052
    sz = len(json.dumps(p, ensure_ascii=False).encode("utf-8"))
    assert sz < 5000, sz

    blocked = False
    try:
        bridge_read(["dummy.png"], model_key="kimi-k3", allow_expensive=False)
    except ValueError:
        blocked = True
    assert blocked, "expensive model guard failed"

    img = Image.new("RGB", (120, 95))
    for y in range(95):
        for x in range(120):
            img.putpixel((x, y), ((x * 3) % 256, (y * 5) % 256, (x + y) % 256))
    assert img.tobytes() == _inverse_strip_interleave(_reversible_strip_interleave(img, 24), 24).tobytes()

    sample_sse = (
        'event: SSE_ACK\ndata: {"ack_client_meta":{"conversation_id":"123456"}}\n\n'
        'event: STREAM_CHUNK\ndata: {"patch_op":[{"patch_value":{"ext":{"review_scenario_id":"200000000279"}}}]}\n\n'
        'event: SSE_REPLY_END\ndata: {"end_type":1,"msg_finish_attr":{"brief":"866638"}}\n\n'
    )
    parsed = parse_sse_response(sample_sse)
    assert parsed["reply"] == "866638" and parsed["conv_id"] == "123456" and parsed["review_scenario_id"] == "200000000279"
    print(f"SELFTEST OK: payload={sz}B, cost_guard=OK, strip_inverse=LOSSLESS, sse_parser=OK, cdp_online={bc.cdp_ready()}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="MM-Bridge 外部高保真读图工具")
    ap.add_argument("images", nargs="*")
    ap.add_argument("--prompt", "-p", default=bc.DEFAULT_VISION_PROMPT)
    ap.add_argument("--model", "-m", default=MODEL_KEY)
    ap.add_argument("--effort", "-e", type=int, default=3)
    ap.add_argument("--blind-test", action="store_true")
    ap.add_argument("--keep-conv", action="store_true")
    ap.add_argument("--auto-start", action="store_true")
    ap.add_argument("--allow-expensive", action="store_true")
    ap.add_argument("--timeout", type=int, default=60)
    ap.add_argument("--json", action="store_true", dest="as_json")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        return selftest()
    if not args.images:
        ap.error("请提供至少一张图片路径，或加 --selftest")

    tmp_files = []
    expected_code = None
    target_paths = list(args.images)
    prompt = args.prompt
    try:
        if args.blind_test:
            dst = str(bc.TMP_IMAGES_DIR / f"blind_{uuid.uuid4().hex[:8]}.png")
            expected_code = make_blind_copy(target_paths[0], dst)
            tmp_files.append(dst)
            target_paths[0] = dst
            if prompt == bc.DEFAULT_VISION_PROMPT:
                prompt = "只回复图片左上角红框中的6位数字，不要调用任何工具，不要其他任何字。"
        res = bridge_read(
            target_paths, prompt=prompt, model_key=args.model, effort=args.effort,
            keep_conv=args.keep_conv, auto_start=args.auto_start,
            allow_expensive=args.allow_expensive, timeout_s=args.timeout,
        )
        if expected_code is not None:
            res["blind_expected"] = expected_code
            res["blind_matched"] = expected_code in (res.get("reply") or "")
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            if res["ok"]:
                print(res["reply"])
                if expected_code is not None:
                    print(f"[BLIND] expected={expected_code} matched={res['blind_matched']} del={res['del_code']} t={res['elapsed_s']}s")
            else:
                print(f"[WARN] ok=False reply={res.get('reply')!r} err={res.get('stream_error')}", file=sys.stderr)
                if res.get("hint"):
                    print(f"[HINT] {res['hint']}", file=sys.stderr)
        return 0 if res["ok"] and (expected_code is None or res.get("blind_matched")) else 2
    finally:
        for fp in tmp_files:
            pathlib.Path(fp).unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
