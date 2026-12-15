"""Fleet: one codebase, many petrol pumps.

MASTER  = the site with no LICENCE_KEY (Sai Fuel Mart). It keeps the list of client pumps (pump.fleet_pumps),
          their licence, their name/branding and which features each one has, and tells GitHub which client
          repositories get every code update.
CLIENT  = a pump's own deployment (its own Vercel + Supabase) with LICENCE_KEY + LICENCE_SERVER set. It checks in with
          the master every few hours: gets its status (active / suspended / expiry), its pump name and features.
          If the master can't be reached it keeps working on the last answer for a grace period.
"""
import json
import os
import secrets
import time
from datetime import date, timedelta

GRACE_DAYS = 10            # client keeps working this long without reaching the master
EXPIRY_GRACE = 3           # days after "valid until" before the pump locks
CHECK_EVERY = 6 * 3600     # seconds between check-ins

# feature key → (label, endpoint prefixes it guards). Everything not listed is always on.
FEATURES = {
    "tally": ("Tally Excel, XML and the Tally robot", ("tally.",)),
    "bill_messages": ("Bill Messages (photo → totals message)", ("messages.",)),
    "ai_scan": ("AI page reading (credit slip pages, Daily Closing photo)",
                ("transport.scan", "day.closing_scan")),
    "whatsapp": ("WhatsApp assistant", ("api_wa.",)),
    "insights": ("Business Insights", ("reports.insights",)),
    "digital": ("Digital Collection report", ("reports.digital",)),
    "salary": ("Salary sheet", ("staff.salary",)),
    "proofs": ("Photo proofs (dip / nozzle)", ("proofs.",)),
}
# a new client pump starts with these switched off (they need extra setup: own Tally workbook, own keys …)
CLIENT_OFF_BY_DEFAULT = ("tally", "whatsapp")

PROFILE_KEYS = ("station_name", "brand_tagline", "station_place", "station_address", "station_phone", "station_gstin")


def is_master():
    return not os.environ.get("LICENCE_KEY")


def is_console():
    """FleetPump console: the site that only manages pumps (FLEET_CONSOLE=1) — no pump of its own."""
    return (os.environ.get("FLEET_CONSOLE") or "").strip().lower() in ("1", "true", "yes", "on")


CONSOLE_OK = ("fleet.", "api_fleet.", "auth.", "static", "service_worker", "health", "manifest")


def server():
    return (os.environ.get("LICENCE_SERVER") or "").rstrip("/")


def version():
    from . import VERSION
    sha = (os.environ.get("VERCEL_GIT_COMMIT_SHA") or "")[:7]
    return f"{VERSION}{' · ' + sha if sha else ''}"


def new_key():
    return "PMP-" + "-".join(secrets.token_hex(3).upper() for _ in range(4))


# ------------------------------------------------------------------ settings helpers
def _get(cur, key, default=None):
    cur.execute("SELECT value FROM settings WHERE key=%s", (key,))
    r = cur.fetchone()
    if not r:
        return default
    try:
        return json.loads(r["value"])
    except Exception:
        return r["value"]


def _put(cur, key, value):
    cur.execute("""INSERT INTO settings (key, value) VALUES (%s,%s)
                   ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value""",
                (key, value if isinstance(value, str) else json.dumps(value)))


# ------------------------------------------------------------------ features
_memo = {"t": 0.0, "f": None, "s": None}


def _load(force=False):
    """Features + licence state, cached for 60 s per process."""
    if not force and _memo["f"] is not None and time.time() - _memo["t"] < 60:
        return _memo["f"], _memo["s"]
    from . import db
    with db.tx() as cur:
        if is_master():
            f = _get(cur, "fleet_self_features", {}) or {}
            s = None
        else:
            s = _get(cur, "licence_state", {}) or {}
            f = s.get("features") or {}
    _memo.update(t=time.time(), f=f, s=s)
    return f, s


def feature_on(name):
    """True unless this pump has the feature switched off (unknown names are always on)."""
    if name not in FEATURES and not name.startswith("x_"):
        return True
    try:
        f, _ = _load()
    except Exception:
        return True
    return bool(f.get(name, True))


def feature_for_endpoint(endpoint):
    for k, (_, prefixes) in FEATURES.items():
        if endpoint and endpoint.startswith(prefixes):
            return k
    return None


# ------------------------------------------------------------------ client: check in with the master
def check_in(force=False):
    """Client only. Asks the master for this pump's licence, profile and features (at most every 6 h)."""
    if is_master() or not server():
        return None
    if not force and time.time() - _memo.get("tried", 0.0) < 300:      # this process asked a moment ago
        return None
    _memo["tried"] = time.time()
    import requests
    from . import db
    with db.tx() as cur:
        s = _get(cur, "licence_state", {}) or {}
        if not force and time.time() - float(s.get("checked_at") or 0) < CHECK_EVERY:
            return s
        s["checked_at"] = time.time()                    # even a failed try waits for the next round
        _put(cur, "licence_state", s)
        stats = {}
        try:
            cur.execute("SELECT COUNT(*) AS n FROM users WHERE active")
            stats["users"] = cur.fetchone()["n"]
            cur.execute("SELECT MAX(business_date) AS d FROM days")
            d = cur.fetchone()["d"]
            stats["last_day"] = d.isoformat() if d else None
        except Exception:
            pass
    try:
        from flask import has_request_context, request
        url = request.host_url.rstrip("/") if has_request_context() else ""
    except Exception:
        url = ""
    try:
        r = requests.post(server() + "/api/fleet/checkin", timeout=5,
                          json={"key": os.environ.get("LICENCE_KEY"), "version": version(), "url": url, "stats": stats})
        ans = r.json() if r.ok else {"error": f"HTTP {r.status_code}"}
    except Exception as e:
        ans = {"error": str(e)[:120]}
    with db.tx() as cur:
        s = _get(cur, "licence_state", {}) or {}
        s["checked_at"] = time.time()
        if ans.get("status"):
            s.update(status=ans["status"], valid_until=ans.get("valid_until"), features=ans.get("features") or {},
                     message=ans.get("message") or "", ok_at=time.time(), profile=ans.get("profile") or {}, error="")
            for k, v in (ans.get("profile") or {}).items():   # the pump's own name, place, address … from the master
                if k in PROFILE_KEYS and v:
                    _put(cur, k, v)
        else:
            s["error"] = ans.get("error") or "no answer"
        _put(cur, "licence_state", s)
    _memo["f"] = None
    return s


def lock_reason():
    """Client only: why this pump is locked, or None."""
    if is_master():
        return None
    _, s = _load()
    s = s or {}
    if not s.get("ok_at"):
        return ("This pump has not been activated yet. Check LICENCE_KEY and LICENCE_SERVER in Vercel, "
                "and that the internet is working.") if s.get("error") else None
    if s.get("status") == "suspended":
        return s.get("message") or "This pump's software licence is suspended. Please contact your provider."
    if s.get("status") not in ("active", None):
        return "This pump's software licence is not active. Please contact your provider."
    until = s.get("valid_until")
    if until and date.fromisoformat(until) + timedelta(days=EXPIRY_GRACE) < date.today():
        return f"This pump's software licence ended on {date.fromisoformat(until):%d %b %Y}. Please renew with your provider."
    if time.time() - float(s.get("ok_at") or 0) > GRACE_DAYS * 86400:
        return (f"The software could not confirm its licence for {GRACE_DAYS} days. "
                "Check the internet connection, or contact your provider.")
    return None


def banner():
    """Client only: a gentle warning shown on every page before trouble starts."""
    if is_master():
        return None
    _, s = _load()
    s = s or {}
    until = s.get("valid_until")
    if until:
        left = (date.fromisoformat(until) - date.today()).days
        if left < 0:
            return f"Licence ended on {date.fromisoformat(until):%d %b %Y} — the software stops in {EXPIRY_GRACE + left} day(s). Please renew."
        if left <= 7:
            return f"Licence ends on {date.fromisoformat(until):%d %b %Y} ({left} day{'s' if left != 1 else ''} left). Please renew."
    if s.get("ok_at") and time.time() - float(s["ok_at"]) > 3 * 86400:
        return "The software could not reach the licence server for a few days — check the internet connection."
    return None


# ------------------------------------------------------------------ master: answer a check-in
def answer(cur, payload):
    key = (payload.get("key") or "").strip()
    cur.execute("SELECT * FROM fleet_pumps WHERE licence_key=%s", (key,))
    p = cur.fetchone()
    if not p:
        return {"status": "unknown", "message": "This licence key is not known."}
    cur.execute("""UPDATE fleet_pumps SET last_seen=NOW(), last_version=%s, last_url=COALESCE(NULLIF(%s,''), last_url),
                   last_stats=%s WHERE id=%s""",
                (str(payload.get("version") or "")[:40], str(payload.get("url") or "")[:200],
                 json.dumps(payload.get("stats") or {}), p["id"]))
    profile = {"station_name": p["name"], "brand_tagline": p["tagline"], "station_place": p["place"],
               "station_address": p["address"], "station_phone": p["phone"], "station_gstin": p["gstin"]}
    return {"status": p["status"], "valid_until": p["valid_until"].isoformat() if p["valid_until"] else None,
            "features": p["features"] or {}, "profile": {k: v for k, v in profile.items() if v},
            "message": p["message"] or ""}
