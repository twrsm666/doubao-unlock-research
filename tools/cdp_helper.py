import base64, hashlib, json, os, socket, struct, urllib.request

class CDPClient:
    def __init__(self, ws_url: str, timeout: float = 15.0):
        # ws://host:port/path
        rest = ws_url.split("ws://", 1)[1]
        hostport, path = rest.split("/", 1)
        host, port = hostport.split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\n"
            f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.sock.recv(4096)
        self._buf = buf.split(b"\r\n\r\n", 1)[1]
        self._id = 0
        self.events = []

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("ws closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _send_frame(self, text: str):
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        hdr = bytearray([0x81])
        ln = len(payload)
        if ln < 126:
            hdr.append(0x80 | ln)
        elif ln < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack("!H", ln)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack("!Q", ln)
        hdr += mask
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(hdr) + masked)

    def _recv_frame(self) -> str:
        while True:
            b1, b2 = self._recv_exact(2)
            op = b1 & 0x0F
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", self._recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._recv_exact(8))[0]
            data = self._recv_exact(ln)
            if op == 1:
                return data.decode("utf-8", "replace")
            if op == 8:
                raise EOFError("ws close frame")

    def call(self, method: str, params: dict = None):
        self._id += 1
        cid = self._id
        self._send_frame(json.dumps({"id": cid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self._recv_frame())
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg.get("result", {})
            self.events.append(msg)

    def eval_js(self, expr: str, await_promise: bool = True):
        r = self.call("Runtime.evaluate", {
            "expression": expr, "returnByValue": True, "awaitPromise": await_promise
        })
        if "exceptionDetails" in r:
            raise RuntimeError(json.dumps(r["exceptionDetails"], ensure_ascii=False))
        return r.get("result", {}).get("value")

    def close(self):
        self.sock.close()

def list_targets(port: int = 19222):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


def ensure_probe_handles(c: CDPClient) -> dict:
    """在聊天页上下文自动探测并挂载 window.__probeReq / window.__sg / window.__getCommonParams。"""
    return c.eval_js("""(() => {
        if (!window.__probeReq) {
            const chunks = window["chunk_@flow-web/desktop"];
            if (!chunks) return { ok: false, reason: "no_webpack_chunk" };
            let req;
            chunks.push([[Math.random().toString(36).slice(2)], {}, (r) => { req = r; }]);
            window.__probeReq = req;
        }
        const req = window.__probeReq;
        let sgId = null, gcpId = null;
        if (!window.__sg || typeof window.__sg.Q !== "function") {
            for (const id of Object.keys(req.m || {})) {
                try {
                    const src = String(req.m[id]);
                    if (src.includes("chat-ioc-manager: store ")) {
                        const mod = req(id);
                        if (mod && typeof mod.Q === "function") {
                            window.__sg = mod;
                            sgId = id;
                            break;
                        }
                    }
                } catch {}
            }
        }
        if (typeof window.__getCommonParams !== "function") {
            for (const id of Object.keys(req.m || {})) {
                try {
                    const src = String(req.m[id]);
                    if (src.includes("getCommonParams") && src.includes("uniParamsManager")) {
                        const mod = req(id);
                        if (mod && typeof mod.getCommonParams === "function") {
                            window.__getCommonParams = () => mod.getCommonParams();
                            gcpId = id;
                            break;
                        }
                    }
                } catch {}
            }
        }
        if (typeof window.__getCommonParams !== "function") {
            try {
                const py = req("Py");
                if (py?.v?.()?.getCommonParams) {
                    window.__getCommonParams = () => py.v().getCommonParams();
                    gcpId = "Py";
                }
            } catch {}
        }
        return {
            ok: !!(window.__probeReq && window.__sg && typeof window.__sg.Q === "function" && typeof window.__getCommonParams === "function"),
            sgId,
            gcpId,
        };
    })()""")
