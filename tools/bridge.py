"""MM-Bridge 统一命令行入口。

常用命令（用 env.local.json 的 python_exe 执行）：
  # 守护服务管理（用于主会话直通与界面按钮）
  python tools/bridge.py start                 # 启动常驻桥服务并注入界面按钮
  python tools/bridge.py stop                  # 停止守护服务（不影响客户端）
  python tools/bridge.py status                # 查看桥服务、CDP 和当前 UI 状态

  # 主会话原图直通（原图直接进入会话，主模型直接看图，界面实时显示）
  python tools/bridge.py send <图1> [图2...] --prompt "你的问题"
      # 默认 mode=auto：当前已是本桥创建的 MOA 会话 -> 直接续发；否则新建纯 MOA 会话并在界面打开它。
      # --model auto（默认）：优先用你界面当前选的模型（若在实测不拒答白名单内），否则用 MiMo 0.03x。
      # 也可显式指定：--model person-mimo-v2-6-flash / person-qwen3-8-flash / person-kimi-k3-2-flash

  # 外部后台批量识图（不占主会话；自动限速 + 测完一次性批量删除会话）
  python tools/bridge.py read <图1> [图2...] --prompt "详细描述图片" [--model person-mimo-v2-6-flash]
  python tools/bridge.py blind <图片> [--model seed-lite-7b]      # 盲测数字校验
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
import urllib.request

import bridge_core as bc
from bridge_daemon_ctl import start as start_daemon, stop as stop_daemon, http_status, PORT


def post_api(path: str, body: dict, timeout: int = 240) -> dict:
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}{path}",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def cmd_send(args) -> int:
    st = http_status()
    if not st:
        ds = start_daemon()
        if not ds.get("ok"):
            print(json.dumps({"ok": False, "error": "桥守护服务启动失败", "detail": ds}, ensure_ascii=False))
            return 2
    res = post_api("/send", {
        "images": [str(pathlib.Path(p).resolve()) for p in args.images],
        "prompt": args.prompt or bc.DEFAULT_VISION_PROMPT,
        "model": args.model,
        "mode": args.mode,
        "strict_current": args.strict_current,
        "allow_expensive": args.allow_expensive,
    })
    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        if res.get("ok"):
            tag = "已直发到当前会话" if not res.get("is_new_conversation") else "已新建 MOA 直通会话"
            print(f"[{tag}] 模型={res.get('model')} 耗时={res.get('elapsed_s')}s rsid={res.get('rsid')} 界面已打开={res.get('opened_in_ui')}")
            print(res.get("reply", ""))
        else:
            print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


def cmd_read(args) -> int:
    """外部后台独立识图（批量复用一个后台会话续发以省流降风控，测完一次性删除）。"""
    c = bc.connect_chat_cdp(auto_start=True)
    created = []
    out = []
    try:
        conv_ctx = None
        for i, p in enumerate(args.images):
            res = bc.send_turn(
                c,
                [str(pathlib.Path(p).resolve())],
                prompt=args.prompt or bc.DEFAULT_VISION_PROMPT,
                model_key=args.model,
                effort=args.effort,
                conv_ctx=None,  # 每张独立上下文，避免上一张干扰当前图分析
                allow_expensive=args.allow_expensive,
            )
            if res.get("conv_id"):
                created.append(res["conv_id"])
            res["image"] = str(p)
            res.pop("context", None)
            out.append(res)
            print(json.dumps({k: res[k] for k in ("ok", "image", "model", "reply", "elapsed_s", "stream_error")}, ensure_ascii=False) if not args.as_json else "", flush=True)
    finally:
        time.sleep(3)
        if created and not args.keep_conv:
            del_res = bc.batch_delete_conversations(c, created)
            if not args.as_json:
                print(f"[清理] 一次性批量删除后台会话 {len(created)} 个，返回 code={del_res.get('code')}", file=sys.stderr)
        c.close()
    if args.as_json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if all(r.get("ok") for r in out) else 2


def cmd_blind(args) -> int:
    import uuid
    tmp_dir = bc.TMP_IMAGES_DIR
    c = bc.connect_chat_cdp(auto_start=True)
    created = []
    try:
        results = []
        for i, p in enumerate(args.images):
            dst = tmp_dir / f"blind_{uuid.uuid4().hex[:8]}.png"
            code = bc.make_blind_copy(str(pathlib.Path(p).resolve()), str(dst))
            res = bc.send_turn(
                c, [str(dst)],
                prompt="只回复图片左上角红框中的6位数字，不要调用任何工具，不要其他任何字。",
                model_key=args.model, effort=args.effort, conv_ctx=None,
                allow_expensive=args.allow_expensive,
            )
            if res.get("conv_id"):
                created.append(res["conv_id"])
            dst.unlink(missing_ok=True)
            matched = code in (res.get("reply") or "")
            item = {
                "image": str(p), "model": args.model, "expected": code, "reply": res.get("reply"),
                "matched": matched, "ok": res.get("ok"), "rsid": res.get("rsid"), "elapsed_s": res.get("elapsed_s"),
            }
            results.append(item)
            print(f"[BLIND] model={args.model} expected={code} matched={matched} reply={str(res.get('reply'))[:80]!r} t={res.get('elapsed_s')}s", flush=True)
    finally:
        time.sleep(3)
        if created:
            bc.batch_delete_conversations(c, created)
        c.close()
    if args.as_json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if all(r["matched"] for r in results) else 2


def main() -> int:
    ap = argparse.ArgumentParser(description="MM-Bridge 统一工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("start", help="启动常驻桥服务")
    sub.add_parser("stop", help="停止常驻桥服务")
    sub.add_parser("status", help="查看状态")

    p_send = sub.add_parser("send", help="主会话原图直通（当前模型直接收原图）")
    p_send.add_argument("images", nargs="+")
    p_send.add_argument("--prompt", "-p", default="")
    p_send.add_argument("--model", "-m", default="auto", help="auto 或具体 model key（默认 auto：优先白名单内 UI 模型，否则 MiMo 0.03x）")
    p_send.add_argument("--mode", choices=["auto", "current", "new"], default="auto")
    p_send.add_argument("--strict-current", action="store_true", help="严格限定必须发进当前会话，非 MOA 会话则报错")
    p_send.add_argument("--allow-expensive", action="store_true")
    p_send.add_argument("--json", action="store_true", dest="as_json")

    p_read = sub.add_parser("read", help="外部后台独立会话批量识图（自动限速与批量清理）")
    p_read.add_argument("images", nargs="+")
    p_read.add_argument("--prompt", "-p", default=bc.DEFAULT_VISION_PROMPT)
    p_read.add_argument("--model", "-m", default="person-mimo-v2-6-flash", help="默认 person-mimo-v2-6-flash (0.03x，实测 B/C 无模型侧拒答)；普通图可用 seed-lite-7b (0.01x)")
    p_read.add_argument("--effort", type=int, default=3)
    p_read.add_argument("--keep-conv", action="store_true")
    p_read.add_argument("--allow-expensive", action="store_true")
    p_read.add_argument("--json", action="store_true", dest="as_json")

    p_blind = sub.add_parser("blind", help="外部后台盲测数字校验")
    p_blind.add_argument("images", nargs="+")
    p_blind.add_argument("--model", "-m", default="person-mimo-v2-6-flash")
    p_blind.add_argument("--effort", type=int, default=3)
    p_blind.add_argument("--allow-expensive", action="store_true")
    p_blind.add_argument("--json", action="store_true", dest="as_json")

    args = ap.parse_args()
    if args.cmd == "start":
        print(json.dumps(start_daemon(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "stop":
        print(json.dumps(stop_daemon(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "status":
        st = http_status()
        print(json.dumps({"daemon": st or {"daemon_ok": False}, "cdp_online": bc.cdp_ready()}, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "send":
        return cmd_send(args)
    if args.cmd == "read":
        return cmd_read(args)
    if args.cmd == "blind":
        return cmd_blind(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
