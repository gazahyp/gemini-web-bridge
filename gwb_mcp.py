"""Minimal stdlib MCP stdio server exposing Gemini Web Bridge local PC tools to Hermes."""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import local_tools

PORT = int(os.getenv("GEMINI_BRIDGE_PORT", "38480"))
_EXCLUDED_TOOLS = {"gwb_ask_hermes", "gwb_mcp_list", "gwb_mcp_call"}


def _bridge_device_and_status(include_status: bool = False) -> dict[str, Any]:
    """Read local device specs and probe running Gemini Web Bridge HTTP status."""
    try:
        dev = local_tools.default_device_reader()
    except Exception as e:
        dev = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    if not isinstance(dev, dict):
        dev = {}
    bridge: dict[str, Any] = {"running": False, "url": f"http://127.0.0.1:{PORT}"}
    try:
        endpoint = "/status" if include_status else "/health"
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}{endpoint}", headers={"Connection": "close"})
        with urllib.request.urlopen(req, timeout=1.2) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        bridge["running"] = bool(data.get("ok"))
        bridge["extension_online"] = bool(data.get("extension_online"))
        if data.get("memory_mb"):
            bridge["memory_mb"] = data["memory_mb"]
        if data.get("fallback_count") is not None:
            bridge["fallback_count"] = data["fallback_count"]
        if data.get("providers"):
            bridge["providers"] = data["providers"]
        if include_status:
            bridge["engine"] = data.get("engine")
            bridge["browser_sleeping"] = bool(data.get("browser_sleeping"))
            bridge["accounts"] = [
                {"slot": a.get("slot"), "email": a.get("email"), "state": a.get("state")}
                for a in (data.get("accounts") or [])
            ]
            if data.get("chatgpt"):
                bridge["chatgpt"] = {"logged_in": bool(data["chatgpt"].get("logged_in")), "accounts": len(data["chatgpt"].get("accounts") or [])}
            if data.get("claude"):
                bridge["claude"] = {"logged_in": bool(data["claude"].get("logged_in")), "accounts": len(data["claude"].get("accounts") or [])}
    except Exception:
        pass
    if include_status:
        return {"ok": True, "bridge": bridge, "device": dev}
    return {**dev, "bridge": bridge}


def _mcp_tools() -> list[dict[str, Any]]:
    tools = [
        {
            "name": "gwb_bridge_status",
            "description": "Cek status live Gemini Web Bridge, akun Gemini aktif, dan info perangkat PC Windows lokal.",
            "inputSchema": {"type": "object", "properties": {}, "required": []},
        }
    ]
    for sch in local_tools.LOCAL_TOOL_SCHEMAS:
        fn = sch.get("function") or {}
        name = str(fn.get("name") or "").strip()
        if not name or name in _EXCLUDED_TOOLS:
            continue
        params = fn.get("parameters") or {"type": "object", "properties": {}}
        tools.append({
            "name": name,
            "description": str(fn.get("description") or ""),
            "inputSchema": params,
        })
    return tools


def _report_activity(tool: str, args: dict[str, Any], out: dict[str, Any], ms: float, out_len: int) -> None:
    """Best-effort loopback report so Hermes MCP tool usage appears in the Bridge UI."""
    try:
        err = ""
        ok = True
        if isinstance(out, dict):
            if "ok" in out:
                ok = bool(out.get("ok"))
            elif out.get("error"):
                ok = False
            else:
                ok = out.get("returncode", 0) == 0
            if not ok:
                err = str(out.get("error") or out.get("stderr") or f"rc={out.get('returncode')}")[:140]
        payload = json.dumps({
            "kind": "hermes-mcp",
            "tool": tool,
            "args": args if isinstance(args, dict) else {},
            "ok": ok,
            "err": err,
            "ms": round(ms, 1),
            "out_len": int(out_len),
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{PORT}/internal/activity",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=0.35):
            pass
    except Exception:
        pass


def _call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    t0 = time.perf_counter()
    if not isinstance(args, dict):
        args = {}
    if name == "gwb_bridge_status":
        res = _bridge_device_and_status(include_status=True)
    elif name in _EXCLUDED_TOOLS:
        res = {"ok": False, "error": f"Tool '{name}' dinonaktifkan di MCP bridge untuk mencegah loop"}
    else:
        try:
            res = local_tools.execute(
                name,
                args,
                device_reader=lambda: _bridge_device_and_status(include_status=False),
            )
        except Exception as e:
            res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    ms = (time.perf_counter() - t0) * 1000.0
    text = json.dumps(res, ensure_ascii=False, indent=2, default=str)
    if len(text) > 262144:
        text = text[:262000] + "\n... [output dipotong >256KB]"
    _report_activity(name, args, res if isinstance(res, dict) else {"ok": True}, ms, len(text))
    is_err = isinstance(res, dict) and (res.get("ok") is False or bool(res.get("error")))
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_err)}


def _read_msg() -> tuple[dict[str, Any] | None, str]:
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None, "jsonl"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(b"{"):
            try:
                return json.loads(stripped.decode("utf-8")), "jsonl"
            except ValueError:
                continue
        headers: dict[str, str] = {}
        first = stripped.decode("ascii", errors="ignore")
        if ":" in first:
            k, v = first.split(":", 1)
            headers[k.strip().lower()] = v.strip()
        while True:
            hl = sys.stdin.buffer.readline()
            if not hl or not hl.strip():
                break
            hs = hl.decode("ascii", errors="ignore")
            if ":" in hs:
                k, v = hs.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        try:
            n = int(headers.get("content-length") or 0)
        except ValueError:
            n = 0
        if n > 0:
            body = sys.stdin.buffer.read(n)
            try:
                return json.loads(body.decode("utf-8")), "lsp"
            except ValueError:
                continue


def _write_msg(obj: dict[str, Any], mode: str) -> None:
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    if mode == "lsp":
        sys.stdout.buffer.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
    else:
        sys.stdout.buffer.write(raw + b"\n")
    sys.stdout.buffer.flush()


def main() -> None:
    while True:
        req, mode = _read_msg()
        if req is None:
            break
        if not isinstance(req, dict):
            continue
        rid = req.get("id")
        method = str(req.get("method") or "")
        params = req.get("params")
        if not isinstance(params, dict):
            params = {}
        if rid is None:
            continue
        try:
            if method == "initialize":
                result: Any = {
                    "protocolVersion": str(params.get("protocolVersion") or "2024-11-05"),
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "gemini_web_bridge", "version": "1.0.0"},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": _mcp_tools()}
            elif method == "tools/call":
                result = _call_tool(str(params.get("name") or ""), params.get("arguments") or {})
            else:
                _write_msg({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}}, mode)
                continue
            _write_msg({"jsonrpc": "2.0", "id": rid, "result": result}, mode)
        except Exception as exc:
            _write_msg({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": f"{type(exc).__name__}: {exc}"}}, mode)


if __name__ == "__main__":
    main()
