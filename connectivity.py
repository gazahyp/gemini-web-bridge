"""Network connectivity probes, LAN IP detection, and SVG QR generation."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import io
import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Any

_CACHE_LOCK = threading.Lock()
_LAN_CACHE: dict[str, Any] = {"ts": 0.0, "ip": None}
_LAST_PROBE: dict[str, Any] = {
    "checked_at": 0.0,
    "internet": {"ok": None, "ms": None, "error": None, "fail_streak": 0, "last_ok_ts": 0.0, "grade": None},
    "gemini": {"ok": None, "ms": None, "status": None, "error": None, "fail_streak": 0, "last_ok_ts": 0.0, "grade": None},
    "chatgpt": {"ok": None, "ms": None, "status": None, "error": None, "fail_streak": 0, "last_ok_ts": 0.0, "grade": None},
    "claude": {"ok": None, "ms": None, "status": None, "error": None, "fail_streak": 0, "last_ok_ts": 0.0, "grade": None},
}


def _latency_grade(ms: int | None, ok: bool) -> str | None:
    if not ok or ms is None or ms < 0:
        return None
    return "fast" if ms < 250 else ("ok" if ms < 900 else "slow")


def dns_resolve_ok(host: str = "gemini.google.com") -> bool:
    """Fast DNS resolution check without opening a socket."""
    clean_host = (host or "").strip()
    if not clean_host:
        return False
    try:
        return bool(socket.getaddrinfo(clean_host, 443, socket.AF_INET))
    except OSError:
        return False


def probe_local_port(port: int, host: str = "127.0.0.1", timeout: float = 0.4) -> bool:
    """Fast TCP loopback check for local services."""
    try:
        port_num = int(port)
        if port_num < 1 or port_num > 65535:
            return False
        target_host = (host or "127.0.0.1").strip() or "127.0.0.1"
        with socket.create_connection((target_host, port_num), timeout=max(0.1, min(3.0, float(timeout)))):
            return True
    except (OSError, TypeError, ValueError):
        return False


def primary_lan_ip() -> str | None:
    """Return the primary local LAN IPv4 address used for outbound traffic (10s cached)."""
    now = time.time()
    with _CACHE_LOCK:
        if now - float(_LAN_CACHE["ts"]) < 10.0 and _LAN_CACHE["ip"] is not None:
            return _LAN_CACHE["ip"]
    found: str | None = None
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(0.5)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        if ip and not ip.startswith(("127.", "169.254.", "0.")):
            found = ip
    except Exception:
        pass
    finally:
        s.close()
    if not found:
        try:
            for res in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = res[4][0]
                if ip and not ip.startswith(("127.", "169.254.", "0.")):
                    found = ip
                    break
        except Exception:
            pass
    with _CACHE_LOCK:
        _LAN_CACHE["ts"] = now
        _LAN_CACHE["ip"] = found
    return found


_ALL_LAN_CACHE: dict[str, Any] = {"ts": 0.0, "ips": []}


def all_lan_ips() -> list[str]:
    """Return non-loopback IPv4 addresses on this machine, primary first (10s cached)."""
    now = time.time()
    with _CACHE_LOCK:
        if now - float(_ALL_LAN_CACHE["ts"]) < 10.0 and _ALL_LAN_CACHE["ips"]:
            return list(_ALL_LAN_CACHE["ips"])
    ips: list[str] = []
    prim = primary_lan_ip()
    if prim:
        ips.append(prim)
    try:
        for res in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = res[4][0]
            if ip and not ip.startswith(("127.", "169.254.", "0.")) and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    with _CACHE_LOCK:
        _ALL_LAN_CACHE["ts"] = now
        _ALL_LAN_CACHE["ips"] = list(ips)
    return ips


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_PROBE_OPENER = urllib.request.build_opener(_NoRedirect())


def _http_probe(url: str, timeout: float = 3.0) -> dict[str, Any]:
    timeout = max(0.5, min(15.0, float(timeout)))
    t0 = time.perf_counter()
    hdrs = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        "Cache-Control": "no-cache",
        "Connection": "close",
    }
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(url, method=method, headers=hdrs)
            with _PROBE_OPENER.open(req, timeout=timeout) as resp:
                code = getattr(resp, "status", 200)
            ms = round((time.perf_counter() - t0) * 1000)
            if "generate_204" in url and code not in (200, 204):
                return {"ok": False, "ms": ms, "status": code, "error": f"captive/redirect HTTP {code}", "grade": None}
            return {"ok": True, "ms": ms, "status": code, "error": None, "grade": _latency_grade(ms, True)}
        except urllib.error.HTTPError as he:
            if method == "HEAD" and he.code in (405, 501):
                continue
            if 200 <= he.code < 400 or he.code in (401, 403):
                ms = round((time.perf_counter() - t0) * 1000)
                return {"ok": True, "ms": ms, "status": he.code, "error": None, "grade": _latency_grade(ms, True)}
            ms = round((time.perf_counter() - t0) * 1000)
            return {"ok": False, "ms": ms, "status": he.code, "error": f"HTTP {he.code}", "grade": None}
        except Exception as e:
            ms = round((time.perf_counter() - t0) * 1000)
            return {"ok": False, "ms": ms, "status": None, "error": " ".join(str(e).split())[:120], "grade": None}
    ms = round((time.perf_counter() - t0) * 1000)
    return {"ok": False, "ms": ms, "status": None, "error": "probe failed", "grade": None}


def _merge_probe_meta(key: str, item: dict[str, Any], prev: dict[str, Any] | None, now: float) -> dict[str, Any]:
    prev = prev or {}
    out = dict(item)
    if out.get("ok"):
        out["fail_streak"] = 0
        out["last_ok_ts"] = now
    else:
        out["fail_streak"] = int(prev.get("fail_streak") or 0) + 1
        out["last_ok_ts"] = float(prev.get("last_ok_ts") or 0.0)
    return out


def _copy_probe_cache() -> dict[str, Any]:
    return {k: (dict(v) if isinstance(v, dict) else v) for k, v in _LAST_PROBE.items()}


def probe_network(force: bool = False, max_age: float = 20.0) -> dict[str, Any]:
    """Check internet & AI endpoints reachability in parallel with caching."""
    eff_age = max(0.0, float(max_age or 0.0))
    with _CACHE_LOCK:
        if not force and (time.time() - _LAST_PROBE["checked_at"]) < eff_age:
            return _copy_probe_cache()
        prev_snap = {k: dict(v) for k, v in _LAST_PROBE.items() if isinstance(v, dict)}

    inet = _http_probe("https://clients3.google.com/generate_204", timeout=3.0)
    if inet["ok"]:
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_gem = pool.submit(_http_probe, "https://gemini.google.com/app", 4.0)
            f_gpt = pool.submit(_http_probe, "https://chatgpt.com/", 4.0)
            f_cld = pool.submit(_http_probe, "https://claude.ai/", 4.0)
            gem, gpt, cld = f_gem.result(), f_gpt.result(), f_cld.result()
    else:
        no_net = {"ok": False, "ms": None, "status": None, "error": "no internet", "grade": None}
        gem, gpt, cld = dict(no_net), dict(no_net), dict(no_net)

    now = time.time()
    res = {
        "checked_at": now,
        "checked_iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)),
        "internet": _merge_probe_meta("internet", inet, prev_snap.get("internet"), now),
        "gemini": _merge_probe_meta("gemini", gem, prev_snap.get("gemini"), now),
        "chatgpt": _merge_probe_meta("chatgpt", gpt, prev_snap.get("chatgpt"), now),
        "claude": _merge_probe_meta("claude", cld, prev_snap.get("claude"), now),
    }
    with _CACHE_LOCK:
        _LAST_PROBE.update(res)
        return _copy_probe_cache()


def cached_probe() -> dict[str, Any]:
    with _CACHE_LOCK:
        return _copy_probe_cache()


def qr_svg(payload: str) -> str:
    """Render a clean SVG QR code string for *payload* using installed qrcode."""
    if not payload or not str(payload).strip():
        return ""
    payload = str(payload)[:2048]
    import qrcode
    import qrcode.image.svg

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    svg = buf.getvalue().decode("utf-8", errors="replace")
    # Ensure white background and dark modules work cleanly inside dark popup cards
    return svg.replace("<svg ", '<svg style="background:#fff;border-radius:10px;display:block;width:100%;height:auto" ', 1)
