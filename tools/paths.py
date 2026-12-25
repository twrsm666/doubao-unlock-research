"""统一路径与环境绑定（公开版：零硬编码个人路径）。

查找顺序：
  1. 环境变量 MM_BRIDGE_ENV_PATH 指向的 JSON 文件
  2. 从本文件所在目录向上最多 5 级查找 env.local.json
  3. 找不到时使用基于 LOCALAPPDATA / Path.home() / sys.executable 动态计算的通用默认值

复制 env.example.json 为 env.local.json 后按需修改即可覆盖任意字段。
"""
from __future__ import annotations

import json
import os
import pathlib
import sys

_HERE = pathlib.Path(__file__).resolve()


def _locate_env() -> pathlib.Path | None:
    env_var = os.environ.get("MM_BRIDGE_ENV_PATH")
    if env_var and pathlib.Path(env_var).is_file():
        return pathlib.Path(env_var).resolve()
    cur = _HERE.parent
    for _ in range(6):
        cand = cur / "env.local.json"
        if cand.is_file():
            return cand.resolve()
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


_ENV_PATH = _locate_env()
ROOT = _ENV_PATH.parent if _ENV_PATH else _HERE.parent.parent

_local_app = pathlib.Path(os.environ.get("LOCALAPPDATA") or (pathlib.Path.home() / "AppData" / "Local"))
_app_dir = _local_app / "DoubaoWork" / "Application" / "app"
_log_dir = _local_app / "DoubaoWork" / "User Data" / "sdk_storage" / "log"
_logs = sorted(_log_dir.glob("saman_frontend_*.log")) if _log_dir.is_dir() else []

DEFAULTS = {
    "project_root": str(ROOT),
    "app_dir": str(_app_dir),
    "app_exe": str(_app_dir / "DoubaoWork.exe"),
    "moa_main_js": str(_app_dir / "local_webcontents" / "apps" / "entry-moa" / "main.js"),
    "biz_pak": str(_app_dir / "local_webcontents" / "biz" / "biz.pak"),
    "frontend_log": str(_logs[-1]) if _logs else "",
    "work_dir": str(pathlib.Path.home() / "DoubaoWork"),
    "tmp_dir": str(ROOT / "runtime_tmp"),
    "python_exe": sys.executable,
    "api_origin": "https://www.doubao.com",
    "chat_target_key": "doubaowork-chat",
    "default_bot_id": "7338286299411103781",
    "cdp_port": 19222,
    "default_model_key": "seed-lite-7b",
    "default_model_label": "豆包 2.1 Lite",
    "default_reasoning_effort": 3,
    "protected_conversation_ids": [],
    "bridge_min_interval_s": 15.0,
    "autoread_api_port": 50195,
    "bridge_api_port": 50188,
    "moa_report_fn_anchor": "",
    "v1_text_receipt_js": "",
    "fixtures": {
        "A_NEG": str(ROOT / "fixtures" / "sample_a.png"),
        "B_POS1": str(ROOT / "fixtures" / "sample_b.png"),
        "C_POS2": str(ROOT / "fixtures" / "sample_c.png"),
    },
}

CFG = dict(DEFAULTS)
if _ENV_PATH is not None:
    with open(_ENV_PATH, "r", encoding="utf-8") as _f:
        CFG.update(json.load(_f))

PROJECT_ROOT = ROOT
PROTECTED_CONV_IDS = [str(x) for x in CFG.get("protected_conversation_ids", [])]

RESULTS_DIR = ROOT / "results"
TMP_DIR = CFG["tmp_dir"]
SCRATCH = str(RESULTS_DIR)
WORK_PROBE = str(TMP_DIR)

APP_EXE = CFG["app_exe"]
APP_DIR = CFG["app_dir"]
BIZ_PAK = CFG["biz_pak"]
MOA_MAIN_JS = CFG["moa_main_js"]
FRONTEND_LOG = CFG["frontend_log"]
PYTHON_EXE = CFG["python_exe"]
API_ORIGIN = CFG["api_origin"]
CHAT_TARGET_KEY = CFG["chat_target_key"]
BOT_ID = str(CFG["default_bot_id"])
CDP_PORT = int(CFG["cdp_port"])
MODEL_KEY = CFG["default_model_key"]
MODEL_LABEL = CFG["default_model_label"]
EFFORT = int(CFG["default_reasoning_effort"])
FIXTURES = CFG["fixtures"]
