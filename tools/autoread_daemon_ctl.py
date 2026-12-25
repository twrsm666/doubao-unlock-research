"""通过 WMI 管理 autoread_daemon 独立守护进程（监听 127.0.0.1:50195，与 50188 按钮服务完全隔离）。

命令：
  python tools/autoread_daemon_ctl.py start
  python tools/autoread_daemon_ctl.py stop
  python tools/autoread_daemon_ctl.py status
  python tools/autoread_daemon_ctl.py install-autostart
  python tools/autoread_daemon_ctl.py uninstall-autostart
"""
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.request

from paths import CFG

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
PID_FILE = ROOT / "state" / "autoread_daemon.pid"
PORT = int(CFG.get("autoread_api_port", 50195))
BASE = f"http://127.0.0.1:{PORT}"


def http_status(timeout: float = 3.0) -> dict | None:
    try:
        with urllib.request.urlopen(BASE + "/status", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def wmi_launch_hidden(exe: str, args: list[str], cwd: str) -> int:
    line = f'"{exe}" ' + " ".join(f'"{a}"' for a in args)
    line_esc = line.replace("'", "''")
    cwd_esc = cwd.replace("'", "''")
    ps = (
        "$psi = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0 }; "
        f"$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{{ CommandLine = '{line_esc}'; CurrentDirectory = '{cwd_esc}'; ProcessStartupInformation = $psi }}; "
        "if ($r.ReturnValue -eq 0) { $r.ProcessId } else { exit 1 }"
    )
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True, text=True, timeout=30,
    )
    if out.returncode != 0:
        raise RuntimeError("WMI launch failed: " + out.stderr.strip())
    return int(out.stdout.strip())


def start() -> dict:
    st = http_status()
    if st and st.get("daemon_ok"):
        return {"ok": True, "already_running": True, "status": st}
    PID_FILE.unlink(missing_ok=True)
    pid = wmi_launch_hidden(sys.executable, [str(HERE / "autoread_daemon.py")], str(ROOT))
    for _ in range(20):
        time.sleep(0.5)
        st = http_status(timeout=2.0)
        if st and st.get("daemon_ok"):
            return {"ok": True, "started_pid": pid, "status": st}
    return {"ok": False, "error": "autoread_daemon 启动后 10 秒内未响应", "pid": pid}


def stop() -> dict:
    st = http_status()
    pids = set()
    if st and st.get("pid"):
        pids.add(int(st["pid"]))
    try:
        j = json.loads(PID_FILE.read_text(encoding="utf-8"))
        if j.get("pid"):
            pids.add(int(j["pid"]))
    except Exception:
        pass
    if not pids:
        return {"ok": True, "already_stopped": True}
    for pid in pids:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=15)
    time.sleep(1.5)
    PID_FILE.unlink(missing_ok=True)
    return {"ok": http_status() is None, "stopped_pids": list(pids)}


def install_autostart() -> dict:
    startup = pathlib.Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    lnk = startup / "mm-autoread-bridge.lnk"
    ps1 = HERE / "start_autoread_silent.ps1"
    py_esc = sys.executable.replace("'", "''")
    here_esc = str(HERE).replace("'", "''")
    ps1.write_text(
        f"$py = '{py_esc}'; "
        f"& $py -c \"import sys; sys.path.insert(0, r'{here_esc}'); import autoread_daemon_ctl; autoread_daemon_ctl.start()\" | Out-Null\n",
        encoding="utf-8-sig",
    )
    lnk_esc = str(lnk).replace("'", "''")
    ps1_esc = str(ps1).replace("'", "''")
    cmd_ps = (
        f"$s = (New-Object -ComObject WScript.Shell).CreateShortcut('{lnk_esc}'); "
        "$s.TargetPath = 'powershell.exe'; "
        f"$s.Arguments = '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File \"{ps1_esc}\"'; "
        f"$s.WorkingDirectory = '{here_esc}'; "
        "$s.WindowStyle = 7; $s.Save()"
    )
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd_ps], capture_output=True, timeout=20)
    return {"ok": lnk.exists(), "shortcut": str(lnk)}


def uninstall_autostart() -> dict:
    startup = pathlib.Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    lnk = startup / "mm-autoread-bridge.lnk"
    if lnk.exists():
        lnk.unlink()
    return {"ok": not lnk.exists(), "shortcut": str(lnk)}


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "start":
        print(json.dumps(start(), ensure_ascii=False, indent=2))
    elif cmd == "stop":
        print(json.dumps(stop(), ensure_ascii=False, indent=2))
    elif cmd == "install-autostart":
        print(json.dumps(install_autostart(), ensure_ascii=False, indent=2))
    elif cmd == "uninstall-autostart":
        print(json.dumps(uninstall_autostart(), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(http_status() or {"daemon_ok": False}, ensure_ascii=False, indent=2))
