#!/usr/bin/env python3
"""llm-quota fetcher for the DMS LLM Quota widget.

Reads the token files the native CLIs already keep (Claude Code, Codex, and
Antigravity's agy), calls the same usage endpoints those CLIs use for /usage
and /status, and prints one normalized JSON document to stdout. When the
stored Claude Code access token is missing, expired, or about to expire, it
first refreshes it with the stored refresh token (the same OAuth grant Claude
Code uses) and atomically writes the rotated credentials back to
~/.claude/.credentials.json with its original permissions. If the refresh or
the write-back fails, the existing last-good data is reported instead.
Codex credentials are never rewritten.

Google AI / Antigravity (agy) keeps its live OAuth session in the system
keyring (org.freedesktop.secrets). This fetcher reads that token over the
session D-Bus socket using only the Python standard library and queries
Antigravity's fetchAvailableModels and loadCodeAssist endpoints for live
per-family quota. Keyring credentials are never modified or rewritten.

Always exits 0 so the widget can parse the output.
"""
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime

HOME = os.path.expanduser("~")
CACHE_DIR = os.path.join(os.environ.get("XDG_CACHE_HOME", os.path.join(HOME, ".cache")), "llm-quota")
CACHE = os.path.join(CACHE_DIR, "state.json")
TIMEOUT = 10
ANTHROPIC_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
# Public Claude Code client ID (same value Claude Code uses for the token endpoint).
ANTHROPIC_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
REFRESH_MARGIN_S = 300  # refresh 5 minutes before expiry


def now():
    return int(time.time())


def iso_to_epoch(s):
    if not s:
        return None
    try:
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def jwt_exp(tok):
    try:
        p = tok.split(".")[1]
        p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p)).get("exp")
    except Exception:
        return None


def get(url, headers):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode())


def window_label(seconds):
    if not seconds:
        return "?"
    if seconds % 86400 == 0:
        return "%dd" % (seconds // 86400)
    if seconds % 3600 == 0:
        return "%dh" % (seconds // 3600)
    return "%dm" % (seconds // 60)


def window(wid, label, used, window_s, resets_at, primary=True, limit_reached=False):
    return {
        "id": wid, "label": label,
        "used": float(used) if used is not None else None,
        "window_s": window_s, "resets_at": resets_at,
        "primary": primary, "limit_reached": bool(limit_reached),
    }


class MissingCredentials(RuntimeError):
    """Raised when a provider's local credential file/keyring entry is absent."""


ANTHROPIC_CREDS = os.path.join(HOME, ".claude", ".credentials.json")


def load_claude_creds():
    if not os.path.exists(ANTHROPIC_CREDS):
        raise MissingCredentials("~/.claude/.credentials.json not found")
    try:
        with open(ANTHROPIC_CREDS) as fh:
            data = json.load(fh)
    except (OSError, ValueError) as e:
        raise RuntimeError("cannot read ~/.claude/.credentials.json: %s" % e)
    creds = data.get("claudeAiOauth")
    if not isinstance(creds, dict) or not creds:
        raise MissingCredentials("no claudeAiOauth login in ~/.claude/.credentials.json")
    return creds


def save_claude_creds(creds):
    """Atomically write the rotated Claude Code credentials back, preserving
    every other top-level field and the file permissions."""
    try:
        mode = os.stat(ANTHROPIC_CREDS).st_mode & 0o777
    except OSError:
        mode = 0o600
    try:
        with open(ANTHROPIC_CREDS) as fh:
            data = json.load(fh)
    except (OSError, ValueError) as e:
        return "cannot re-read credentials for update: %s" % e
    data["claudeAiOauth"] = creds
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=os.path.dirname(ANTHROPIC_CREDS),
                                         prefix=".credentials-", suffix=".tmp", delete=False) as fh:
            tmp = fh.name
            json.dump(data, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, ANTHROPIC_CREDS)
        return None
    except OSError as e:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
        return "cannot save refreshed credentials: %s" % e


def post_json(url, payload, headers):
    body = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body,
                                headers={"Content-Type": "application/json", **headers},
                                method="POST")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode())


def refresh_claude_token(creds):
    """Refresh the Claude Code OAuth access token with the stored refresh token
    and persist the rotated credentials atomically. Returns fresh creds."""
    refresh_token = creds.get("refreshToken")
    if not refresh_token:
        raise RuntimeError("no refresh token in ~/.claude/.credentials.json; sign in with Claude Code")
    rt_exp = creds.get("refreshTokenExpiresAt")
    if rt_exp and rt_exp / 1000 < now():
        raise RuntimeError("Claude refresh token expired; sign in with Claude Code")
    scopes = creds.get("scopes") or []
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": ANTHROPIC_CLIENT_ID,
    }
    if scopes:
        payload["scope"] = " ".join(scopes)
    j = post_json(ANTHROPIC_TOKEN_URL, payload, {
        "anthropic-beta": "oauth-2025-04-20",
        "User-Agent": "claude-code/2.1 llm-quota",
    })
    access = j.get("access_token")
    expires_in = j.get("expires_in")
    if not access or not isinstance(expires_in, (int, float)) or expires_in <= 0:
        raise RuntimeError("token refresh response missing access_token/expires_in")
    new = dict(creds)
    new["accessToken"] = access
    new["expiresAt"] = int(time.time() * 1000) + int(expires_in * 1000)
    if j.get("refresh_token"):
        new["refreshToken"] = j["refresh_token"]
    rt_in = j.get("refresh_token_expires_in")
    if isinstance(rt_in, (int, float)) and rt_in > 0:
        new["refreshTokenExpiresAt"] = int(time.time() * 1000) + int(rt_in * 1000)
    if j.get("scope"):
        new["scopes"] = str(j["scope"]).split()
    save_warning = save_claude_creds(new)
    return new, save_warning


def fetch_claude():
    creds = load_claude_creds()
    save_warning = None
    refreshed = False
    exp = creds.get("expiresAt")
    if not exp or exp / 1000 < now() + REFRESH_MARGIN_S:
        creds, save_warning = refresh_claude_token(creds)
        refreshed = True
    try:
        j = get("https://api.anthropic.com/api/oauth/usage", {
            "Authorization": "Bearer " + creds["accessToken"],
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "claude-code/2.1 llm-quota",
        })
    except urllib.error.HTTPError as e:
        if e.code == 401 and not refreshed:
            creds, save_warning = refresh_claude_token(creds)
            j = get("https://api.anthropic.com/api/oauth/usage", {
                "Authorization": "Bearer " + creds["accessToken"],
                "anthropic-beta": "oauth-2025-04-20",
                "User-Agent": "claude-code/2.1 llm-quota",
            })
        else:
            raise
    locked = any((j.get(k) or {}).get("locked_reason") for k in ("five_hour", "seven_day"))
    windows = []
    for lim in j.get("limits") or []:
        kind, pct, rs = lim.get("kind"), lim.get("percent"), iso_to_epoch(lim.get("resets_at"))
        reached = locked or (pct is not None and pct >= 100)
        if kind == "session":
            windows.append(window("5h", "5h", pct, 18000, rs, True, reached))
        elif kind == "weekly_all":
            windows.append(window("7d", "7d", pct, 604800, rs, True, reached))
        elif kind == "weekly_scoped":
            name = (((lim.get("scope") or {}).get("model") or {}).get("display_name")) or "scoped"
            windows.append(window("7d_" + name.lower(), "7d " + name, pct, 604800, rs, False, reached))
    if not windows:
        fh, sd = j.get("five_hour") or {}, j.get("seven_day") or {}
        if sd:
            windows.append(window("7d", "7d", sd.get("utilization"), 604800, iso_to_epoch(sd.get("resets_at")), True, locked))
        if fh:
            windows.append(window("5h", "5h", fh.get("utilization"), 18000, iso_to_epoch(fh.get("resets_at")), True, locked))
    windows.sort(key=lambda w: (0 if w["primary"] else 1, -(w.get("window_s") or 0)))
    notes = []
    eu = j.get("extra_usage") or {}
    if eu.get("is_enabled"):
        scale = 10 ** (eu.get("decimal_places") or 2)
        lim, used = eu.get("monthly_limit"), eu.get("used_credits") or 0
        if lim is not None:
            notes.append("Extra usage on: %.2f of %.2f %s this month" % (used / scale, lim / scale, eu.get("currency") or "USD"))
        if eu.get("spend_limit_reached"):
            notes.append("Extra-usage spend limit reached")
    if save_warning:
        notes.append("Token refreshed but not saved: " + save_warning)
    return {"plan": creds.get("subscriptionType"), "windows": windows, "notes": notes, "limit_reached": locked}



ANTIGRAVITY_API = "https://daily-cloudcode-pa.googleapis.com/v1internal:"


def _dbus_pad(buf, align):
    rem = len(buf) % align
    return buf + (b"\x00" * (align - rem) if rem else b"")


def _dbus_pack_str(s):
    b = s.encode("utf-8")
    return struct.pack("<I", len(b)) + b + b"\x00"


def _dbus_pack_sig(s):
    b = s.encode("utf-8")
    return struct.pack("<B", len(b)) + b + b"\x00"


def _dbus_build_msg(serial, path, iface, member, dest, sig="", body=b""):
    fields = bytearray()
    hdr_fields = [
        (1, "o", _dbus_pack_str(path)),
        (2, "s", _dbus_pack_str(iface)),
        (3, "s", _dbus_pack_str(member)),
        (6, "s", _dbus_pack_str(dest)),
    ]
    if sig:
        hdr_fields.append((8, "g", _dbus_pack_sig(sig)))
    for code, fsig, val in hdr_fields:
        fields = _dbus_pad(fields, 8) + struct.pack("<B", code) + _dbus_pack_sig(fsig) + val
    hdr = _dbus_pad(bytearray(struct.pack("<BBBBIII", ord("l"), 1, 0, 1, len(body), serial, len(fields))) + fields, 8)
    return bytes(hdr) + body


def _dbus_recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("D-Bus connection closed")
        buf += chunk
    return bytes(buf)


def _dbus_read_msg(sock):
    _, mtype, _, _, blen, serial, flen = struct.unpack("<BBBBIII", _dbus_recv_exact(sock, 16))
    _dbus_recv_exact(sock, flen + ((8 - (flen % 8)) % 8))
    return mtype, serial, _dbus_recv_exact(sock, blen)


def _dbus_read_str(buf, off):
    off = (off + 3) & ~3
    n = struct.unpack_from("<I", buf, off)[0]
    return buf[off + 4:off + 4 + n].decode("utf-8"), off + 4 + n + 1


def _read_antigravity_keyring_once(path):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    sess = None
    try:
        s.connect(path)
        s.sendall(b"\x00AUTH EXTERNAL " + str(os.getuid()).encode().hex().encode() + b"\r\n")
        line = b""
        while not line.endswith(b"\r\n"):
            chunk = s.recv(1)
            if not chunk:
                raise RuntimeError("D-Bus auth failed")
            line += chunk
        if not line.startswith(b"OK "):
            raise RuntimeError("D-Bus auth rejected")
        s.sendall(b"BEGIN\r\n")
        serial = 1

        def call(obj, iface, member, dest, sig="", body=b""):
            nonlocal serial
            s.sendall(_dbus_build_msg(serial, obj, iface, member, dest, sig, body))
            serial += 1
            while True:
                mt, _, rb = _dbus_read_msg(s)
                if mt == 2:
                    return rb
                if mt == 3:
                    msg, _ = _dbus_read_str(rb, 0)
                    raise RuntimeError("D-Bus error: " + msg)

        call("/org/freedesktop/DBus", "org.freedesktop.DBus", "Hello", "org.freedesktop.DBus")
        open_body = _dbus_pad(bytearray(_dbus_pack_str("plain")) + _dbus_pack_sig("s"), 4) + _dbus_pack_str("")
        rb = call("/org/freedesktop/secrets", "org.freedesktop.Secret.Service", "OpenSession",
                  "org.freedesktop.secrets", "sv", bytes(open_body))
        _, off = _dbus_read_str(rb, 1 + rb[0] + 1)
        sess, _ = _dbus_read_str(rb, off)

        try:
            arr = bytearray()
            for k, v in (("service", "gemini"), ("username", "antigravity")):
                arr = _dbus_pad(arr, 8) + _dbus_pack_str(k)
                arr = _dbus_pad(arr, 4) + _dbus_pack_str(v)
            search_body = struct.pack("<I", len(arr)) + b"\x00\x00\x00\x00" + arr
            rb = call("/org/freedesktop/secrets", "org.freedesktop.Secret.Service", "SearchItems",
                      "org.freedesktop.secrets", "a{ss}", search_body)
            nbytes = struct.unpack_from("<I", rb, 0)[0]
            if nbytes == 0:
                locked_len = struct.unpack_from("<I", rb, 4)[0] if len(rb) >= 8 else 0
                if locked_len > 0:
                    raise RuntimeError("system keyring is locked; unlock keyring to refresh Antigravity")
                raise MissingCredentials("no Antigravity login in system keyring; run agy to sign in")
            item_path, _ = _dbus_read_str(rb, 4)
            rb = call(item_path, "org.freedesktop.Secret.Item", "GetSecret",
                      "org.freedesktop.secrets", "o", _dbus_pack_str(sess))
            _, off = _dbus_read_str(rb, 0)
            off = (off + 3) & ~3
            off += 4 + struct.unpack_from("<I", rb, off)[0]
            off = (off + 3) & ~3
            vlen = struct.unpack_from("<I", rb, off)[0]
            return json.loads(rb[off + 4:off + 4 + vlen].decode("utf-8"))
        finally:
            if sess:
                try:
                    call(sess, "org.freedesktop.Secret.Session", "Close",
                         "org.freedesktop.secrets")
                except Exception:
                    pass
    finally:
        s.close()


def read_antigravity_keyring():
    """Read the agy OAuth session JSON from org.freedesktop.secrets over D-Bus."""
    addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    if addr.startswith("unix:path="):
        path = addr.split("unix:path=", 1)[1].split(",")[0]
    else:
        path = "/run/user/%d/bus" % os.getuid()
    for attempt in range(2):
        try:
            return _read_antigravity_keyring_once(path)
        except MissingCredentials:
            raise
        except (OSError, RuntimeError) as exc:
            if attempt == 0 and (isinstance(exc, OSError) or str(exc).startswith("D-Bus ")):
                time.sleep(0.15)
                continue
            raise


def _antigravity_family(model_id):
    low = model_id.lower()
    if low.startswith("gemini"):
        return "gemini", "Gemini"
    if low.startswith("claude"):
        return "claude", "Claude"
    return "other", "Other"


def _find_agy_bin():
    found = shutil.which("agy")
    if found:
        return found
    candidate = os.path.join(HOME, ".local", "bin", "agy")
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return None


def _normalize_reset(raw):
    rs = iso_to_epoch(raw)
    return rs if rs and rs > 0 else None


def _windows_from_agy_groups(groups):
    windows = []
    any_reached = False
    has_gemini = any(
        "gemini" in str(g.get("name") or "").lower()
        or any(str(b.get("id") or "").lower().startswith("gemini") for b in (g.get("buckets") or []) if isinstance(b, dict))
        for g in groups if isinstance(g, dict)
    )
    for idx, grp in enumerate(groups):
        if not isinstance(grp, dict):
            continue
        gname = str(grp.get("name") or "")
        buckets = [b for b in (grp.get("buckets") or []) if isinstance(b, dict)]
        is_primary = (
            ("gemini" in gname.lower() or any(str(b.get("id") or "").lower().startswith("gemini") for b in buckets))
            if has_gemini else (idx == 0)
        )
        # Put weekly (7d) before 5h to match Antigravity and Claude/Codex ordering.
        buckets.sort(key=lambda b: 0 if str(b.get("window") or "").lower() in ("weekly", "7d") else 1)
        for b in buckets:
            rem = b.get("remaining_fraction")
            if rem is None:
                rem = b.get("remainingFraction")
            if rem is None:
                continue
            rem = float(rem)
            used = round(max(0.0, min(100.0, (1.0 - rem) * 100.0)), 1)
            reached = rem <= 0.0
            rs = _normalize_reset(b.get("reset_time") or b.get("resetTime"))
            win_kind = str(b.get("window") or b.get("id") or b.get("bucketId") or "").lower()
            if win_kind in ("weekly", "7d") or "weekly" in win_kind:
                base_id, base_label, ws = "7d", "7d", 604800
            elif win_kind in ("5h", "hourly") or "5h" in win_kind:
                base_id, base_label, ws = "5h", "5h", 18000
            else:
                base_id = str(b.get("id") or b.get("bucketId") or win_kind or "quota")
                base_label = str(b.get("name") or b.get("displayName") or base_id)
                ws = None
            if is_primary:
                any_reached = any_reached or reached
                windows.append(window(base_id, base_label, used, ws, rs, True, reached))
            elif used > 0.0 or rs is not None:
                any_reached = any_reached or reached
                windows.append(window("3p_" + base_id, "3p " + base_label, used, ws, rs, False, reached))
    return windows, any_reached


def fetch_antigravity():
    """Fetch live Google AI / Antigravity quota via `agy usage --json`."""
    data = read_antigravity_keyring()
    tok_obj = data.get("token") if isinstance(data, dict) else None
    access = tok_obj.get("access_token") if isinstance(tok_obj, dict) else None
    if not access:
        raise MissingCredentials("no Antigravity access token in keyring; run agy to sign in")

    windows = []
    any_reached = False
    used_cli = False

    agy_bin = _find_agy_bin()
    if agy_bin:
        try:
            res = subprocess.run(
                [agy_bin, "usage", "--json"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=20,
            )
            if res.returncode == 0 and res.stdout.strip():
                payload = json.loads(res.stdout)
                if payload.get("status") == "SUCCESS":
                    groups = ((payload.get("command") or {}).get("data") or {}).get("groups") or []
                    windows, any_reached = _windows_from_agy_groups(groups)
                    if windows:
                        used_cli = True
        except Exception:
            pass

    # Re-read keyring if token was expired (agy usage refreshes it in-place).
    exp = iso_to_epoch(tok_obj.get("expiry"))
    if used_cli and exp and exp < now():
        try:
            data = read_antigravity_keyring()
            tok_obj = data.get("token") if isinstance(data, dict) else None
            access = tok_obj.get("access_token") if isinstance(tok_obj, dict) else access
            exp = iso_to_epoch(tok_obj.get("expiry"))
        except Exception:
            pass

    headers = {
        "Authorization": "Bearer " + access,
        "User-Agent": "antigravity/1.0 llm-quota",
    }

    plan = "Antigravity"
    if not exp or exp >= now():
        try:
            ca = post_json(ANTIGRAVITY_API + "loadCodeAssist", {"metadata": {"ideType": "ANTIGRAVITY"}}, headers)
            tier = ca.get("paidTier") or ca.get("currentTier") or {}
            if isinstance(tier, dict) and tier.get("name"):
                plan = tier["name"]
        except Exception:
            pass

    if not used_cli:
        if exp and exp < now():
            raise RuntimeError("Antigravity token expired; run agy once to refresh")
        fm = post_json(ANTIGRAVITY_API + "fetchAvailableModels", {}, headers)
        fam_buckets = {}
        for mname, mdata in (fm.get("models") or {}).items():
            if not isinstance(mdata, dict):
                continue
            qi = mdata.get("quotaInfo")
            if not isinstance(qi, dict) or not qi.get("resetTime"):
                continue
            rem = qi.get("remainingFraction")
            if rem is None:
                continue
            fid, flabel = _antigravity_family(mname)
            rs = _normalize_reset(qi.get("resetTime"))
            prev = fam_buckets.get(fid)
            if prev is None or float(rem) < prev[1]:
                fam_buckets[fid] = (flabel, float(rem), rs)
        if "gemini" in fam_buckets:
            _, rem, rs = fam_buckets["gemini"]
            used = round(max(0.0, min(100.0, (1.0 - rem) * 100.0)), 1)
            reached = rem <= 0.0
            any_reached = any_reached or reached
            windows.append(window("5h", "5h", used, 18000, rs, True, reached))

    notes = []
    account = data.get("id_token_email") if isinstance(data, dict) else None
    if account:
        notes.append("Account: %s" % account)
    return {"plan": plan, "windows": windows, "notes": notes, "limit_reached": any_reached}


def fetch_codex():
    auth_path = os.path.join(HOME, ".codex", "auth.json")
    if not os.path.exists(auth_path):
        raise MissingCredentials("~/.codex/auth.json not found")
    with open(auth_path) as fh:
        auth = json.load(fh)
    tokens = auth.get("tokens") or {}
    tok, acct = tokens.get("access_token"), tokens.get("account_id")
    if not tok:
        raise MissingCredentials("no ChatGPT login in ~/.codex/auth.json")
    exp = jwt_exp(tok)
    if exp and exp < now():
        raise RuntimeError("Codex token expired; any codex turn refreshes it")
    headers = {"Authorization": "Bearer " + tok, "User-Agent": "codex-cli llm-quota", "Accept": "application/json"}
    if acct:
        headers["ChatGPT-Account-Id"] = acct
    j = get("https://chatgpt.com/backend-api/codex/usage", headers)
    rl = j.get("rate_limit") or {}
    reached = bool(rl.get("limit_reached")) or rl.get("allowed") is False
    windows = []
    for key in ("primary_window", "secondary_window"):
        w = rl.get(key)
        if not w:
            continue
        ws = w.get("limit_window_seconds")
        lab = window_label(ws)
        windows.append(window(lab, lab, w.get("used_percent"), ws, w.get("reset_at"), True, reached))
    windows.sort(key=lambda w: -(w.get("window_s") or 0))
    notes = []
    rc = (j.get("rate_limit_reset_credits") or {}).get("available_count")
    if rc:
        notes.append("Limit-reset credits available: %d" % rc)
    cr = j.get("credits") or {}
    if cr.get("has_credits"):
        notes.append("Credit balance: %s" % cr.get("balance"))
    if (j.get("spend_control") or {}).get("reached"):
        notes.append("Spend control reached")
    return {"plan": j.get("plan_type"), "windows": windows, "notes": notes, "limit_reached": reached}


def find_key(obj, key):
    if isinstance(obj, dict):
        if key in obj and isinstance(obj[key], dict):
            return obj[key]
        for v in obj.values():
            r = find_key(v, key)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_key(v, key)
            if r:
                return r
    return None


def codex_from_sessions():
    """Fallback: the newest rate_limits snapshot Codex wrote to its own session logs."""
    root = os.path.join(HOME, ".codex", "sessions")
    files = []
    for dp, _, fn in os.walk(root):
        for f in fn:
            if f.endswith(".jsonl"):
                p = os.path.join(dp, f)
                files.append((os.path.getmtime(p), p))
    files.sort(reverse=True)
    for mtime, p in files[:5]:
        last = None
        with open(p, "rb") as fh:
            for line in fh:
                if b'"rate_limits"' in line:
                    last = line
        if not last:
            continue
        try:
            obj = json.loads(last)
        except ValueError:
            continue
        rl = find_key(obj, "rate_limits")
        if not rl:
            continue
        reached = bool(rl.get("rate_limit_reached_type"))
        windows = []
        for key in ("primary", "secondary"):
            w = rl.get(key)
            if not w:
                continue
            ws = (w.get("window_minutes") or 0) * 60
            lab = window_label(ws)
            windows.append(window(lab, lab, w.get("used_percent"), ws, w.get("resets_at"), True, reached))
        return {"plan": rl.get("plan_type"), "windows": windows, "notes": ["From the last Codex session log"],
                "limit_reached": reached, "fetched_at": iso_to_epoch(obj.get("timestamp")) or int(mtime)}
    return None


NETWORK_ERRNOS = {-3, -2, 101, 110, 111, 113}  # EAI_AGAIN, EAI_NONAME, ENETUNREACH, ETIMEDOUT, ECONNREFUSED, EHOSTUNREACH


def classify(exc):
    """Return (message, is_network_problem) for an exception from a fetch."""
    if isinstance(exc, urllib.error.HTTPError):
        msg = "HTTP %d from usage endpoint" % exc.code
        if exc.code in (401, 403):
            msg += " (login expired; use the CLI once to refresh)"
        elif exc.code == 429:
            msg += " (rate limited; will retry)"
        elif exc.code >= 500:
            msg += " (provider outage; will retry)"
        return msg, exc.code >= 500 or exc.code == 429
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "offline: request timed out", True
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return "offline: request timed out", True
        errno = getattr(reason, "errno", None)
        if errno in NETWORK_ERRNOS or isinstance(reason, (socket.gaierror, ConnectionError, OSError)):
            return "offline: %s" % (getattr(reason, "strerror", None) or reason), True
        return "network error: %s" % reason, True
    if isinstance(exc, (ConnectionError, OSError)) and getattr(exc, "errno", None) in NETWORK_ERRNOS:
        return "offline: %s" % (exc.strerror or exc), True
    return str(exc), False


def load_cache():
    try:
        with open(CACHE) as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_cache(cache):
    try:
        os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
        # Separate display widgets can finish at the same time.
        with tempfile.NamedTemporaryFile(mode="w", dir=CACHE_DIR, prefix="state-", delete=False) as fh:
            tmp = fh.name
            try:
                os.chmod(tmp, 0o600)
                json.dump(cache, fh)
                fh.flush()
                os.replace(tmp, CACHE)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
    except OSError:
        pass


def main():
    cache = load_cache()
    out = {"fetched_at": now(), "providers": [], "offline": False}
    specs = [("claude", "Claude", fetch_claude, None), ("codex", "Codex", fetch_codex, codex_from_sessions), ("antigravity", "Antigravity", fetch_antigravity, None)]
    network_failures = 0
    configured_count = 0
    for pid, name, fetch, fallback in specs:
        entry = {"id": pid, "name": name, "ok": False, "stale": False, "missing_creds": False,
                 "error": None, "network_error": False,
                 "fetched_at": None, "plan": None, "windows": [], "notes": [], "limit_reached": False}
        try:
            entry.update(fetch())
            entry.update(ok=True, fetched_at=now())
            configured_count += 1
            cache[pid] = {k: entry[k] for k in ("plan", "windows", "notes", "limit_reached", "fetched_at")}
        except MissingCredentials as e:
            entry["missing_creds"] = True
            entry["error"] = str(e)
        except Exception as e:  # noqa: BLE001 - every failure must still yield JSON
            configured_count += 1
            msg, is_net = classify(e)
            entry["error"] = msg
            entry["network_error"] = is_net
            network_failures += 1 if is_net else 0
        if not entry["ok"] and not entry["missing_creds"]:
            fb = None
            if fallback:
                try:
                    fb = fallback()
                except Exception:  # noqa: BLE001
                    fb = None
            prev = cache.get(pid)
            src = fb if fb and (not prev or (fb.get("fetched_at") or 0) >= (prev.get("fetched_at") or 0)) else prev
            if src:
                for k in ("plan", "windows", "notes", "limit_reached", "fetched_at"):
                    if k in src:
                        entry[k] = src[k]
                entry["stale"] = True
        out["providers"].append(entry)
    out["offline"] = configured_count > 0 and network_failures == configured_count
    save_cache(cache)
    print(json.dumps(out, separators=(",", ":")))


def _file_stamp(path):
    try:
        st = os.stat(path)
        return "%d:%d" % (int(st.st_mtime_ns), st.st_size)
    except OSError:
        return "missing"


def cred_stamp():
    """Return a fast, zero-network fingerprint of all provider credentials."""
    claude_s = _file_stamp(ANTHROPIC_CREDS)
    codex_s = _file_stamp(os.path.join(HOME, ".codex", "auth.json"))
    agy_s = "missing"
    try:
        data = read_antigravity_keyring()
        tok = data.get("token") if isinstance(data, dict) else None
        if isinstance(tok, dict) and tok.get("expiry"):
            agy_s = str(tok.get("expiry"))
        elif isinstance(data, dict):
            agy_s = "present"
    except Exception:
        agy_s = "err"
    return "%s|%s|%s" % (claude_s, codex_s, agy_s)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--cred-stamp":
        print(cred_stamp())
    else:
        main()
