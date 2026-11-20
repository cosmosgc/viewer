"""IP blocklist + automatic vulnerability-scan blocking for the Flask app.

Manual list: ``blocked_ips.json`` (override with ``RESOURCE_BLOCKED_IPS_JSON``).
Auto list: ``auto_blocked_ips.json`` (override with ``RESOURCE_AUTO_BLOCK_JSON``).

Two triggers:
1. Instant block — request path/query matches a known probe pattern
   (MCP, router vulns, JWT hunting, secret/config disclosure, etc.).
   First hit is blocked immediately with 403 and the IP is persisted.
2. Rate block — too many 404s in a short window (dir fuzzing /
   enumeration). Tracked in memory, persisted on trigger.

Local/private IPs are never auto-blocked so you can't lock yourself out.
"""

import ipaddress
import json
import os
import re
import sys
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
else:
    APP_DIR = Path(__file__).resolve().parent

BLOCKED_IPS_JSON = Path(
    os.getenv("RESOURCE_BLOCKED_IPS_JSON", APP_DIR / "blocked_ips.json")
).resolve()
AUTO_BLOCK_JSON = Path(
    os.getenv("RESOURCE_AUTO_BLOCK_JSON", APP_DIR / "auto_blocked_ips.json")
).resolve()
WHITELIST_JSON = Path(
    os.getenv("RESOURCE_WHITELIST_JSON", APP_DIR / "whitelisted_ips.json")
).resolve()
KNOWN_IPS_JSON = Path(
    os.getenv("RESOURCE_KNOWN_IPS_JSON", APP_DIR / "known_ips.json")
).resolve()
SECURITY_LOG = Path(
    os.getenv("RESOURCE_SECURITY_LOG", APP_DIR / "security.log")
).resolve()

_lock = threading.Lock()
_404_hits = defaultdict(deque)  # ip -> deque[timestamps]
_auto_cache = {"mtime": 0, "data": {}}
_whitelist_cache = {"mtime": 0, "ips": set(), "nets": []}
# First-seen tracker: ip -> {"first_seen": iso, "last_seen": iso, "hits": int, "last_path": str}
_known_cache = {"mtime": 0, "data": {}, "last_flush": 0.0}

# Never auto-block these (you, LAN, docker).
TRUSTED_NETWORKS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
]

# path+query (lowercased) substrings/regex that mean "vulnerability scan".
# Kept as substrings for speed; regex only where needed.
# Dotfile patterns use a leading "/." so a media file like "my.profile.jpg"
# can never match — only actual dotfiles ("/.profile") do. Attackers append
# ";" or garbage bytes ("/.env.docker;") to dodge filters; substring
# matching still catches those.
SUSPICIOUS_SUBSTRINGS = [
    # MCP / AI endpoint hunting (log: /api/mcp, /mcp/, /mcp, /sse)
    "/api/mcp", "/mcp", "/sse", "/api/sse",
    # Router / firmware vuln probes (log)
    "/cgi-bin/authlogin.cgi", "/cgi-bin/", "currentsetting.htm",
    "zld_product_spec", "/ext-js/",
    "/api/session/properties",
    # JWT / token hunting (log: /v404/exec?jwt=)
    "/v404/", "?jwt=", "jwt=", "bearer ",
    # Cloud credential harvesting (log: /.aws/*, /.azure/*, Dockerrun.aws.json)
    "/.aws", "/.azure", "dockerrun", "/.s3cfg",
    # .env and every variant (log: ~40x .env*, /api/.env, /backend/.env)
    "/.env", "/.environment",
    # AI agent config theft (log: /.claude/settings.json, .settings.local.json)
    "/.claude", "/settings.json",
    # SSH keys / auth material (log: id_rsa/dsa/ed25519, /.ssh/*)
    "id_rsa", "id_dsa", "id_ed25519", "/.ssh",
    "authorized_keys", "known_hosts",
    "server.key", "localhost.key", "host.key",
    "privatekey", "private-key", ".pem",
    # Shell / history files (log: .bashrc, .bash_history, .zshrc, ...)
    "/.bashrc", "/.bash_history", "/.bash_profile",
    "/.profile", "/.zshrc", "/.zsh_history",
    "/.mysql_history", "/.esmtprc",
    # Netrc / package / docker creds (log: _netrc, .pgpass, .npmrc, ...)
    "/.netrc", "_netrc", "/.pgpass", "/.npmrc",
    "/.dockercfg", "/.docker",
    # FTP / editor creds (log: filezilla.xml, sftp-config.json, ...)
    "filezilla", "sftp-config", "sftp.json",
    "recentservers", ".ftpconfig", "/.vscode",
    # Generic secrets (log: /credentials, secrets.json/yml, auth.json)
    "credentials", "secrets", "/auth.json",
    "master.key", "sendgrid", "google-services",
    # Scanner self-identification (log: "LEAKIX")
    "leakix",
    # cPanel proxy bypass (log: /___proxy_subdomain_whm/login)
    "proxy_subdomain",
    # Docker registry recon (log: /v2/_catalog)
    "v2/_catalog",
    # Exchange recon (log: /ecp/...exporttool...)
    "/ecp/",
    # Laravel (log: /telescope/requests)
    "telescope",
    # WordPress user enum (log: ?rest_route=/wp/v2/users/)
    "rest_route", "wp/v2",
    # Atlassian fingerprinting (log: META-INF/maven/.../jira-webapp-dist/...)
    "meta-inf", "pom.properties", "atlassian", "jira-webapp",
    # Vite / CakePHP debug (log: /@vite/env, /debug/default/view?panel=config)
    "@vite/env", "debug/default",
    # Apache / IIS status (log: /server-status, /trace.axd)
    "server-status", "trace.axd",
    # macOS metadata (log: /.DS_Store)
    "/.ds_store",
    # Exposed config endpoints
    "/config.json",
    # Config / secret disclosure (classics)
    "/.git", "/.svn", "/.hg", "git-credentials",
    "wp-config", "config.php", "appsettings.json", "web.config",
    # Admin / DB panels
    "phpmyadmin", "pma/", "adminer", "wp-admin", "wp-login",
    "jmx-console", "manager/html", "druid/", "actuator/",
    "graphql", ".well-known/security.txt",
    # IoT / camera / router classics
    "boaform/", "goform/", "gponform/", "hudson", "axis-cgi/",
    "videostream.cgi", "snapshot.cgi",
    # Shellshock / traversal / injection probes
    "../", "..%2f", "%2e%2e", "/etc/passwd", "/proc/self",
    "nessus", "nikto", "sqlmap", "masscan",
    ".php?", ".asp?", ".aspx?", ".jsp?",
]

SUSPICIOUS_RE = re.compile(
    r"(\.php($|[/.?])|\.asp($|[/.?])|\.jspx?($|[/.?])"
    r"|/console/|/debug/|/status\.json"
    r"|exec(\?|/|$)|shell(\?|/|$)|cmd=|command=)",
    re.IGNORECASE,
)


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def format_ts(value):
    """Format an ISO timestamp for display. Never raises.

    "2026-10-15T19:36:25+00:00" -> "Oct 15 · 19:36 UTC" (current year)
    "2025-10-15T19:36:25+00:00" -> "Oct 15, 2025 · 19:36 UTC"
    "2026-10-15" -> "Oct 15, 2026". Unparseable input is returned as-is.
    """
    if value is None:
        return ""
    s = str(value).strip()
    if not s:
        return ""
    try:
        if len(s) == 10 and s[4] == "-" and s[7] == "-":
            dt = datetime.strptime(s, "%Y-%m-%d")
            return dt.strftime("%b %d, %Y")
    except (ValueError, OverflowError):
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        return s
    try:
        if dt.tzinfo is None:
            return dt.strftime("%b %d, %Y · %H:%M")
        udt = dt.astimezone(timezone.utc)
        if udt.year == datetime.now(timezone.utc).year:
            return udt.strftime("%b %d · %H:%M UTC")
        return udt.strftime("%b %d, %Y · %H:%M UTC")
    except (ValueError, OverflowError):
        return s


def is_trusted(ip):
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in TRUSTED_NETWORKS)


def load_blocklist(path=None):
    """Load the manual blocklist. Never raises; returns (ips set, cidr list, enabled)."""
    target = Path(path) if path else BLOCKED_IPS_JSON
    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return set(), [], True
    if not isinstance(data, dict):
        return set(), [], True
    enabled = data.get("enabled", True)
    if not enabled:
        return set(), [], False

    ips = set()
    raw_ips = data.get("blocked_ips", [])
    if isinstance(raw_ips, list):
        for entry in raw_ips:
            if isinstance(entry, str):
                candidate = entry.strip()
            elif isinstance(entry, dict):
                candidate = str(entry.get("ip") or "").strip()
            else:
                continue
            if candidate:
                ips.add(candidate)

    networks = []
    raw_cidrs = data.get("blocked_cidrs", [])
    if isinstance(raw_cidrs, list):
        for entry in raw_cidrs:
            if isinstance(entry, str):
                candidate = entry.strip()
            elif isinstance(entry, dict):
                candidate = str(entry.get("cidr") or "").strip()
            else:
                continue
            if not candidate:
                continue
            try:
                networks.append(ipaddress.ip_network(candidate, strict=False))
            except ValueError:
                continue
    return ips, networks, True


def load_auto_config():
    """Auto-block tuning from blocked_ips.json. Never raises."""
    defaults = {
        "enabled": True,
        "not_found_threshold": 10,
        "not_found_window_s": 60,
    }
    try:
        with open(BLOCKED_IPS_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
        cfg = data.get("auto_block", {})
        if isinstance(cfg, dict):
            for key in defaults:
                if key in cfg:
                    defaults[key] = cfg[key]
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    # Extra patterns appended via config: {"auto_block_patterns": [...]}
    try:
        with open(BLOCKED_IPS_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
        extra = data.get("auto_block_patterns", [])
        if isinstance(extra, list):
            return defaults, [str(p).lower() for p in extra if str(p).strip()]
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return defaults, []


def load_auto_blocks():
    """Load persisted auto blocks {ip: info}. Cached by mtime. Never raises."""
    try:
        mtime = AUTO_BLOCK_JSON.stat().st_mtime
    except OSError:
        return {}
    if mtime == _auto_cache["mtime"]:
        return _auto_cache["data"]
    try:
        with open(AUTO_BLOCK_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return _auto_cache["data"]
    if not isinstance(data, dict):
        data = {}
    _auto_cache["mtime"] = mtime
    _auto_cache["data"] = data
    return data


def auto_block_ip(ip, reason, path=""):
    """Persist an auto-block. Returns True if newly added."""
    ip = (ip or "").strip()
    if not ip or is_trusted(ip):
        return False
    now = _now_iso()
    with _lock:
        try:
            with open(AUTO_BLOCK_JSON, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            data = {}
        existing = data.get(ip)
        if isinstance(existing, dict):
            existing["hits"] = int(existing.get("hits") or 1) + 1
            existing["last_seen"] = now
            existing["last_reason"] = reason
            paths = existing.get("paths") or []
            if path and path not in paths:
                paths.append(path[-200:])
            existing["paths"] = paths[-10:]
            data[ip] = existing
            is_new = False
        else:
            data[ip] = {
                "reason": reason,
                "first_seen": now,
                "last_seen": now,
                "last_reason": reason,
                "hits": 1,
                "paths": [path[-200:]] if path else [],
            }
            is_new = True
        try:
            AUTO_BLOCK_JSON.parent.mkdir(parents=True, exist_ok=True)
            with open(AUTO_BLOCK_JSON, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            try:
                _auto_cache["mtime"] = AUTO_BLOCK_JSON.stat().st_mtime
            except OSError:
                pass
            _auto_cache["data"] = data
        except OSError:
            return False
    print(f"[security] auto-blocked {ip}: {reason} ({path})")
    return is_new


def unblock_auto_ip(ip):
    ip = (ip or "").strip()
    with _lock:
        try:
            with open(AUTO_BLOCK_JSON, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return False
        if not isinstance(data, dict):
            return False
        if ip not in data:
            return False
        del data[ip]
        try:
            with open(AUTO_BLOCK_JSON, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            _auto_cache["data"] = data
        except OSError:
            return False
    _404_hits.pop(ip, None)
    return True


def load_blocklist_details():
    """Raw manual entries for display. Never raises.

    Returns (ip_entries, cidr_entries) where ip_entries is a list of
    {"ip", "reason", "added"} and cidr_entries a list of {"cidr", "reason"}.
    """
    try:
        with open(BLOCKED_IPS_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return [], []
    if not isinstance(data, dict):
        return [], []
    ip_entries = []
    for entry in data.get("blocked_ips", []) or []:
        if isinstance(entry, dict):
            ip = str(entry.get("ip") or "").strip()
            if ip:
                ip_entries.append({
                    "ip": ip,
                    "reason": str(entry.get("reason") or ""),
                    "added": str(entry.get("added") or ""),
                })
        elif isinstance(entry, str) and entry.strip():
            ip_entries.append({"ip": entry.strip(), "reason": "", "added": ""})
    cidr_entries = []
    for entry in data.get("blocked_cidrs", []) or []:
        if isinstance(entry, dict):
            cidr = str(entry.get("cidr") or "").strip()
            if cidr:
                cidr_entries.append({"cidr": cidr, "reason": str(entry.get("reason") or "")})
        elif isinstance(entry, str) and entry.strip():
            cidr_entries.append({"cidr": entry.strip(), "reason": ""})
    return ip_entries, cidr_entries


def block_manual_ip(ip, reason=""):
    """Add an IP to the manual blocklist. Returns (ok, message). Never raises."""
    ip = (ip or "").strip()
    if not ip:
        return False, "Missing ip"
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return False, f"Invalid ip: {ip}"
    if is_trusted(ip):
        return False, "Refusing to block a private/local IP"
    if is_whitelisted(ip):
        return False, "IP is whitelisted — remove it from the whitelist first"
    with _lock:
        try:
            with open(BLOCKED_IPS_JSON, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            data = {}
        entries = data.get("blocked_ips")
        if not isinstance(entries, list):
            entries = []
            data["blocked_ips"] = entries
        for entry in entries:
            existing = entry.get("ip") if isinstance(entry, dict) else entry
            if str(existing or "").strip() == ip:
                return False, "IP is already in the manual blocklist"
        entries.append({
            "ip": ip,
            "reason": (reason or "").strip()[:300],
            "added": datetime.now(timezone.utc).date().isoformat(),
        })
        try:
            BLOCKED_IPS_JSON.parent.mkdir(parents=True, exist_ok=True)
            with open(BLOCKED_IPS_JSON, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except OSError:
            return False, "Saving blocklist failed"
    print(f"[security] manually blocked {ip}: {reason}")
    return True, f"Blocked {ip}"


def unblock_manual_ip(ip):
    """Remove an IP from the manual blocklist. Returns True if removed."""
    ip = (ip or "").strip()
    if not ip:
        return False
    with _lock:
        try:
            with open(BLOCKED_IPS_JSON, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return False
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return False
        entries = data.get("blocked_ips")
        if not isinstance(entries, list):
            return False
        kept = [
            e for e in entries
            if str((e.get("ip") if isinstance(e, dict) else e) or "").strip() != ip
        ]
        if len(kept) == len(entries):
            return False
        data["blocked_ips"] = kept
        try:
            with open(BLOCKED_IPS_JSON, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except OSError:
            return False
    return True


def match_suspicious(full_path, extra_patterns=()):
    """Return matched pattern string, or None."""
    target = (full_path or "").lower()
    for pat in SUSPICIOUS_SUBSTRINGS:
        if pat in target:
            return pat
    for pat in extra_patterns:
        if pat and pat in target:
            return pat
    if SUSPICIOUS_RE.search(target):
        return "suspicious-regex"
    return None


def client_ips_from_request(request):
    """Collect candidate client IPs: X-Forwarded-For chain + remote_addr."""
    candidates = []
    forwarded = request.headers.get("X-Forwarded-For", "")
    for part in forwarded.split(","):
        part = part.strip()
        if part:
            candidates.append(part)
    real_ip = request.headers.get("X-Real-IP", "").strip()
    if real_ip:
        candidates.append(real_ip)
    if request.remote_addr:
        candidates.append(request.remote_addr.strip())
    return candidates


def connection_ip(request):
    """The real TCP peer — used as the auto-block key (XFF is spoofable)."""
    return (request.remote_addr or "").strip()


def load_whitelist(path=None):
    """Load whitelisted IPs/CIDRs. Never raises; returns (ips set, networks list).

    Whitelist always wins: a whitelisted IP is never blocked, never
    404-counted, and skips probe-pattern matching.
    """
    target = Path(path) if path else WHITELIST_JSON
    try:
        mtime = target.stat().st_mtime
    except OSError:
        return set(), []
    if mtime == _whitelist_cache["mtime"]:
        return set(_whitelist_cache["ips"]), list(_whitelist_cache["nets"])
    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return set(_whitelist_cache["ips"]), list(_whitelist_cache["nets"])
    ips = set()
    networks = []
    if isinstance(data, dict):
        raw_ips = data.get("whitelisted_ips", data.get("allowed_ips", []))
        if isinstance(raw_ips, list):
            for entry in raw_ips:
                candidate = str(entry.get("ip") if isinstance(entry, dict) else entry or "").strip()
                if candidate:
                    ips.add(candidate)
        raw_cidrs = data.get("whitelisted_cidrs", data.get("allowed_cidrs", []))
        if isinstance(raw_cidrs, list):
            for entry in raw_cidrs:
                candidate = str(entry.get("cidr") if isinstance(entry, dict) else entry or "").strip()
                if not candidate:
                    continue
                try:
                    networks.append(ipaddress.ip_network(candidate, strict=False))
                except ValueError:
                    continue
    _whitelist_cache["mtime"] = mtime
    _whitelist_cache["ips"] = set(ips)
    _whitelist_cache["nets"] = list(networks)
    return ips, networks


def save_whitelist(ips, networks):
    """Persist the whitelist. Never raises; returns True on success."""
    try:
        WHITELIST_JSON.parent.mkdir(parents=True, exist_ok=True)
        with open(WHITELIST_JSON, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "whitelisted_ips": sorted(ips),
                    "whitelisted_cidrs": sorted(str(n) for n in networks),
                    "updated_at": _now_iso(),
                },
                f,
                indent=2,
            )
        try:
            _whitelist_cache["mtime"] = WHITELIST_JSON.stat().st_mtime
        except OSError:
            pass
        _whitelist_cache["ips"] = set(ips)
        _whitelist_cache["nets"] = list(networks)
        return True
    except OSError:
        return False


def is_whitelisted(client_ip, whitelisted_ips=None, whitelisted_networks=None):
    """True if the IP is whitelisted (exact match or inside a whitelisted CIDR)."""
    if not client_ip:
        return False
    try:
        ips, nets = whitelisted_ips, whitelisted_networks
        if ips is None or nets is None:
            ips, nets = load_whitelist()
        if client_ip in ips:
            return True
        addr = ipaddress.ip_address(client_ip)
        return any(addr in net for net in nets)
    except ValueError:
        return False


def _append_security_log(event):
    """Append one JSON line to security.log. Never raises."""
    try:
        SECURITY_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(SECURITY_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _load_known_ips():
    """Load the known-IP table {ip: info}. Cached by mtime. Never raises."""
    try:
        mtime = KNOWN_IPS_JSON.stat().st_mtime
    except OSError:
        return _known_cache["data"]
    if mtime == _known_cache["mtime"]:
        return _known_cache["data"]
    try:
        with open(KNOWN_IPS_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return _known_cache["data"]
    if not isinstance(data, dict):
        data = {}
    _known_cache["mtime"] = mtime
    _known_cache["data"] = data
    return data


def _flush_known_ips():
    """Write the in-memory known-IP table to disk. Never raises."""
    try:
        KNOWN_IPS_JSON.parent.mkdir(parents=True, exist_ok=True)
        with open(KNOWN_IPS_JSON, "w", encoding="utf-8") as f:
            json.dump(_known_cache["data"], f, indent=2)
        try:
            _known_cache["mtime"] = KNOWN_IPS_JSON.stat().st_mtime
        except OSError:
            pass
        _known_cache["last_flush"] = time.monotonic()
    except OSError:
        pass


def track_known_ip(ip, path="", method="", user_agent=""):
    """Record a sighting of an external IP.

    Returns (is_new, info). Logs a `new-ip` line to security.log on first
    sighting and a `request` line otherwise. Flushes known_ips.json
    immediately for new IPs, at most every 60s for repeat sightings so
    scans can't cause disk-write storms.
    """
    ip = (ip or "").strip()
    if not ip:
        return False, {}
    now = _now_iso()
    with _lock:
        data = _load_known_ips()
        info = data.get(ip)
        if not isinstance(info, dict):
            info = {
                "first_seen": now,
                "last_seen": now,
                "hits": 1,
                "last_path": (path or "")[-200:],
                "last_method": method or "",
                "last_user_agent": (user_agent or "")[-300:],
            }
            data[ip] = info
            _flush_known_ips()
            is_new = True
        else:
            is_new = False
            info["hits"] = int(info.get("hits") or 0) + 1
            info["last_seen"] = now
            if path:
                info["last_path"] = path[-200:]
            if method:
                info["last_method"] = method
            if user_agent:
                info["last_user_agent"] = user_agent[-300:]
            if time.monotonic() - _known_cache["last_flush"] > 60:
                _flush_known_ips()
    _append_security_log(
        {
            "ts": now,
            "event": "new-ip" if is_new else "request",
            "ip": ip,
            "method": method,
            "path": (path or "")[-500:],
            "user_agent": (user_agent or "")[-300:],
            "new_ip": is_new,
            "total_hits": info.get("hits", 1),
        }
    )
    if is_new:
        print(f"[security] new ip {ip}: {method} {path}")
    return is_new, info


def read_security_log_tail(limit=100):
    """Return the last `limit` parsed log lines (oldest first). Never raises."""
    try:
        limit = max(1, min(int(limit), 1000))
    except (TypeError, ValueError):
        limit = 100
    try:
        with open(SECURITY_LOG, "r", encoding="utf-8") as f:
            lines = f.readlines()[-limit:]
    except (FileNotFoundError, OSError):
        return []
    events = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            events.append({"ts": "", "event": "raw", "path": line})
    return events


def is_blocked(client_ip, blocked_ips, blocked_networks, auto_blocks=None):
    if not client_ip:
        return False
    if client_ip in blocked_ips:
        return True
    if auto_blocks and client_ip in auto_blocks:
        return True
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    return any(addr in net for net in blocked_networks)


def _pending_known_ips(known, blocked_ips, blocked_networks, auto_blocks,
                       whitelist_ips, whitelist_networks):
    """Return only undecided IPs: hide blocked + whitelisted.

    `known` is the raw {ip: info} table. An IP is dropped when it is
    whitelisted (exact or CIDR) or blocked (manual exact/CIDR or auto).
    Never raises; unparseable keys are kept (safer to review than to hide).
    """
    try:
        pending = {}
        for ip, info in (known or {}).items():
            try:
                if is_whitelisted(ip, whitelist_ips, whitelist_networks):
                    continue
                if is_blocked(ip, blocked_ips, blocked_networks, auto_blocks):
                    continue
            except Exception:
                pass
            pending[ip] = info
        return pending
    except Exception:
        return known if isinstance(known, dict) else {}


def _enrich_known_with_user_agent(known):
    """Backfill missing `last_user_agent` from security.log. Never raises.

    Older known_ips.json entries predate user-agent tracking; the log
    already has it, so overlay the latest seen UA per IP when the stored
    entry has none. Returns a new dict (does not persist to disk — new
    sightings persist via track_known_ip).
    """
    try:
        if not known:
            return known if isinstance(known, dict) else {}
        needs = [ip for ip, info in known.items()
                 if not (isinstance(info, dict) and info.get("last_user_agent"))]
        if not needs:
            return known
        need_set = set(needs)
        latest_ua = {}
        # read_security_log_tail returns events oldest-first; reverse so the
        # first match is the most recently recorded user agent.
        for event in reversed(read_security_log_tail(1000)):
            try:
                ip = str(event.get("ip") or "").strip()
                ua = str(event.get("user_agent") or "").strip()
            except Exception:
                continue
            if ip in need_set and ua and ip not in latest_ua:
                latest_ua[ip] = ua[-300:]
            if len(latest_ua) >= len(need_set):
                break
        if not latest_ua:
            return known
        enriched = {}
        for ip, info in known.items():
            if ip in latest_ua and isinstance(info, dict) and not info.get("last_user_agent"):
                info = {**info, "last_user_agent": latest_ua[ip]}
            enriched[ip] = info
        return enriched
    except Exception:
        return known if isinstance(known, dict) else {}


def _record_404(ip, threshold, window_s):
    """Track a 404; return True if the rate threshold just tripped."""
    now = time.monotonic()
    with _lock:
        dq = _404_hits[ip]
        dq.append(now)
        while dq and now - dq[0] > window_s:
            dq.popleft()
        return len(dq) >= threshold


def register_ip_blocking(flask_app):
    try:
        flask_app.jinja_env.filters["fmt_ts"] = format_ts
    except Exception:
        pass

    @flask_app.before_request
    def _block_denied_ips():
        from flask import jsonify, request

        blocked_ips, blocked_networks, enabled = load_blocklist()
        auto_blocks = load_auto_blocks()
        whitelist_ips, whitelist_nets = load_whitelist()
        auto_cfg, extra_patterns = load_auto_config()
        conn_ip = connection_ip(request)
        if conn_ip and not is_trusted(conn_ip) and not is_whitelisted(conn_ip, whitelist_ips, whitelist_nets):
            try:
                full = request.full_path
            except Exception:
                full = request.path
            track_known_ip(
                conn_ip,
                path=full,
                method=request.method or "",
                user_agent=request.headers.get("User-Agent", ""),
            )
        # Whitelist wins over every blocklist.
        for candidate in client_ips_from_request(request):
            if is_whitelisted(candidate, whitelist_ips, whitelist_nets):
                return None
        for candidate in client_ips_from_request(request):
            if is_blocked(candidate, blocked_ips, blocked_networks, auto_blocks):
                # Browsers get a readable page; API/fetch callers get JSON.
                accepts_html = "text/html" in (request.headers.get("Accept") or "").lower()
                if request.method in {"GET", "HEAD"} and accepts_html:
                    from flask import render_template

                    return render_template(
                        "resource_blocked.html",
                        ip=connection_ip(request),
                        reason="This IP is blocked. Unblock it from the Security page to restore access.",
                    ), 403
                return jsonify({"ok": False, "message": "Forbidden"}), 403
        if not enabled:
            return None

        # Instant block on known probe signatures.
        try:
            full = request.full_path  # path + query string
        except Exception:
            full = request.path
        matched = match_suspicious(full, extra_patterns)
        if matched and auto_cfg.get("enabled", True):
            ip = connection_ip(request)
            if ip and not is_trusted(ip) and not is_whitelisted(ip, whitelist_ips, whitelist_nets):
                auto_block_ip(ip, f"vulnerability-probe pattern: {matched}", full)
                _append_security_log(
                    {
                        "ts": _now_iso(),
                        "event": "auto-block",
                        "ip": ip,
                        "method": request.method or "",
                        "path": (full or "")[-500:],
                        "reason": f"vulnerability-probe pattern: {matched}",
                    }
                )
                return jsonify({"ok": False, "message": "Forbidden"}), 403
        return None

    @flask_app.after_request
    def _track_enumeration(response):
        from flask import request

        try:
            auto_cfg, _ = load_auto_config()
            if not auto_cfg.get("enabled", True):
                return response
            if response.status_code != 404:
                return response
            # Don't count probes already handled, or our own traffic.
            if request.path.startswith("/security/"):
                return response
            ip = connection_ip(request)
            if not ip or is_trusted(ip):
                return response
            if is_whitelisted(ip):
                return response
            if _record_404(
                ip,
                int(auto_cfg.get("not_found_threshold", 10)),
                int(auto_cfg.get("not_found_window_s", 60)),
            ):
                reason = (
                    f"enumeration: {auto_cfg.get('not_found_threshold', 10)}x 404 "
                    f"in {auto_cfg.get('not_found_window_s', 60)}s"
                )
                auto_block_ip(ip, reason, request.path)
                _append_security_log(
                    {
                        "ts": _now_iso(),
                        "event": "auto-block",
                        "ip": ip,
                        "method": request.method or "",
                        "path": (request.path or "")[-500:],
                        "reason": reason,
                    }
                )
        except Exception:
            pass
        return response

    @flask_app.get("/security/blocks")
    def security_blocks():
        from flask import jsonify

        blocked_ips, blocked_networks, _ = load_blocklist()
        whitelist_ips, whitelist_nets = load_whitelist()
        auto_blocks = load_auto_blocks()
        pending = _pending_known_ips(
            _load_known_ips(), blocked_ips, blocked_networks,
            auto_blocks, whitelist_ips, whitelist_nets,
        )
        return jsonify({
            "ok": True,
            "manual_ips": sorted(blocked_ips),
            "manual_cidrs": [str(n) for n in blocked_networks],
            "auto": auto_blocks,
            "whitelist": {
                "ips": sorted(whitelist_ips),
                "cidrs": [str(n) for n in whitelist_nets],
            },
            "known_ip_count": len(pending),
        }), 200

    @flask_app.get("/security/log")
    def security_log_tail():
        from flask import jsonify, request

        return jsonify({
            "ok": True,
            "log_path": str(SECURITY_LOG),
            "events": read_security_log_tail(request.args.get("limit", "100")),
        }), 200

    @flask_app.get("/security/known")
    def security_known():
        from flask import jsonify, request

        try:
            limit = max(1, min(int(request.args.get("limit", "100")), 1000))
        except (TypeError, ValueError):
            limit = 100
        blocked_ips, blocked_networks, _ = load_blocklist()
        auto_blocks = load_auto_blocks()
        whitelist_ips, whitelist_nets = load_whitelist()
        data = _pending_known_ips(
            _load_known_ips(), blocked_ips, blocked_networks,
            auto_blocks, whitelist_ips, whitelist_nets,
        )
        data = _enrich_known_with_user_agent(data)
        items = sorted(
            data.items(), key=lambda kv: str((kv[1] or {}).get("last_seen", "")), reverse=True
        )[:limit]
        return jsonify({
            "ok": True,
            "total": len(data),
            "ips": [
                {"ip": ip, **(info if isinstance(info, dict) else {})}
                for ip, info in items
            ],
        }), 200

    @flask_app.post("/security/whitelist")
    def security_whitelist_add():
        from flask import jsonify, request

        data = request.get_json(silent=True) or request.form
        ip = str(data.get("ip") or "").strip()
        cidr = str(data.get("cidr") or "").strip()
        if not ip and not cidr:
            return jsonify({"ok": False, "message": "Provide ip or cidr"}), 400
        ips, nets = load_whitelist()
        if ip:
            try:
                ipaddress.ip_address(ip)
            except ValueError:
                return jsonify({"ok": False, "message": f"Invalid ip: {ip}"}), 400
            ips.add(ip)
        if cidr:
            try:
                nets.append(ipaddress.ip_network(cidr, strict=False))
            except ValueError:
                return jsonify({"ok": False, "message": f"Invalid cidr: {cidr}"}), 400
        # De-dupe networks, and drop auto-blocks that are now whitelisted.
        seen = set()
        unique_nets = []
        for net in nets:
            key = str(net)
            if key not in seen:
                seen.add(key)
                unique_nets.append(net)
        if not save_whitelist(ips, unique_nets):
            return jsonify({"ok": False, "message": "Saving whitelist failed"}), 500
        for candidate in ([ip] if ip else []):
            unblock_auto_ip(candidate)
        return jsonify({
            "ok": True,
            "message": "Whitelisted",
            "whitelist": {
                "ips": sorted(ips),
                "cidrs": sorted(str(n) for n in unique_nets),
            },
        }), 200

    @flask_app.post("/security/unwhitelist")
    def security_whitelist_remove():
        from flask import jsonify, request

        data = request.get_json(silent=True) or request.form
        ip = str(data.get("ip") or "").strip()
        cidr = str(data.get("cidr") or "").strip()
        if not ip and not cidr:
            return jsonify({"ok": False, "message": "Provide ip or cidr"}), 400
        ips, nets = load_whitelist()
        if ip:
            ips.discard(ip)
        if cidr:
            try:
                target = ipaddress.ip_network(cidr, strict=False)
            except ValueError:
                return jsonify({"ok": False, "message": f"Invalid cidr: {cidr}"}), 400
            nets = [n for n in nets if n != target]
        if not save_whitelist(ips, nets):
            return jsonify({"ok": False, "message": "Saving whitelist failed"}), 500
        return jsonify({
            "ok": True,
            "message": "Removed from whitelist",
            "whitelist": {
                "ips": sorted(ips),
                "cidrs": [str(n) for n in nets],
            },
        }), 200

    @flask_app.post("/security/unblock")
    def security_unblock():
        from flask import jsonify, request

        data = request.get_json(silent=True) or request.form
        ip = str(data.get("ip") or "").strip()
        if not ip:
            return jsonify({"ok": False, "message": "Missing ip"}), 400
        if unblock_auto_ip(ip):
            return jsonify({"ok": True, "message": f"Unblocked {ip}"}), 200
        return jsonify({"ok": False, "message": "IP not in auto-block list"}), 404

    @flask_app.post("/security/block")
    def security_block_add():
        from flask import jsonify, request

        data = request.get_json(silent=True) or request.form
        ok, message = block_manual_ip(
            str(data.get("ip") or ""), str(data.get("reason") or "")
        )
        return jsonify({"ok": ok, "message": message}), 200 if ok else 400

    @flask_app.post("/security/manual-unblock")
    def security_block_remove():
        from flask import jsonify, request

        data = request.get_json(silent=True) or request.form
        ip = str(data.get("ip") or "").strip()
        if not ip:
            return jsonify({"ok": False, "message": "Missing ip"}), 400
        if unblock_manual_ip(ip):
            return jsonify({"ok": True, "message": f"Unblocked {ip}"}), 200
        return jsonify({"ok": False, "message": "IP not in manual blocklist"}), 404

    @flask_app.get("/security")
    def security_view():
        from flask import render_template

        manual_ips, manual_cidrs = load_blocklist_details()
        whitelist_ips, whitelist_nets = load_whitelist()
        auto_blocks = load_auto_blocks()
        blocked_ips, blocked_networks, _ = load_blocklist()
        known = _pending_known_ips(
            _load_known_ips(), blocked_ips, blocked_networks,
            auto_blocks, whitelist_ips, whitelist_nets,
        )
        known = _enrich_known_with_user_agent(known)
        known_items = sorted(
            known.items(), key=lambda kv: str((kv[1] or {}).get("last_seen", "")), reverse=True
        )[:500]
        auto_cfg, _ = load_auto_config()
        return render_template(
            "resource_security.html",
            manual_ips=manual_ips,
            manual_cidrs=manual_cidrs,
            whitelist_ips=sorted(whitelist_ips),
            whitelist_cidrs=sorted(str(n) for n in whitelist_nets),
            auto_blocks=[
                {"ip": ip, **(info if isinstance(info, dict) else {})}
                for ip, info in sorted(
                    auto_blocks.items(),
                    key=lambda kv: str((kv[1] or {}).get("last_seen", "")),
                    reverse=True,
                )
            ],
            known_ips=[
                {"ip": ip, **(info if isinstance(info, dict) else {})}
                for ip, info in known_items
            ],
            recent_events=read_security_log_tail(200),
            auto_cfg=auto_cfg,
        ), 200
