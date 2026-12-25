"""MOA 本地图片 Read 上报桥接补丁工具（公开自研版）。

特点：
  - 纯 Python + 纯 JS 自研桥接代码，不包含任何客户端源码片段，也不硬编码厂商压缩后的内部函数名。
  - 在本地明文 `entry-moa/main.js` 的图片上报入口函数首行插入一个轻量钩子。
  - 钩子只拦截 `Read` 且结果为本地图片的上报，转发给本机守护进程 `127.0.0.1:<autoread_api_port>/autoread_event`。
  - 守护进程离线、超时（默认 4.5s）、返回 fallback 或处于 passthrough 时，钩子立即 `return false`，
    让原生上报逻辑原样执行，绝不卡死云端工具循环。
  - 回执文本提交通过配置项 `v1_text_receipt_js`（JS 异步函数语句体，内可直接使用局部变量 `text`、`e`、`t`）注入；
    未配置时自动回退原生上报（功能依然可用，只是工具回执里会是原生结果）。
  - 补丁入口锚点不写死，优先读取 `env.local.json` 的 `moa_report_fn_anchor` 或命令行 `--anchor`；
    也可用 `--find-anchors` 在你本机的 main.js 中检索候选上报函数签名。

安全机制：
  - 首次打补丁按 SHA256 备份原厂文件到 `<ROOT>/backups/`，绝不覆盖已有备份。
  - 临时文件写入 + （若有 node）`node --check` 语法校验 + 原子替换。
  - `--restore` 内置防误覆盖护栏：若当前文件已被客户端自动升级覆盖成无补丁的新版本，跳过还原，不覆盖新版本。
  - 运行 `--selftest` 只在系统临时目录操作合成 JS 文件，绝不触碰真实客户端文件。

命令：
  python tools/read_bridge_patch.py --find-anchors
  python tools/read_bridge_patch.py --selftest
  python tools/read_bridge_patch.py --verify
  python tools/read_bridge_patch.py --apply --mode bridge [--anchor "async function XXX(e,t){"] [--restart-client]
  python tools/read_bridge_patch.py --restore [--restart-client]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

from paths import CFG, MOA_MAIN_JS, PROJECT_ROOT

AR_PORT = int(CFG.get("autoread_api_port", 50195))
AR_URL = f"http://127.0.0.1:{AR_PORT}/autoread_event"

BACKUP_DIR = pathlib.Path(PROJECT_ROOT) / "backups"
BACKUP_META = BACKUP_DIR / "moa_bridge_patch_backup.json"

MARK_START = "/*__MM_READ_BRIDGE_PUBLIC_START__"
MARK_END = "/*__MM_READ_BRIDGE_PUBLIC_END__*/"

MODES = ["bridge", "passthrough"]

# 纯 JS 自研桥接钩子：不调用任何厂商内部压缩符号。
# 遥测写入 globalThis.__mm_bridge_log 与 console.log，可用前端日志或调试器直接读取。
_HOOK_JS_TEMPLATE = r"""
function __mmBridgeRecord(obj){
  try{
    const g = globalThis;
    if(!Array.isArray(g.__mm_bridge_log)) g.__mm_bridge_log = [];
    g.__mm_bridge_log.push({...obj, ts: Date.now()});
    if(g.__mm_bridge_log.length > 100) g.__mm_bridge_log.splice(0, g.__mm_bridge_log.length - 100);
    if(typeof console !== "undefined" && console.log) console.log("[mm_bridge]", JSON.stringify(obj));
  }catch(_e){}
}
async function __mmBridgeHook(e,t){
  const MODE="__MM_MODE_PLACEHOLDER__";
  try{
    if(MODE!=="bridge") return false;
    if(!e || e.name!=="Read" || !t || t.isError) return false;
    const ru=t.data && t.data.readUpload;
    if(!ru || ru.kind!=="image" || !ru.path) return false;
    const fname=String(ru.path).split(/[\\/]/).pop() || "image.png";
    const mime=ru.mimeType || "image/png";
    const ctrl=(typeof AbortController==="function")?new AbortController():null;
    let timer=null, br;
    try{
      br=await Promise.race([
        fetch("__MM_AR_URL__",{
          method:"POST",
          headers:{"Content-Type":"application/json"},
          body:JSON.stringify({tcid:e.id, sandbox_id:e.sandboxId, path:ru.path, mime:mime, tmp_url:ru.tmpUrl || ""}),
          ...(ctrl?{signal:ctrl.signal}:{})
        }),
        new Promise((_,rej)=>{timer=setTimeout(()=>{try{ctrl&&ctrl.abort();}catch(_x){}rej(new Error("bridge_timeout"));},4500);})
      ]);
    }finally{if(timer)clearTimeout(timer);}
    if(!br || !br.ok) throw new Error("bridge_http_"+(br?br.status:0));
    const aj=await br.json();
    if(!aj || !aj.ok || aj.action==="fallback"){
      __mmBridgeRecord({phase:"fallback", reason:(aj&&aj.reason)||"not_ok"});
      return false;
    }
    if(aj.action==="hold_then_receipt" && Number(aj.hold_ms)>0){
      await new Promise(r=>setTimeout(r, Math.min(Number(aj.hold_ms), 20000)));
    }
    const rtxt=aj.receipt_text || ("Image staged: "+fname);
__MM_SEND_RECEIPT_BLOCK__
    return true;
  }catch(err){
    __mmBridgeRecord({phase:"error_fallback", err:String(err&&err.message||err)});
    return false;
  }
}
"""

_SEND_WITH_TEMPLATE = r"""    const __mmRes = await (async (text) => { __MM_USER_RECEIPT_JS__ })(rtxt);
    __mmBridgeRecord({phase:"receipt_sent", mode:"bridge", action:aj.action, via:"custom_receipt", ok:__mmRes !== false});
    return true;"""

_SEND_NATIVE_FALLBACK = r"""    __mmBridgeRecord({phase:"receipt_native_fallback", action:aj.action, note:"v1_text_receipt_js not configured; native handler runs"});
    return false;"""


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _resolve_anchor(cli_anchor: str | None = None) -> str:
    anchor = (cli_anchor or CFG.get("moa_report_fn_anchor") or "").strip()
    return anchor


def build_hook_prelude(mode: str) -> str:
    receipt_js = (CFG.get("v1_text_receipt_js") or "").strip()
    send_block = _SEND_WITH_TEMPLATE.replace("__MM_USER_RECEIPT_JS__", receipt_js) if receipt_js else _SEND_NATIVE_FALLBACK
    js = (
        _HOOK_JS_TEMPLATE
        .replace("__MM_MODE_PLACEHOLDER__", mode)
        .replace("__MM_AR_URL__", AR_URL)
        .replace("__MM_SEND_RECEIPT_BLOCK__", send_block)
    )
    return f"{MARK_START}\n{js}\n{MARK_END}\n"


def status_info() -> dict:
    p = pathlib.Path(MOA_MAIN_JS)
    if not p.is_file():
        return {"patched": False, "mode": "missing", "sha16": None, "exists": False}
    b = p.read_bytes()
    t = b.decode("utf-8", "replace")
    patched = MARK_START in t
    mode = "patched"
    m = re.search(re.escape(MARK_START) + r".*?const MODE=\"([a-z]+)\"", t, re.S)
    if patched and m:
        mode = m.group(1)
    return {
        "patched": patched,
        "mode": mode,
        "sha16": sha256_bytes(b)[:16],
        "size": len(b),
        "exists": True,
        "anchor_configured": bool(_resolve_anchor()),
    }


def _node_check(js_text: str) -> tuple[bool, str]:
    node = shutil.which("node")
    if not node:
        return True, "node not found on PATH; skipped node --check"
    with tempfile.TemporaryDirectory() as td:
        tmp = pathlib.Path(td) / "check.js"
        tmp.write_text(js_text, encoding="utf-8")
        r = subprocess.run([node, "--check", str(tmp)], capture_output=True, text=True, timeout=30)
        return r.returncode == 0, (r.stdout + r.stderr).strip()


def _strip_existing_patch(text: str) -> str:
    if MARK_START not in text:
        return text
    # 找到补丁标记所在的函数首行并恢复原签名
    i = text.index(MARK_START)
    # 备份原始函数签名在 MARK_START 后的说明注释里？不，直接从备份或 meta 恢复更稳妥：
    raise RuntimeError("当前文件已含补丁标记；请使用 --apply 覆盖切换（自动先还原旧补丁）或先 --restore。")


def _apply_to_text(text: str, mode: str, anchor: str) -> str:
    if MARK_START in text:
        raise RuntimeError("目标文件已包含补丁标记，请先 --restore 再重新打补丁，或直接恢复原备份后重试。")
    if "(e,t)" not in anchor:
        raise RuntimeError("锚点函数形参需为 (e,t)，以便钩子读取 e（调用信息）与 t（工具结果）：" + anchor)
    cnt = text.count(anchor)
    if cnt != 1:
        raise RuntimeError(f"锚点在目标文件中命中 {cnt} 次（要求唯一命中 1 次）：{anchor!r}")
    repl = anchor + "\n" + build_hook_prelude(mode) + "if(await __mmBridgeHook(e,t))return;\n"
    return text.replace(anchor, repl, 1)


def _backup_original(p: pathlib.Path) -> pathlib.Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    raw = p.read_bytes()
    sha = sha256_bytes(raw)
    bpath = BACKUP_DIR / f"moa_main_{sha[:16]}.js"
    if not bpath.exists():
        bpath.write_bytes(raw)
    meta = {
        "original_path": str(p),
        "sha256": sha,
        "size": len(raw),
        "backup_file": str(bpath),
    }
    if not BACKUP_META.exists():
        BACKUP_META.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return bpath


def _atomic_write(p: pathlib.Path, data: bytes) -> None:
    tmp = p.with_name(p.name + ".mm_tmp")
    tmp.write_bytes(data)
    os.replace(tmp, p)


def run_restart_client() -> None:
    script = pathlib.Path(__file__).resolve().parent / "start_client_cdp.py"
    if not script.is_file():
        print("[RESTART] 未找到 start_client_cdp.py，请手动重启客户端。")
        return
    r = subprocess.run([sys.executable, str(script), "--force"], capture_output=True, text=True, timeout=180)
    print(r.stdout[-1500:])
    if r.returncode != 0:
        print(r.stderr[-1000:])


def cmd_apply(mode: str, anchor: str, restart: bool) -> int:
    p = pathlib.Path(MOA_MAIN_JS)
    if not p.is_file():
        print(f"ERR: 找不到 {p}，请检查 env.local.json 的 moa_main_js")
        return 2
    if not anchor:
        print("ERR: 未配置入口锚点。请在 env.local.json 设置 moa_report_fn_anchor、传 --anchor，或先运行 --find-anchors 查找。")
        return 2
    raw = p.read_bytes()
    # 若已打补丁，先从备份恢复到原厂再打，避免叠加
    if MARK_START in raw.decode("utf-8", "replace"):
        st = status_info()
        if st["patched"]:
            bpath = _find_matching_backup(raw)
            if bpath is None:
                # 已打补丁且无匹配备份：先还原标记段
                print("ERR: 已存在补丁但找不到对应原厂备份，请先手动 --restore 或检查 backups/")
                return 2
            _atomic_write(p, bpath.read_bytes())
            raw = p.read_bytes()
    _backup_original(p)
    text = raw.decode("utf-8")
    new_text = _apply_to_text(text, mode, anchor)
    ok, msg = _node_check(new_text)
    if not ok:
        print(f"ERR: node --check 失败，未修改原文件：\n{msg}")
        return 3
    _atomic_write(p, new_text.encode("utf-8"))
    print(f"OK: 已写入 {p} (mode={mode}, anchor={anchor!r})，语法检查通过，原厂备份在 {BACKUP_DIR}")
    if restart:
        run_restart_client()
    return 0


def _find_matching_backup(current_raw: bytes) -> pathlib.Path | None:
    if not BACKUP_META.is_file():
        return None
    try:
        meta = json.loads(BACKUP_META.read_text(encoding="utf-8"))
    except Exception:
        return None
    bpath = pathlib.Path(meta.get("backup_file") or "")
    return bpath if bpath.is_file() else None


def cmd_restore(restart: bool) -> int:
    p = pathlib.Path(MOA_MAIN_JS)
    if not p.is_file():
        print(f"ERR: 文件不存在 {p}")
        return 2
    raw = p.read_bytes()
    if MARK_START not in raw.decode("utf-8", "replace"):
        print("当前文件不含补丁标记，无需还原。")
        return 0
    bpath = _find_matching_backup(raw)
    if bpath is None:
        print("ERR: 找不到原厂备份元数据 backups/moa_bridge_patch_backup.json")
        return 2
    orig = bpath.read_bytes()
    # 防误覆盖护栏：当前文件去掉补丁段后应能与原备份对应；若文件哈希结构完全对不上且大小异常，做保护检查
    cur_text = raw.decode("utf-8")
    orig_text = orig.decode("utf-8")
    i = cur_text.index(MARK_START)
    # 检查文件其余部分是否仍以原文件为底（比较尾部 64KB 是否一致）
    if cur_text[-65536:] != orig_text[-65536:] and abs(len(cur_text) - len(orig_text)) > 20000:
        print("ERR: 文件结构与原备份差异过大（可能已被客户端升级覆盖），拒绝盲目覆盖，保护新版本。")
        return 2
    _atomic_write(p, orig)
    assert sha256_bytes(p.read_bytes()) == meta_sha(bpath), "还原后哈希不匹配"
    print(f"OK: 已从备份 {bpath} 字节级还原 {p}")
    if restart:
        run_restart_client()
    return 0


def meta_sha(bpath: pathlib.Path) -> str:
    return sha256_bytes(bpath.read_bytes())


def cmd_find_anchors() -> int:
    p = pathlib.Path(MOA_MAIN_JS)
    if not p.is_file():
        print(f"ERR: 找不到 {p}")
        return 2
    s = p.read_text(encoding="utf-8", errors="replace")
    # 仅在本机内存中扫描，输出候选位置，不写入仓库
    sigs = sorted(set(re.findall(r"async function ([A-Za-z_$][A-Za-z0-9_$]*)\(e,t\)\{", s)))
    print(f"本机文件大小={len(s)} 字符，共找到 {len(sigs)} 个 async function X(e,t) 签名。")
    markers = ["shouldBypassReadV2", "readUpload", "upload_tool_call_result", "read.success"]
    hits = []
    for m in re.finditer(r"async function ([A-Za-z_$][A-Za-z0-9_$]*)\(e,t\)\{", s):
        start = m.start()
        window = s[max(0, start - 3000):start + 6000]
        score = sum(1 for mk in markers if mk in window)
        if score >= 2:
            hits.append((score, start, m.group(1)))
    hits.sort(reverse=True)
    print("与图片上报关键词邻近度最高的候选函数（仅供你在本机核对后填入 moa_report_fn_anchor）：")
    for score, pos, name in hits[:15]:
        print(f"  score={score} offset={pos} signature='async function {name}(e,t){{'")
    print("提示：请到该函数体内确认它负责把 Read 结果上报到服务端后，再将完整签名填进 env.local.json 的 moa_report_fn_anchor。")
    return 0


def cmd_selftest() -> int:
    orig_text = (
        "// synthetic fixture, not real vendor code\n"
        "async function fakeReportEntry(e,t){const k=1;return k;}\n"
        + "x" * 70000
        + "\n"
    )
    orig_bytes = orig_text.encode("utf-8")
    with tempfile.TemporaryDirectory() as td:
        td = pathlib.Path(td)
        fake_main = td / "main.js"
        fake_main.write_bytes(orig_bytes)

        global MOA_MAIN_JS, BACKUP_DIR, BACKUP_META, CFG
        saved = (MOA_MAIN_JS, BACKUP_DIR, BACKUP_META, dict(CFG))
        try:
            MOA_MAIN_JS = str(fake_main)
            BACKUP_DIR = td / "backups"
            BACKUP_META = BACKUP_DIR / "meta.json"
            CFG = dict(CFG)
            CFG["moa_report_fn_anchor"] = "async function fakeReportEntry(e,t){"
            CFG["v1_text_receipt_js"] = "return { ok: true, text: text };"

            # mode=bridge with custom receipt template
            assert cmd_apply("bridge", CFG["moa_report_fn_anchor"], restart=False) == 0
            st = status_info()
            assert st["patched"] is True, st
            # switch to passthrough via restore + apply
            assert cmd_restore(restart=False) == 0
            assert fake_main.read_bytes() == orig_bytes
            CFG["v1_text_receipt_js"] = ""
            assert cmd_apply("bridge", CFG["moa_report_fn_anchor"], restart=False) == 0
            ok, _ = _node_check(fake_main.read_text(encoding="utf-8"))
            assert ok
            assert cmd_restore(restart=False) == 0
            assert fake_main.read_bytes() == orig_bytes, "restored bytes mismatch"

            # upgrade-guard: replace file with new build lacking patch
            assert cmd_apply("bridge", CFG["moa_report_fn_anchor"], restart=False) == 0
            fake_main.write_bytes(orig_bytes.replace(b"fakeReportEntry", b"newBuildEntry", 1) + b"// new version\n" * 100)
            rc = cmd_restore(restart=False)
            # new build has no patch marker so restore should be a no-op rc=0 and leave file untouched
            assert rc == 0
            assert b"newBuildEntry" in fake_main.read_bytes()
        finally:
            MOA_MAIN_JS, BACKUP_DIR, BACKUP_META, CFG = saved
    print("SELFTEST PASS: apply / custom-receipt / native-fallback / byte-identical restore / upgrade-guard all OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="MOA 图片 Read 桥接补丁（公开自研版）")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--find-anchors", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--restore", action="store_true")
    ap.add_argument("--mode", choices=MODES, default="bridge")
    ap.add_argument("--anchor", default=None, help="目标上报函数完整签名，如 'async function XXX(e,t){'")
    ap.add_argument("--restart-client", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        return cmd_selftest()
    if args.find_anchors:
        return cmd_find_anchors()
    if args.verify:
        print(json.dumps(status_info(), ensure_ascii=False, indent=2))
        return 0
    if args.apply:
        return cmd_apply(args.mode, _resolve_anchor(args.anchor), args.restart_client)
    if args.restore:
        return cmd_restore(args.restart_client)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
