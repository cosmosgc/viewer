"""Whitelist-only access gate for the viewer.

Every request from an IP that is not whitelisted (exact IP or CIDR in
``whitelisted_ips.json``) is rejected with 403 immediately. There is no
login page and no password path: being whitelisted is the only way in.

Loopback is the one implicit exception, so the host machine can always
reach the Security page and recover from a bad whitelist edit.
"""

import ipaddress

from flask import jsonify, render_template, request

import viewer_security as sec

_DENIED_SEEN = set()
MAX_DENIED_SEEN = 5000


def _client_ip(req=None):
    req = req or request
    return (req.remote_addr or "").strip()


def _is_loopback(ip):
    try:
        return ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return False


def _client_whitelisted(req=None):
    ip = _client_ip(req)
    if not ip:
        return False
    try:
        ips, nets = sec.load_whitelist()
    except Exception:
        return False
    return sec.is_whitelisted(ip, ips, nets)


def _wants_json(req):
    if req.path.startswith("/security/") or req.path == "/index/status":
        return True
    if req.method not in {"GET", "HEAD"}:
        return True
    accept = (req.headers.get("Accept") or "").lower()
    return "application/json" in accept and "text/html" not in accept


def _log_denied_once(ip):
    """One log line per IP per process, so a scan cannot flood the log."""
    if not ip or ip in _DENIED_SEEN:
        return
    if len(_DENIED_SEEN) >= MAX_DENIED_SEEN:
        _DENIED_SEEN.clear()
    _DENIED_SEEN.add(ip)
    sec._append_security_log(
        {
            "ts": sec._now_iso(),
            "event": "denied",
            "ip": ip,
            "method": request.method or "",
            "path": (request.path or "")[-500:],
            "reason": "not whitelisted",
        }
    )


def register_access_gate(flask_app):
    """Block every non-whitelisted IP (loopback excepted) with an instant 403."""
    try:
        flask_app.jinja_env.globals.update(
            access_ip_whitelisted=lambda: _client_whitelisted(),
            access_client_ip=lambda: _client_ip(),
            access_is_loopback=lambda: _is_loopback(_client_ip()),
        )
    except Exception:
        pass

    @flask_app.before_request
    def _require_whitelist():
        ip = _client_ip()
        if _client_whitelisted():
            return None
        if _is_loopback(ip):
            return None
        _log_denied_once(ip)
        if _wants_json(request):
            return jsonify({"ok": False, "message": "Forbidden"}), 403
        return render_template(
            "resource_blocked.html",
            ip=ip,
            reason="This IP is not on the whitelist. Ask the owner to whitelist it.",
        ), 403
