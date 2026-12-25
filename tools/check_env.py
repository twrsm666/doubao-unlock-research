"""完整只读环境与 UI 坐标自检脚本。"""
import os
import sys

from paths import (
    APP_EXE, BIZ_PAK, MOA_MAIN_JS, FRONTEND_LOG, FIXTURES,
    WORK_PROBE, SCRATCH, CDP_PORT, CHAT_TARGET_KEY, MODEL_KEY, MODEL_LABEL,
)
from cdp_helper import CDPClient, list_targets, ensure_probe_handles


def main() -> int:
    print("FILES:", {
        "APP_EXE": os.path.isfile(APP_EXE),
        "BIZ_PAK": os.path.isfile(BIZ_PAK),
        "MOA_MAIN_JS": os.path.isfile(MOA_MAIN_JS),
        "FRONTEND_LOG": os.path.isfile(FRONTEND_LOG),
        "TMP_DIR": os.path.isdir(WORK_PROBE),
        "RESULTS_DIR": os.path.isdir(SCRATCH),
    })
    print("FIXTURES:", {k: os.path.isfile(v) for k, v in FIXTURES.items()})
    chat = next(t for t in list_targets(CDP_PORT) if CHAT_TARGET_KEY in t.get("url", ""))
    c = CDPClient(chat["webSocketDebuggerUrl"], timeout=15)
    try:
        h = ensure_probe_handles(c)
        print("HANDLES:", h)
        assert h and h.get("ok"), f"Handle init failed: {h}"
        st = c.eval_js("""(() => {
            const ci = window.__sg.Q("chatInputStore").getState();
            const cv = window.__sg.Q("chatViewCoreStore").getState();
            const cp = window.__getCommonParams();
            const newTask = [];
            for (const e of document.querySelectorAll("span, div, button")) {
                const t = (e.innerText || "").trim();
                const r = e.getBoundingClientRect();
                if (r.width > 10 && r.height > 8 && r.height < 60 && (t === "新工作任务" || t === "新建任务" || t === "新任务" || t === "本地运行" || t === "云端运行" || /^(Kimi|豆包 2|DeepSeek|Qwen|GLM|MiMo)/.test(t) && t.length < 24)) {
                    newTask.push({ t, x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2), h: Math.round(r.height) });
                }
            }
            return {
                model: ci.modelSelectValueV2,
                effort: ci.reasoningEffortValueV2,
                chatId: cv?.currentChatViewConfig?.chatId || null,
                commonParamKeys: Object.keys(cp || {}),
                hasEditor: !!document.querySelector(".ProseMirror"),
                viewport: [window.innerWidth, window.innerHeight],
                uiButtons: newTask.slice(0, 15),
            };
        })()""")
        print("STATE:", st)
        print("EXPECT_MODEL:", MODEL_KEY, MODEL_LABEL)
        return 0
    finally:
        c.close()


if __name__ == "__main__":
    sys.exit(main())
