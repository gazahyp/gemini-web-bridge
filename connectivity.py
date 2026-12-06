"""Network connectivity probes, LAN IP detection, and SVG QR generation."""
from __future__ import annotations

import io
import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Any

_CACHE_LOCK = threading.Lock()
_LAST_PROBE: dict[str, Any] = {
    "checked_at": 0.0,
    "internet": {"ok": None, "ms": None, "error": None},
    "gemini": {"ok": None, "ms": None, "status": None, "error": None},
}


def primary_lan_ip() -> str | None:
    """Return the primary local LAN IPv4 address used for outbound traffic."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(0.5)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except Exception:
        pass
    finally:
        s.close()
    try:
        for res in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = res[4][0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
    except Exception:
        pass
    return None


def all_lan_ips() -> list[str]:
    """Return non-loopback IPv4 addresses on this machine, primary first."""
    ips: list[str] = []
    prim = primary_lan_ip()
    if prim:
        ips.append(prim)
    try:
        for res in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = res[4][0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254.") and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    return ips


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_PROBE_OPENER = urllib.request.build_opener(_NoRedirect())


def _http_probe(url: str, timeout: float = 3.0) -> dict[str, Any]:
    t0 = time.perf_counter()
    hdrs = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        "Cache-Control": "no-cache",
    }
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(url, method=method, headers=hdrs)
            with _PROBE_OPENER.open(req, timeout=timeout) as resp:
                code = getattr(resp, "status", 200)
            ms = round((time.perf_counter() - t0) * 1000)
            return {"ok": True, "ms": ms, "status": code, "error": None}
        except urllib.error.HTTPError as he:
            if method == "HEAD" and he.code in (405, 501):
                continue
            if 200 <= he.code < 400 or he.code in (401, 403):
                ms = round((time.perf_counter() - t0) * 1000)
                return {"ok": True, "ms": ms, "status": he.code, "error": None}
            ms = round((time.perf_counter() - t0) * 1000)
            return {"ok": False, "ms": ms, "status": he.code, "error": f"HTTP {he.code}"}
        except Exception as e:
            ms = round((time.perf_counter() - t0) * 1000)
            return {"ok": False, "ms": ms, "status": None, "error": str(e)[:120]}
    ms = round((time.perf_counter() - t0) * 1000)
    return {"ok": False, "ms": ms, "status": None, "error": "probe failed"}


def probe_network(force: bool = False, max_age: float = 20.0) -> dict[str, Any]:
    """Check internet & gemini.google.com reachability with caching."""
    with _CACHE_LOCK:
        if not force and (time.time() - _LAST_PROBE["checked_at"]) < max_age:
            return dict(_LAST_PROBE)

    inet = _http_probe("https://clients3.google.com/generate_204", timeout=3.0)
    gem = _http_probe("https://gemini.google.com/app", timeout=4.0) if inet["ok"] else {
        "ok": False, "ms": None, "status": None, "error": "no internet"
    }
    gpt = _http_probe("https://chatgpt.com/", timeout=4.0) if inet["ok"] else {
        "ok": False, "ms": None, "status": None, "error": "no internet"
    }
    cld = _http_probe("https://claude.ai/", timeout=4.0) if inet["ok"] else {
        "ok": False, "ms": None, "status": None, "error": "no internet"
    }
    res = {
        "checked_at": time.time(),
        "internet": inet,
        "gemini": gem,
        "chatgpt": gpt,
        "claude": cld,
    }
    with _CACHE_LOCK:
        _LAST_PROBE.update(res)
        return dict(_LAST_PROBE)


def cached_probe() -> dict[str, Any]:
    with _CACHE_LOCK:
        return dict(_LAST_PROBE)


def qr_svg(payload: str) -> str:
    """Render a clean SVG QR code string for *payload* using installed qrcode."""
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
