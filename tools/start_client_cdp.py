"""以脱离终端 Job 对象的方式启动 CDP 模式的目标客户端（WMI Win32_Process.Create）。

用法（用 env.local.json 里的 python_exe 或任意 Python 3.10+ 运行）：
  python tools/start_client_cdp.py            # 若未运行则启动；已开 CDP 则直接返回 OK
  python tools/start_client_cdp.py --force    # 若已有非 CDP 实例在跑，先关闭再以 CDP 模式重启
"""
import json
import subprocess
import sys
import time
import urllib.request

from paths import APP_EXE, CDP_PORT


def cdp_alive() -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def proc_count() -> int:
    out = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq DoubaoWork.exe", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, timeout=15,
    ).stdout
    return sum(1 for line in out.splitlines() if line.startswith('"DoubaoWork.exe"'))


def wmi_launch(exe: str, args: list[str]) -> int:
    line = f'"{exe}" ' + " ".join(f'"{a}"' for a in args)
    line_esc = line.replace("'", "''")
    ps = (
        "$psi = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0 }; "
        f"$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{{ CommandLine = '{line_esc}'; ProcessStartupInformation = $psi }}; "
        "if ($r.ReturnValue -eq 0) { $r.ProcessId } else { exit 1 }"
    )
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True, text=True, timeout=30,
    )
    if out.returncode != 0:
        raise RuntimeError("WMI Create failed: " + out.stderr.strip())
    return int(out.stdout.strip())


def main() -> int:
    force = "--force" in sys.argv
    restart = "--restart" in sys.argv
    if cdp_alive() and not (force or restart):
        print(f"OK: CDP already listening on {CDP_PORT}")
        return 0
    if proc_count() > 0 and not (force or restart):
        print("WARN: 客户端已在运行但未开启 CDP。请先关闭客户端后重跑，或加 --force 自动关闭重启。")
        return 2
    if proc_count() > 0 or cdp_alive():
        subprocess.run(["taskkill", "/IM", "DoubaoWork.exe", "/F", "/T"], capture_output=True, timeout=30)
        # 等旧进程与 CDP 端口完全释放（最多 20 秒），避免新实例抢不到 19222 调试端口
        for _ in range(20):
            time.sleep(1)
            if proc_count() == 0 and not cdp_alive():
                break
        time.sleep(2)
    pid = wmi_launch(APP_EXE, [f"--remote-debugging-port={CDP_PORT}", "--remote-allow-origins=*"])
    for _ in range(30):
        time.sleep(1)
        if cdp_alive():
            # 再等聊天主界面 target 出现，确保接管句柄可用
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/list", timeout=3) as r:
                    targets = json.loads(r.read().decode("utf-8"))
                if any("page" == t.get("type") and "chat" in t.get("url", "") for t in targets):
                    print(f"OK: launched pid={pid}, CDP and chat target ready on {CDP_PORT}")
                    return 0
            except Exception:
                pass
    # CDP 已活但 chat target 可能尚在加载，报告 CDP 状态供调用方继续轮询
    if cdp_alive():
        print(f"OK: launched pid={pid}, CDP ready on {CDP_PORT} (chat target still loading)")
        return 0
    print("ERR: launched but CDP port not ready in 30s")
    return 1


if __name__ == "__main__":
    sys.exit(main())
