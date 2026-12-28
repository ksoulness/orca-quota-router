#!/usr/bin/env python3
"""FreeCode Desktop relay bridge for Magpie (item 666).

Exposes an Anthropic-Messages-compatible endpoint on 127.0.0.1:18080 (override
via FREECODE_BRIDGE_PORT) and forwards to the FreeCode Desktop local relay.

Why: Magpie's `freecode` provider comes from the third-party plugin
`github:LuckerYan/magpie-plugin-freecode` (a separate sign-in). The owner wants
the fcwb-DeepSeek freecode leg to run through the official FreeCode Desktop
relay instead.

The Desktop relay only speaks POST /v1/messages, and its gateway rejects
requests that do not carry the bundled-engine identity headers
(user-agent opencode/<channel>/<ver>/desktop + x-freecode-conversation +
x-freecode-conversation-created-at) - the same headers dsh-freecode-connect
adds. This bridge adds them.

Relay origin + relay key are re-read from the Desktop's opencode.json when
the file changes (mtime), so a Desktop restart (which rotates both port and
key) needs no reconfiguration.

Never prints the relay key.
"""
from __future__ import annotations

import http.client
import http.server
import json
import os
import sys
import time
import uuid
from urllib.parse import urlparse

PORT = int(os.environ.get("FREECODE_BRIDGE_PORT", "18080"))
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "freecode_desktop_bridge.log")


def _log(msg):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except Exception:
        pass
HOME = os.environ.get("USERPROFILE") or os.path.expanduser("~")
OPENCODE_JSON = os.path.join(
    HOME, ".freecode", "native", "desktop", "config", "opencode", "opencode.json"
)
VERSION_JSON = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.join(HOME, "AppData", "Local")),
    "Programs", "freecode", "resources", "engine", "version.json",
)
FALLBACK_VERSION = "2.5.1"

_cache = {"mtime": None, "opt": None}


def relay_options():
    """Return (origin, key) from the Desktop config, or None."""
    try:
        st = os.stat(OPENCODE_JSON)
    except OSError:
        return None
    if _cache["mtime"] != st.st_mtime:
        try:
            with open(OPENCODE_JSON, "r", encoding="utf-8") as f:
                doc = json.load(f)
            found = None
            for p in doc.get("plugins", []) or []:
                o = (p or {}).get("options") or {}
                if o.get("relayOrigin") and o.get("relayKey"):
                    found = {"origin": str(o["relayOrigin"]).rstrip("/"), "key": str(o["relayKey"])}
                    break
            _cache["opt"] = found
            _cache["mtime"] = st.st_mtime
        except Exception:
            return None
    return _cache["opt"]


def engine_user_agent():
    try:
        with open(VERSION_JSON, "r", encoding="utf-8") as f:
            v = json.load(f).get("engineVersion")
        if isinstance(v, str) and v.strip():
            return f"opencode/latest/{v.strip()}/desktop"
    except Exception:
        pass
    return f"opencode/latest/{FALLBACK_VERSION}/desktop"


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FreeCodeDesktopBridge/1.0"

    def log_message(self, *args):  # keep quiet
        pass

    def _send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.send_header("connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/health", "/healthz"):
            self._send_json(200, {"ok": True, "port": PORT})
            return
        if path in ("/v1/models", "/models"):
            self._send_json(200, {
                "object": "list",
                "data": [{"id": "deepseek-4.1-flash", "object": "model", "owned_by": "freecode-desktop"}],
            })
            return
        self._send_json(404, {"error": {"message": "not found", "path": path}})

    def do_POST(self):
        _log("POST " + self.path + " len=" + str(self.headers.get("Content-Length")) + " hdr=" + ",".join(sorted(k.lower() for k in self.headers.keys())))
        opt = relay_options()
        if not opt:
            self._send_json(503, {"error": {"message": "freecode desktop relay config unavailable"}})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        body = self.rfile.read(n) if n > 0 else b""
        try:
            u = urlparse(opt["origin"])
            conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=600)
            hdrs = {}
            for k, v in self.headers.items():
                lk = k.lower()
                if lk in ("host", "content-length", "connection", "accept-encoding", "authorization"):
                    continue
                hdrs[lk] = v
            hdrs["x-api-key"] = opt["key"]
            hdrs["user-agent"] = engine_user_agent()
            if "x-freecode-conversation" not in hdrs:
                hdrs["x-freecode-conversation"] = "mgp_" + uuid.uuid4().hex[:24]
            if "x-freecode-conversation-created-at" not in hdrs:
                hdrs["x-freecode-conversation-created-at"] = str(int(time.time() * 1000))
            conn.request("POST", self.path, body=body, headers=hdrs)
            r = conn.getresponse()
        except Exception as exc:  # connection refused etc.
            _log("ERR " + type(exc).__name__ + ": " + str(exc)[:300])
            self._send_json(502, {"error": {"message": f"relay request failed: {type(exc).__name__}: {exc}"}})
            return

        try:
            self.send_response(r.status)
            has_len = False
            for k, v in r.getheaders():
                lk = k.lower()
                if lk in ("transfer-encoding", "connection"):
                    continue
                if lk == "content-length":
                    has_len = True
                self.send_header(k, v)
            if has_len:
                self.send_header("connection", "close")
                self.end_headers()
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    try:
                        self.wfile.flush()
                    except Exception:
                        break
            else:
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("connection", "close")
                self.end_headers()
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(b"%X\r\n" % len(chunk) + chunk + b"\r\n")
                    try:
                        self.wfile.flush()
                    except Exception:
                        break
                self.wfile.write(b"0\r\n\r\n")
        finally:
            self.close_connection = True
            try:
                conn.close()
            except Exception:
                pass


def main():
    http.server.ThreadingHTTPServer.allow_reuse_address = True
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"freecode-desktop-bridge listening on 127.0.0.1:{PORT}")
    srv.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
