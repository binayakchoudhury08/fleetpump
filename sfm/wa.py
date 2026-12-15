"""WhatsApp assistant (Meta WhatsApp Cloud API, free test number) — answers the owner from the same data and
rules as the website. Replies are sent inside WhatsApp's 24-hour window (free); messages the assistant starts
by itself (scheduled) are sent only while that window is open, otherwise they wait and are delivered the moment
the owner writes next.

Environment (Vercel):
  WA_TOKEN         permanent access token (System user)            WA_PHONE_ID   test number's "Phone number ID"
  WA_VERIFY_TOKEN  any text you choose (webhook check)             WA_APP_SECRET App secret (checks messages come from Meta)
  WA_OWNERS        who may use it: 919876543210:boss,919812345678:mgr2   (number with 91, a colon, the website username)
"""
import hashlib
import hmac
import json
import os
import re
from datetime import datetime, timedelta
from decimal import Decimal

import requests
from flask import g, has_request_context

from . import db
from .util import IST, UserError, now_ist, today

GRAPH = os.environ.get("WA_GRAPH_URL", "https://graph.facebook.com")


def ver():
    return os.environ.get("WA_API_VERSION", "v23.0")


def provider():
    return "twilio" if os.environ.get("TWILIO_ACCOUNT_SID") else "meta"


def ready():
    if provider() == "twilio":
        return bool(os.environ.get("TWILIO_AUTH_TOKEN") and os.environ.get("TWILIO_WHATSAPP_FROM"))
    return bool(os.environ.get("WA_TOKEN") and os.environ.get("WA_PHONE_ID"))


def twilio_signature_ok(url, params, header):
    """Twilio signs every webhook: base64(HMAC-SHA1(auth token, url + sorted key+value pairs))."""
    import base64
    token = os.environ.get("TWILIO_AUTH_TOKEN", "")
    data = url + "".join(k + params[k] for k in sorted(params))
    want = base64.b64encode(hmac.new(token.encode(), data.encode(), hashlib.sha1).digest()).decode()
    return bool(token) and hmac.compare_digest(want, header or "")


def owners():
    """{phone: username} from WA_OWNERS."""
    out = {}
    for part in os.environ.get("WA_OWNERS", "").split(","):
        if ":" in part:
            ph, user = part.split(":", 1)
            ph = re.sub(r"\D", "", ph)
            if len(ph) == 10:
                ph = "91" + ph
            if ph and user.strip():
                out[ph] = user.strip()
    return out


def mask(phone):
    p = re.sub(r"\D", "", phone or "")
    return (p[:2] + "******" + p[-4:]) if len(p) > 6 else p


def log(kind, detail=""):
    """What happened to each WhatsApp message — shown on the check page (/api/wa/webhook in a browser)."""
    try:
        with db.tx() as cur:
            cur.execute("INSERT INTO wa_log (kind, detail) VALUES (%s,%s)", (kind, str(detail)[:500]))
            cur.execute("DELETE FROM wa_log WHERE id < (SELECT MAX(id) - 200 FROM wa_log)")
    except Exception:
        pass


def signature_ok(raw, header):
    secret = os.environ.get("WA_APP_SECRET", "")
    if not secret:
        return True          # not configured: allowed (owner-number check still applies)
    want = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, header or "")


# ------------------------------------------------------------------ sending / media
def _send(phone, body):
    if provider() == "twilio":
        sid = os.environ.get("TWILIO_ACCOUNT_SID")
        frm = os.environ.get("TWILIO_WHATSAPP_FROM", "+14155238886").replace("whatsapp:", "")
        r = requests.post(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json", timeout=15,
                          auth=(sid, os.environ.get("TWILIO_AUTH_TOKEN")),
                          data={"From": f"whatsapp:{frm}", "To": f"whatsapp:+{phone}", "Body": body["text"]["body"]})
        if r.status_code >= 300:
            import logging
            logging.getLogger("sfm").warning("Twilio send failed %s: %s", r.status_code, r.text[:300])
        return r.status_code < 300
    r = requests.post(f"{GRAPH}/{ver()}/{os.environ.get('WA_PHONE_ID')}/messages", timeout=15,
                      headers={"Authorization": f"Bearer {os.environ.get('WA_TOKEN')}", "Content-Type": "application/json"},
                      json=dict({"messaging_product": "whatsapp", "to": phone}, **body))
    if r.status_code >= 300:
        try:
            err = r.json().get("error", {})
            why = f"{err.get('code', r.status_code)}: {err.get('message', '')} {err.get('error_data', {}).get('details', '')}"
        except Exception:
            why = f"{r.status_code}: {r.text[:200]}"
        log("send failed", f"to {mask(phone)} — Meta says {why}")
    else:
        log("replied", f"to {mask(phone)} (accepted by Meta — waiting for its delivery report)")
    return r.status_code < 300


def send_text(phone, text):
    """Plain text; long texts are split at line breaks (WhatsApp limit 4096 characters)."""
    ok, chunk = True, ""
    limit = 1500 if provider() == "twilio" else 3800          # Twilio WhatsApp: 1,600 characters per message
    for line in (text or "").split("\n"):
        if len(chunk) + len(line) + 1 > limit:
            ok = _send(phone, {"type": "text", "text": {"body": chunk, "preview_url": False}}) and ok
            chunk = ""
        chunk += ("\n" if chunk else "") + line
    if chunk:
        ok = _send(phone, {"type": "text", "text": {"body": chunk, "preview_url": False}}) and ok
    return ok


def send_image(phone, png, caption="", strict=False):
    if provider() == "twilio":
        if strict:
            return False
        return send_text(phone, caption + " (open the website to see the table)")
    h = {"Authorization": f"Bearer {os.environ.get('WA_TOKEN')}"}
    up = requests.post(f"{GRAPH}/{ver()}/{os.environ.get('WA_PHONE_ID')}/media", headers=h, timeout=30,
                       files={"file": ("table.png", png, "image/png")}, data={"messaging_product": "whatsapp", "type": "image/png"})
    if up.status_code >= 300 or not up.json().get("id"):
        if strict:
            return False
        return send_text(phone, "❌ Could not send the table picture. " + caption)
    return _send(phone, {"type": "image", "image": {"id": up.json()["id"], "caption": caption[:900]}})


def send_document(phone, filename, data, mime, caption="", strict=False):
    """Send a PDF / Excel file. Meta: upload to WhatsApp, then send it as a document."""
    if provider() == "twilio":
        if strict:
            return False
        return send_text(phone, f"📄 {filename} is ready on the website (Twilio needs a public link to send files).")
    h = {"Authorization": f"Bearer {os.environ.get('WA_TOKEN')}"}
    up = requests.post(f"{GRAPH}/{ver()}/{os.environ.get('WA_PHONE_ID')}/media", headers=h, timeout=30,
                       files={"file": (filename, data, mime)}, data={"messaging_product": "whatsapp", "type": mime})
    if up.status_code >= 300 or not up.json().get("id"):
        import logging
        logging.getLogger("sfm").warning("WhatsApp upload failed %s: %s", up.status_code, up.text[:300])
        if strict:
            return False
        return send_text(phone, f"❌ Could not attach {filename}. Download it from the website.")
    return _send(phone, {"type": "document", "document": {"id": up.json()["id"], "filename": filename, "caption": caption[:900]}})


def send_list(phone, body, button, sections, force=False):
    """WhatsApp tap-menu (Meta). Rows: id, title (≤24), description (≤72). Max 10 rows in total.
    The main menu uses it only with WA_LISTS=1; the Excel adjustment always (force) — with a numbered text fallback."""
    if provider() == "twilio" or (os.environ.get("WA_LISTS") != "1" and not force):
        return False
    return _send(phone, {"type": "interactive", "interactive": {
        "type": "list", "body": {"text": body[:1024]}, "action": {"button": button[:20], "sections": [
            {"title": sec[:24], "rows": [{"id": i, "title": t[:24], "description": d[:72]} for i, t, d in rows]}
            for sec, rows in sections]}}})


def typing(msg_id):
    """Blue ticks + "typing…" while the answer is prepared (Meta; best effort)."""
    if provider() == "twilio" or not msg_id:
        return
    try:
        requests.post(f"{GRAPH}/{ver()}/{os.environ.get('WA_PHONE_ID')}/messages", timeout=3,
                      headers={"Authorization": f"Bearer {os.environ.get('WA_TOKEN')}", "Content-Type": "application/json"},
                      json={"messaging_product": "whatsapp", "status": "read", "message_id": msg_id,
                            "typing_indicator": {"type": "text"}})
    except Exception:
        pass


MAIN_LIST = ("Check", [("tank", "⛽ Tank stock", "HSD / MS litres, % full, days left"),
                       ("report", "📊 Today’s report", "Sale, litres, credit, cash"),
                       ("pending", "🚚 Pending credit", "All transporters, oldest bills"),
                       ("alerts", "🔔 What to do now", "Alerts and reminders"),
                       ("closing", "📋 Closing status", "Last 7 days")])
ENTRY_LIST = ("Entry (emergency)", [("help:slip", "➕ Credit slip", "Vehicle, litres, cash taken"),
                                    ("help:paid", "💰 Payment received", "From a transporter"),
                                    ("help:expense", "🧾 Expense", "Amount and what for"),
                                    ("help:docs", "📄 Bill PDF / Excel", "One transporter, any date"),
                                    ("more", "➡️ More…", "Rates, lube, reopen, profit, bill photos")])
MORE_LIST = [("Owner", [("rates", "💲 Rates", "See or change HSD / MS / CNG"),
                        ("help:reopen", "🔓 Reopen dates", "For the manager, 24 hours"),
                        ("profit", "💰 Profit (month)", "Exact, with what is missing"),
                        ("variation", "🧪 Tank variation", "Loss / gain this month"),
                        ("score", "🏷️ Credit score", "Transporters, weakest first"),
                        ("compare", "📈 This vs last month", "Same days, fair")]),
             ("More", [("lube", "🛢️ Lube stock", "Stock, sold, arrived"),
                       ("help:lube", "🛢️ Lube sold / arrived", "Quick lube entry"),
                       ("bill", "🧾 Bill message (photos)", "Totals → message for transporter"),
                       ("help:all", "❓ All commands", "Everything you can type")])]

HELP = {
    "slip": "➕ *Credit slip* — send like:\n*slip svt OD02CL2129 110*\n*slip svt OD02CL2129 110 cash 1000*\n*slip svt OD02CL2129 110 yesterday*\nCash only: *cash svt OD02CL2129 2000*\n(rate is today’s HSD price; I ask YES before saving)",
    "paid": "💰 *Payment received* — send like:\n*paid svt 50000 cash*\n*paid svt 50000 upi*\n*paid svt 50000 bank UTR123456*",
    "expense": "🧾 *Expense* — send like:\n*expense 500 electricity*\n*expense 250 tea staff yesterday*",
    "docs": "📄 *Bill files* — send like:\n*svt pdf 26/10/2026* · *svt excel yesterday* · *svt bill today* · *svt pdf october*",
    "reopen": "🔓 *Reopen* — *reopen 20/10* · *reopen 18/10-20/10* · *reopen 20/10 for ramesh*",
    "lube": "🛢️ *Lube* — sold: *lube sold servo 4t 2*  ·  arrived: *lube add servo 4t 12 @ 280*",
}


def menu_reply(more=False):
    if more:
        return {"list": ("More options:", "Open", MORE_LIST), "fallback": menu_text()}
    return {"list": (f"👋 *{station()} assistant*\nTap *Open menu*, or just type what you need — e.g. *tank*, "
                     "*svt pdf yesterday*, *slip svt OD02CL2129 110*.", "Open menu", [MAIN_LIST, ENTRY_LIST]), "fallback": menu_text()}


def station():
    """This pump's own name (Settings → Station Info / the licence server)."""
    try:
        r = db.one("SELECT value FROM settings WHERE key='station_name'")
        return (r and r["value"]) or "Fuel Station"
    except Exception:
        return "Fuel Station"


def menu_text():
    return MENU.replace("Sai Fuel Mart", station())


def download_media(media_id):
    if provider() == "twilio":                 # Twilio gives a media URL instead of an id
        f = requests.get(media_id, auth=(os.environ.get("TWILIO_ACCOUNT_SID"), os.environ.get("TWILIO_AUTH_TOKEN")), timeout=30)
        if f.status_code >= 300:
            raise UserError("Could not download the photo from WhatsApp.")
        return f.content, f.headers.get("Content-Type", "image/jpeg").split(";")[0]
    h = {"Authorization": f"Bearer {os.environ.get('WA_TOKEN')}"}
    r = requests.get(f"{GRAPH}/{ver()}/{media_id}", headers=h, timeout=15)
    if r.status_code >= 300:
        raise UserError("Could not get the photo from WhatsApp.")
    meta = r.json()
    f = requests.get(meta["url"], headers=h, timeout=30)
    if f.status_code >= 300:
        raise UserError("Could not download the photo from WhatsApp.")
    return f.content, meta.get("mime_type", "image/jpeg")


# ------------------------------------------------------------------ 24-hour window, sessions, outbox
def session(cur, phone):
    cur.execute("SELECT * FROM wa_sessions WHERE phone=%s", (phone,))
    s = cur.fetchone()
    return s or {"phone": phone, "last_in": None, "state": {}}


def save_state(cur, phone, state, touch=False):
    cur.execute("""INSERT INTO wa_sessions (phone, last_in, state) VALUES (%s, CASE WHEN %s THEN NOW() END, %s)
                   ON CONFLICT (phone) DO UPDATE SET state=EXCLUDED.state,
                   last_in=CASE WHEN %s THEN NOW() ELSE wa_sessions.last_in END""",
                (phone, touch, json.dumps(state), touch))


def window_open(cur, phone):
    cur.execute("SELECT last_in FROM wa_sessions WHERE phone=%s", (phone,))
    r = cur.fetchone()
    return bool(r and r["last_in"] and datetime.now(r["last_in"].tzinfo) - r["last_in"] < timedelta(hours=23, minutes=30))


def notify(cur, phone, text):
    """Message the assistant starts by itself: sent now if the free 24-hour window is open, otherwise kept
    and delivered when the owner writes next (no paid template messages)."""
    if window_open(cur, phone) and send_text(phone, text):
        return "sent"
    cur.execute("INSERT INTO wa_outbox (phone, text) VALUES (%s,%s)", (phone, text))
    return "waiting"


def sandbox_note(cur, phone, first):
    """Twilio Sandbox ends 3 days after you join: remember when you (re)joined and warn after 60 hours."""
    if provider() != "twilio":
        return ""
    cur.execute("SELECT joined_at FROM wa_sessions WHERE phone=%s", (phone,))
    r = cur.fetchone() or {}
    j = r.get("joined_at")
    now = datetime.now(IST)
    if first or not j or now - j > timedelta(hours=72):
        cur.execute("UPDATE wa_sessions SET joined_at=NOW() WHERE phone=%s", (phone,))
        return ""
    left = timedelta(hours=72) - (now - j)
    if left < timedelta(hours=12):
        code = os.environ.get("TWILIO_SANDBOX_JOIN", "join <your code>")
        return f"\n\n⏳ _WhatsApp link ends in about {max(1, int(left.total_seconds() // 3600))} h — send *{code}* to keep it working._"
    return ""


def deliver_waiting(cur, phone):
    cur.execute("SELECT id, text, created_at FROM wa_outbox WHERE phone=%s AND sent_at IS NULL ORDER BY id", (phone,))
    rows = cur.fetchall()
    if not rows:
        return 0
    text = "📬 *While you were away*\n\n" + "\n\n— — —\n\n".join(
        f"_{r['created_at'].astimezone(IST):%d %b %I:%M %p}_\n{r['text']}" for r in rows)
    send_text(phone, text)
    cur.execute("UPDATE wa_outbox SET sent_at=NOW() WHERE id = ANY(%s)", ([r["id"] for r in rows],))
    return len(rows)


# ------------------------------------------------------------------ replies (same numbers as the website)
def inr(v):
    """Whole rupees in Indian format: -2732.73 → '-₹2,733'."""
    from .scan import indian
    v = Decimal(v or 0)
    return ("-" if v < 0 else "") + "₹" + indian(abs(v))


def cr(v):
    from .util import crore
    return crore(v)


MENU = """👋 *Sai Fuel Mart assistant*
Send a number or a word:

1️⃣ *Tank* — current HSD / MS stock
2️⃣ *Bill* — bill message from photos
3️⃣ *Pending* — transporter credit (or *pending SVT*)
4️⃣ *Closing* — daily closing status
5️⃣ *Reopen* — reopen dates for the manager
6️⃣ *Rates* — see / change HSD, MS, CNG
7️⃣ *Lube* — stock · *lube sold servo 4t 2* · *lube add servo 4t 12 @ 280*
8️⃣ *Report* — today’s / yesterday’s summary
9️⃣ *Alerts* — what needs attention now
🔟 *Profit* — this month (also *variation*, *score*, *compare*)
📄 *svt pdf 26/10* — bill PDF / Excel of one transporter · *bills october* — all transporters' month bills
   (also *svt excel yesterday*, *svt bill day before yesterday*, *svt pdf october*)

👥 *Staff*: *staff* · *add staff Ramesh role pump attendant shift morning salary 12000* · *present ramesh* · *absent suresh*
⏱ *attendance open 30m* · *attendance open till 1pm* · *attendance close* · *attendance normal* (today only)
⏱ *attendance hours 6am to 1pm* · *attendance evening 6:30pm to 8:30pm* · *attendance evening off* (every day)
🛢️ *dip hsd 15800* · 🚚 *add transporter Mahadev Roadlines limit 200000* · 📋 *submit 29/10* · *lock 29/10*
➕ *Entries* (ask YES first):
   *slip svt OD02CL2129 110 cash 1000* · *cash svt OD02CL2129 2000*
   *paid svt 50000 upi* · *expense 500 electricity*

Or just write normally — I understand plain sentences too.
Send *menu* any time."""


def tank_text(cur):
    from .services import avg_daily_sale, tank_series
    t = today()
    rows = tank_series(cur, t, t)
    if not rows:
        return "No tanks set up."
    lines = [f"⛽ *Tank stock* — {now_ist():%d %b %I:%M %p}"]
    for r in rows:
        tk = r["tank"]
        stock = r["actual"] if r["actual"] is not None else r["book"]
        src = ("ATG" if r["mode"] == "atg" else "dip") if r["actual"] is not None else "book"
        when = ""
        if r.get("dip") and r["dip"].get("updated_at"):
            when = f", {r['dip']['updated_at'].astimezone(IST):%I:%M %p}"
        cap = Decimal(tk["capacity_l"] or 0)
        pct = f" ({stock / cap * 100:.0f}%)" if (stock is not None and cap) else ""
        avg = avg_daily_sale(cur, tk["fuel_code"], t)
        days = f" · ~{(stock / avg):.1f} days left" if (stock is not None and avg) else ""
        lines.append(f"\n*{tk['name']}*: {stock:,.0f} L{pct}{days}\n  _{src}{when} · capacity {cap:,.0f} L_" if stock is not None
                     else f"\n*{tk['name']}*: no reading yet")
    return "\n".join(lines)


def pending_text(cur, name=None):
    from .insights import credit_scores
    rows = credit_scores(cur, today())
    if name:
        key = re.sub(r"[^a-z0-9]", "", name.lower())
        rows = [x for x in rows if key in re.sub(r"[^a-z0-9]", "", x["party"]["name"].lower())]
        if not rows:
            return f"No transporter matching “{name}”."
        out = []
        for x in rows:
            out.append(f"🚚 *{x['party']['name']}*\nPending: *{inr(x['balance'])}*\nOldest unpaid: {x['oldest_days']} days\n"
                       f"Avg days to pay: {x['avg_days'] if x['avg_days'] is not None else '—'}\nScore: {x['grade']} ({x['score']}/100)"
                       + (f"\nLimit used: {x['use_pct']}%" if x["use_pct"] is not None else ""))
        return "\n\n".join(out)
    rows = sorted([x for x in rows if x["balance"] > 0], key=lambda x: -x["balance"])
    if not rows:
        return "✅ No transporter has anything pending."
    total = sum((x["balance"] for x in rows), Decimal(0))
    lines = [f"🚚 *Pending credit* — total *{inr(total)}*"]
    for x in rows[:20]:
        lines.append(f"• {x['party']['name']}: {inr(x['balance'])} · oldest {x['oldest_days']} d · {x['grade']}")
    lines.append("\nSend *pending <name>* for one transporter.")
    return "\n".join(lines)


def closing_text(cur):
    t = today()
    cur.execute("""SELECT g::date AS d, x.status, x.is_legacy FROM generate_series(%s::date, %s::date, interval '1 day') g
                   LEFT JOIN days x ON x.business_date=g::date ORDER BY 1 DESC""", (t - timedelta(days=6), t))
    icon = {"locked": "🔒 locked", "submitted": "✅ submitted", "open": "⏳ open", None: "⏳ not started"}
    lines = ["📋 *Daily closing — last 7 days*"]
    for r in cur.fetchall():
        st = "📦 old app" if r["is_legacy"] else icon.get(r["status"], r["status"])
        lines.append(f"• {r['d']:%a %d %b}: {st}")
    from .services import compute_day
    try:
        c = compute_day(cur, t - timedelta(days=1))
        if c.get("recon") and not c.get("recon_ok", True):
            lines.append("\n⚠ Yesterday's transporter totals don't match the slips.")
    except Exception:
        pass
    return "\n".join(lines)


def rates_text(cur):
    from .services import rates_for
    r = rates_for(cur, today())
    return "💲 *Today’s rates*\n" + "\n".join(f"• {k}: ₹{v}" for k, v in sorted(r.items())) + \
           "\n\nTo change: *rate HSD 92.50 MS 101.20* (add *tomorrow* or a date like *28/10*)."


def lube_text(cur):
    from .services import lube_stock
    rows = lube_stock(cur)
    lines = ["🛢️ *Lube stock*"]
    for r in rows[:40]:
        low = " ⚠ low" if r.get("stock") is not None and r.get("reorder_level") is not None and r["stock"] <= r["reorder_level"] else ""
        lines.append(f"• {r['name']}: {r.get('stock', 0):g}{low}")
    lines.append("\nArrived: *lube add <name> <qty> @ <purchase rate>*  e.g. *lube add servo 4t 12 @ 280*")
    return "\n".join(lines)


def report_text(cur, d=None):
    """Owner's summary for one day (default: yesterday before 2 PM, else today so far)."""
    from .services import range_summary
    from .automation import compute
    n = now_ist()
    d = d or (n.date() - timedelta(days=1) if n.hour < 14 else n.date())
    day = range_summary(cur, d, d)
    r = day[0] if day else {}
    q = r.get("qty") or {}
    lines = [f"📊 *Report — {d:%a %d %b %Y}*",
             f"Sale: *{inr(r.get('gross_sale'))}* ({cr(r.get('gross_sale'))})",
             f"HSD {Decimal(q.get('HSD') or 0):,.0f} L · MS {Decimal(q.get('MS') or 0):,.0f} L" + (f" · CNG {Decimal(q.get('CNG') or 0):,.0f}" if q.get("CNG") else ""),
             f"Lube: {inr(r.get('lube_total'))}",
             f"Credit given: {inr(r.get('credit'))} · received: {inr(r.get('payments'))}",
             f"Expenses: {inr(r.get('expenses'))}",
             f"Closing: {r.get('status', '—')}"]
    if r.get("difference") is not None:
        diff = Decimal(r["difference"])
        lines.append(f"Cash: {'short' if diff < 0 else 'excess'} {inr(abs(diff))}" if diff else "Cash: ✅ matches")
    cur.execute("""SELECT s.name FROM staff s LEFT JOIN attendance a ON a.staff_id=s.id AND a.work_date=%s
                   WHERE s.active AND (a.status IS NULL OR a.status NOT IN ('P','H')) ORDER BY s.name""", (n.date(),))
    absent = [x["name"] for x in cur.fetchall()]
    if n.hour >= 12 and absent:
        lines.append(f"Absent today: {', '.join(absent[:10])}")
    alerts = [a for a in compute(cur, lambda p: True) if a["sev"] == "high"][:5]
    if alerts:
        lines.append("\n⚠ *Needs attention*\n" + "\n".join(f"• {a['title']}" for a in alerts))
    return "\n".join(lines)


def alerts_text(cur):
    from .automation import compute
    A = compute(cur, lambda p: True)
    if not A:
        return "✅ Nothing needs attention right now."
    mark = {"high": "🔴", "medium": "🟠", "low": "🔵"}
    return "🔔 *What to do now*\n" + "\n".join(f"{mark.get(a['sev'], '•')} {a['title']}\n   _{a['detail']}_" for a in A[:12])


def profit_text(cur):
    from .insights import profit
    t = today()
    p = profit(cur, t.replace(day=1), t)
    lines = [f"💰 *Profit {t:%B} (1–{t.day})*" + ("" if p["final"] else " — _not final_"),
             f"Net profit: *{inr(p['net'])}* ({cr(p['net'])})",
             f"Fuel margin: {inr(p['fuel']['margin'])} on {Decimal(p['fuel']['litres']):,.0f} L"]
    for f in p["fuels"]:
        lines.append(f"  • {f['code']}: {inr(f['margin'])} (₹{f['margin_per_l']}/L, cost ₹{f['cost_per_l']}/L)")
    lines += [f"Lube margin: {inr(p['lube']['margin'])}", f"Stock loss/gain: {inr(p['stock_diff'])}",
              f"Expenses + staff: {inr(p['expenses_total'] + p['staff_total'])}"]
    if p["issues"]:
        lines.append("\n⚠ *Missing before it is final:*\n" + "\n".join(f"• {i}" for i in p["issues"][:6]))
    return "\n".join(lines)


def variation_text(cur):
    from .insights import tank_variation
    t = today()
    lines = [f"🧪 *Tank variation {t:%B}*"]
    for v in tank_variation(cur, t.replace(day=1), t):
        lines.append(f"• {v['tank']['name']}: {v['variance']:,.0f} L ({v['pct'] if v['pct'] is not None else '—'}%) "
                     f"= {inr(v['value'])} · *{v['verdict']}*" + (f" · {v['trend']}" if v["trend"] else ""))
    return "\n".join(lines)


def score_text(cur):
    from .insights import credit_scores
    rows = credit_scores(cur, today())
    return "🏷️ *Transporter credit score* (weakest first)\n" + "\n".join(
        f"• {x['party']['name']}: *{x['grade']}* {x['score']}/100 · pending {inr(x['balance'])}" for x in rows[:15]) if rows else "No transporters yet."


def compare_text(cur):
    from .insights import month_compare
    m = month_compare(cur, today())
    lines = [f"📈 *This month vs same days last month* ({m['now']['days']} days)"]
    for r in m["rows"]:
        val = (lambda v: inr(v)) if r["money"] else (lambda v: f"{Decimal(v):,.0f} L")
        arrow = "" if r["pct"] is None else (f" ↑{r['pct']}%" if r["pct"] >= 0 else f" ↓{abs(r['pct'])}%")
        lines.append(f"• {r['label']}: {val(r['now'])} vs {val(r['same'])}{arrow}")
    return "\n".join(lines)


# ------------------------------------------------------------------ understanding the owner's message
def _date(s, default=None):
    from .scan import parse_date as pd
    s = s.strip().lower()
    if s in ("today", "aaj"):
        return today()
    if s in ("tomorrow", "kal"):
        return today() + timedelta(days=1)
    if s == "yesterday":
        return today() - timedelta(days=1)
    m = re.match(r"^(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?$", s)
    if m:
        y = m.group(3) or str(today().year)
        return pd(f"{m.group(1)}.{m.group(2)}.{y}", default)
    return default


MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _when(low):
    """→ ('day', date) | ('month', first_day) | None, from words like yesterday, 26/10, 26th october 2026, october."""
    from datetime import date as _d
    t = today()
    if re.search(r"\b(last|previous|pichla|pichhle)\s+month\b", low):
        p_ = t.replace(day=1) - timedelta(days=1)
        return ("month", p_.replace(day=1))
    if re.search(r"\b(this\s+month|month|monthly|mahina)\b", low):
        return ("month", t.replace(day=1))
    if re.search(r"day before yesterday|parso|parson", low):
        return ("day", t - timedelta(days=2))
    if re.search(r"\byesterday\b|\bkal\b", low):
        return ("day", t - timedelta(days=1))
    if re.search(r"\btoday\b|\baaj\b", low):
        return ("day", t)
    m = re.search(r"\b(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?\b", low)
    if m:
        y = int(m.group(3) or t.year); y = y + 2000 if y < 100 else y
        try:
            return ("day", _d(y, int(m.group(2)), int(m.group(1))))
        except ValueError:
            return None
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?(?:\s+(\d{4}))?", low)
    if m:
        try:
            return ("day", _d(int(m.group(3) or t.year), MONTHS[m.group(2)], int(m.group(1))))
        except ValueError:
            return None
    m = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b(?:\s+(\d{4}))?", low)
    if m:
        y = int(m.group(2) or t.year)
        if (y, MONTHS[m.group(1)]) > (t.year, t.month):
            y -= 1
        return ("month", _d(y, MONTHS[m.group(1)], 1))
    return None


def _which_party(cur, low):
    """Transporter named in the message: full name, first word, or initials (SVT for 'SVT Logistics')."""
    cur.execute("SELECT id, name FROM parties WHERE active ORDER BY name")
    parties = cur.fetchall()
    words = set(re.findall(r"[a-z0-9]+", low))
    hits = []
    for p in parties:
        nm = re.sub(r"[^a-z0-9 ]", " ", p["name"].lower()).split()
        initials = "".join(w[0] for w in nm)
        if " ".join(nm) in low or (nm and nm[0] in words and len(nm[0]) >= 3) or (len(initials) >= 2 and initials in words):
            hits.append(p)
    return hits, parties


def wants_documents(low):
    """PDF/Excel words, or the word "bill" together with a date ("svt bill yesterday"). Plain "bill" or
    "bill svt" starts the photo bill-message flow instead."""
    if re.match(r"^tally\s+(?:check|day\s*book|ledger|import|status)\b", low):
        return False  # remote Tally reports are not transporter bill exports
    if re.match(r"^(all |monthly )?bills\b", low):
        return False                       # "bills october" = every transporter's bill (owner command)
    if re.match(r"^(excel|tally excel|xml|daily check|check|cash)\b", low):
        return False                       # the Tally workbook commands ("svt excel yesterday" stays a bill file)
    if re.search(r"\b(pdf|excel|xls|xlsx|sheet)\b", low):
        return True
    return bool(re.search(r"\bbills?\b", low)) and _when(low) is not None


def documents_reply(cur, low):
    """Bill PDF / Excel of ONE transporter for ONE date (or one month) — the same files as the website."""
    from .exports import bill_filename, transport_bill_pdf, transport_bill_xlsx
    from .services import settings_map, transport_register
    when = _when(low)
    hits, parties = _which_party(cur, low)
    if len(hits) != 1:
        names = ", ".join(p["name"] for p in (hits or parties)[:12])
        return ("Which transporter? " if not hits else "More than one matches: ") + names + \
               "\nExample: *svt pdf 26/10/2026* · *svt excel yesterday* · *svt pdf october*"
    p = hits[0]
    if when is None:
        when = ("day", today())
    kind, d = when
    if kind == "day":
        start = end = d
        label = d.strftime("%d %b %Y")
    else:
        from .util import month_bounds
        start, end = month_bounds(d.strftime("%Y-%m"))
        end = min(end, today())
        label = d.strftime("%B %Y")
    want_pdf = bool(re.search(r"\bpdf\b", low))
    want_xls = bool(re.search(r"\b(excel|xls|xlsx|sheet)\b", low))
    if re.search(r"\bbill\b", low) or not (want_pdf or want_xls):
        want_pdf = want_xls = True
    cur.execute("SELECT * FROM parties WHERE id=%s", (p["id"],))
    party = cur.fetchone()
    rows = transport_register(cur, start, end, p["id"], include_voided=False)
    if not rows:
        return f"No credit transport entries for *{p['name']}* on {label}."
    st = settings_map(cur)
    total = sum((Decimal(r["debit"] or 0) for r in rows), Decimal(0))
    qty = sum((Decimal(r["qty"] or 0) for r in rows), Decimal(0))
    caption = f"{p['name']} · {label} · {len(rows)} entries · {qty:,.2f} L · {inr(total)}"
    docs = []
    if want_pdf:
        docs.append((bill_filename(p["name"], start, "pdf", end), transport_bill_pdf(party, rows, start, end, st).getvalue(), "application/pdf"))
    if want_xls:
        docs.append((bill_filename(p["name"], start, "xlsx", end), transport_bill_xlsx(party, rows, start, end, st).getvalue(),
                     "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))
    return {"docs": docs, "caption": caption, "reply": f"📄 {caption}"}


PLATE_RE = re.compile(r"\b([a-z]{2})\s?(\d{1,2})\s?([a-z]{0,3})\s?(\d{3,4})\b")


def _amounts(text):
    return [Decimal(x) for x in re.findall(r"(?<![\w/.-])(\d+(?:\.\d{1,2})?)(?![\w/.-])", text)]


def entry_reply(cur, phone, low, cmd, rest):
    """Emergency entries — always ask YES first."""
    from .scan import vehicle as clean_plate
    when = _when(low)
    d = when[1] if when and when[0] == "day" else today()
    noday = re.sub(r"day before yesterday|yesterday|today|\bkal\b|\baaj\b|\bparso\b|\b\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?\b", " ", rest)
    if cmd in ("slip", "entry", "cash"):
        hits, parties = _which_party(cur, rest)
        if len(hits) != 1:
            return "Which transporter? " + ", ".join(p["name"] for p in (hits or parties)[:12]) + "\n\n" + HELP["slip"]
        m = PLATE_RE.search(noday)
        if not m:
            return "Vehicle number not clear (e.g. OD02CL2129).\n\n" + HELP["slip"]
        veh = clean_plate("".join(m.groups()))
        tail = noday[:m.start()] + " " + noday[m.end():]
        cash = Decimal(0)
        cm = re.search(r"cash\s*(\d+(?:\.\d+)?)", tail) if cmd != "cash" else None
        if cm:
            cash = Decimal(cm.group(1)); tail = tail[:cm.start()] + tail[cm.end():]
        nums = _amounts(tail)
        if cmd == "cash":
            if not nums:
                return "How much cash? e.g. *cash svt OD02CL2129 2000*"
            cash, qty = nums[0], Decimal(0)
        else:
            if not nums:
                return "How many litres? e.g. *slip svt OD02CL2129 110*"
            qty = nums[0]
        from .services import rates_for
        rate = rates_for(cur, d).get("HSD")
        if qty and not rate:
            return f"No HSD price is set for {d:%d %b}. Set it first (*rates*)."
        fuel_amt = (qty * rate).quantize(Decimal("1")) if qty else Decimal(0)
        state = {"mode": "confirm", "action": "slip", "party_id": hits[0]["id"], "party": hits[0]["name"], "vehicle": veh,
                 "qty": str(qty), "cash": str(cash), "d": d.isoformat()}
        save_state(cur, phone, state, touch=True)
        return (f"➕ *Credit slip* — {hits[0]['name']}, {d:%d %b %Y}\nVehicle: *{veh}*\n"
                + (f"HSD: {qty} L × ₹{rate} = {inr(fuel_amt)}\n" if qty else "") + (f"Cash taken: {inr(cash)}\n" if cash else "")
                + f"Total: *{inr(fuel_amt + cash)}*\nReply *YES* to save.")
    if cmd in ("paid", "payment", "received", "receive"):
        hits, parties = _which_party(cur, rest)
        if len(hits) != 1:
            return "Which transporter? " + ", ".join(p["name"] for p in (hits or parties)[:12]) + "\n\n" + HELP["paid"]
        ref = ""
        rm = re.search(r"\b(?:utr|ref|chq|cheque no|no)\.?\s*([a-z0-9]{4,30})", noday)
        if rm:
            ref = rm.group(1).upper(); noday = noday.replace(rm.group(0), " ")
        nums = _amounts(noday)
        if not nums:
            return "How much? e.g. *paid svt 50000 upi*"
        from .services import PAY_MODES
        mode = "Cash"
        for word, key in (("upi", "upi"), ("bank", "bank"), ("neft", "bank"), ("rtgs", "bank"), ("imps", "bank"), ("cheque", "cheque"), ("chq", "cheque"), ("card", "card")):
            if re.search(rf"\b{word}\b", noday):
                mode = next((k for k in PAY_MODES if key in k.lower()), mode); break
        save_state(cur, phone, {"mode": "confirm", "action": "paid", "party_id": hits[0]["id"], "party": hits[0]["name"],
                                "amount": str(nums[0]), "pay_mode": mode, "ref": ref, "d": d.isoformat()}, touch=True)
        return (f"💰 *Payment received* — {hits[0]['name']}, {d:%d %b %Y}\nAmount: *{inr(nums[0])}* by {mode}"
                + (f" (ref {ref})" if ref else "") + "\nReply *YES* to save.")
    if cmd in ("expense", "exp", "kharcha"):
        nums = _amounts(noday)
        if not nums:
            return HELP["expense"]
        from .services import EXPENSE_CATEGORIES
        words = re.sub(r"\d+(?:\.\d+)?", " ", noday).strip()
        cat = next((c for c in EXPENSE_CATEGORIES if c.lower().split()[0] in words.lower()), "General")
        save_state(cur, phone, {"mode": "confirm", "action": "expense", "amount": str(nums[0]), "category": cat,
                                "desc": words[:120] or cat, "d": d.isoformat()}, touch=True)
        return f"🧾 *Expense* {d:%d %b %Y}: *{inr(nums[0])}* — {cat}" + (f" ({words})" if words else "") + "\nReply *YES* to save."
    return None


def lube_sold_reply(cur, phone, rest):
    m = re.match(r"^sold\s+(.+?)\s+(\d+(?:\.\d+)?)$", rest)
    if not m:
        return HELP["lube"]
    cur.execute("SELECT id, name, sale_rate FROM lube_products WHERE active AND LOWER(name) LIKE %s ORDER BY name", (f"%{m.group(1)}%",))
    found = cur.fetchall()
    if len(found) != 1:
        return (f"Which product? Found: {', '.join(p['name'] for p in found[:8])}" if found else f"No lube product matching “{m.group(1)}”.")
    p = found[0]
    save_state(cur, phone, {"mode": "confirm", "action": "lube_sale", "product_id": p["id"], "name": p["name"], "qty": m.group(2)}, touch=True)
    return f"🛢️ Lube sold: *{p['name']}* × {m.group(2)} @ ₹{p['sale_rate']} = {inr(Decimal(m.group(2)) * Decimal(p['sale_rate'] or 0))} (cash)\nReply *YES* to save."


AI_PROMPT = """You turn a fuel station owner's WhatsApp message (English / Hindi / Odia / Hinglish) into ONE command.
Commands: tank | report | report DD/MM | pending | pending <transporter> | closing | alerts | rates |
rate HSD <price> MS <price> [tomorrow] | profit | variation | score | compare | lube |
lube sold <product> <qty> | lube add <product> <qty> @ <rate> |
slip <transporter> <vehicle> <litres> [cash <amount>] [DD/MM] | cash <transporter> <vehicle> <amount> [DD/MM] |
paid <transporter> <amount> [cash|upi|bank] [UTR <no>] [DD/MM] | expense <amount> <what> [DD/MM] |
<transporter> pdf|excel|bill <DD/MM/YYYY|yesterday|today|this month|last month|october> | bills <month> |
attendance report | attendance yesterday | attendance DD/MM | attendance this month | attendance <month> |
attendance open 1h | attendance open till 1pm | attendance close | attendance normal |
excel DD/MM | excel add DD/MM | excel adjust DD/MM | cash DD/MM | daily check DD/MM | xml DD/MM to DD/MM | tally import DD/MM to DD/MM |
close DD/MM (= finish the day: Tally Excel, photo, then OK sends it to Tally) | ok |
change <hsd|ms|cng|lube|payment|receipt> sales from <ledger> to <ledger> (e.g. change hsd sales from dtplus to cash) |
upload to tally | tally ledger <party> <this month|last month|november|DD/MM to DD/MM> | tally check DD/MM | tally status | stop |
tally import DD/MM to DD/MM and ledger <party> <party> <november 2026> (everything in one Tally session, one PIN) |
tally ledger <party> <party> <november 2026> |
tally live (open Tally and drive it step by step: create ledger, go to, click, type, keys) |
reopen DD/MM[-DD/MM] [for <user>] | bill | menu
Transporters: {parties}. Today is {today}.
Return JSON {{"command": "..."}}; use "menu" if it is none of these. Never invent numbers that are not in the message.
Write the command exactly in the forms above (dates as DD/MM)."""


def ai_command(cur, text):
    """Free sentence → one command (Gemini, fast model, thinking off). None if not set up / not understood."""
    from . import scan
    if not (scan.gemini_ready("message")):
        return None
    cur.execute("SELECT name FROM parties WHERE active ORDER BY name")
    names = ", ".join(r["name"] for r in cur.fetchall())[:800]
    try:
        old = scan.MESSAGE_SCHEMA
        out = scan._call((scan._available("message") and next((m for m in scan._models("message") if m in scan._available("message")), None))
                         or scan._models("message")[0],
                         [{"text": AI_PROMPT.format(parties=names, today=today().strftime("%d/%m/%Y")) + "\n\nMessage: " + text[:500]}],
                         schema=False, job="message", timeout=8)
        cmd = (out or {}).get("command", "").strip()
        return cmd if cmd and cmd.lower() != "menu" else None
    except Exception:
        return None


VOICE_PROMPT = ("Transcribe this WhatsApp voice note from a fuel station owner (English, Hindi, Odia or a mix). "
                "Write it in English letters, numbers as digits. Return JSON {\"text\": \"...\"}.")


def transcribe(media_id):
    """Voice note → text with Gemini (the same key as the bill reader). None if it cannot be heard."""
    import base64
    from . import scan
    if not scan.gemini_ready("message"):
        return None
    data, mime = download_media(media_id)
    model = next((m for m in scan._models("message") if m in (scan._available("message") or [])), None) or scan._models("message")[0]
    out = scan._call(model, [{"inline_data": {"mime_type": (mime or "audio/ogg").split(";")[0], "data": base64.b64encode(data).decode()}},
                             {"text": VOICE_PROMPT}], schema=False, job="message", timeout=25)
    text = ((out or {}).get("text") or "").strip()
    return words_to_digits(text) or None


_ONES = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
                                     "fifteen sixteen seventeen eighteen nineteen".split())}
_ORD = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9,
        "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13, "fourteenth": 14, "fifteenth": 15, "sixteenth": 16,
        "seventeenth": 17, "eighteenth": 18, "nineteenth": 19, "twentieth": 20, "thirtieth": 30}
_TENS = {"twenty": 20, "thirty": 30}


_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def words_to_digits(text):
    """Voice notes: a DATE said in words becomes digits ("close two november" → "close 2 november",
    "twenty fifth october" → "25 october"). Only before a month name — amounts ("five hundred") are left alone."""
    toks, out, i = text.split(), [], 0
    def month(k):
        return k < len(toks) and toks[k].lower().strip(",.")[:3] in _MONTHS
    while i < len(toks):
        w = toks[i].lower().strip(",.")
        nxt = toks[i + 1].lower().strip(",.") if i + 1 < len(toks) else ""
        unit = _ONES.get(nxt) or _ORD.get(nxt) or 0
        if w in _TENS and 0 < unit < 10 and month(i + 2):
            out.append(str(_TENS[w] + unit)); i += 2; continue
        if (w in _TENS or w in _ORD or (w in _ONES and w != "zero")) and month(i + 1):
            out.append(str(_TENS.get(w) or _ORD.get(w) or _ONES[w])); i += 1; continue
        out.append(toks[i]); i += 1
    return " ".join(out)


def handle(cur, phone, user, msg):
    """One incoming WhatsApp message → reply text (or None when a background job will answer)."""
    s = session(cur, phone)
    state = s["state"] or {}
    mtype = msg.get("type")
    if mtype == "interactive":
        it = msg.get("interactive") or {}
        rid = (it.get("list_reply") or it.get("button_reply") or {}).get("id", "")
        if rid == "more":
            return menu_reply(more=True)
        if rid.startswith("help:"):
            key = rid[5:]
            return menu_text() if key == "all" else HELP.get(key, menu_text())
        msg = {"type": "text", "text": {"body": rid}}
        mtype = "text"
    if mtype in ("audio", "voice"):                     # voice note → text, then handled like a typed message
        media = msg.get("audio") or msg.get("voice") or {}
        try:
            heard = transcribe(media.get("id"))
        except Exception:
            heard = None
        if not heard:
            return "🎙 I could not hear that clearly — please type it, or send the voice note again."
        r = handle(cur, phone, user, {"type": "text", "text": {"body": heard}})
        note = f"🎙 I heard: “{heard[:200]}”"
        if isinstance(r, str):
            return note + "\n\n" + r
        if isinstance(r, dict) and "caption" in r:
            r["caption"] = note + " — " + r["caption"]
        return r
    text = (msg.get("text") or {}).get("body", "") if mtype == "text" else (msg.get("image", {}) or {}).get("caption", "")
    low = re.sub(r"\s+", " ", text.strip().lower())
    low = re.sub(r"[\s.!?,;:]+$", "", low)               # a keyboard's trailing "." must not break a command
    # "send tally live", "please open tally live", "start tally session" → "tally live"
    if re.search(r"\btally\b", low) and re.search(r"\b(live|session)\b", low) or re.fullmatch(r"(?:please\s+|send\s+)?(?:open|start)\s+tally", low):
        low = "tally live"
    if mtype == "text" and (user.get("role") or "") == "owner":
        cur.execute("""SELECT 1 FROM tally_jobs WHERE phone=%s AND kind='live' AND waiting='command'
                       AND state NOT IN ('done','failed','review_required') AND created_at > NOW() - interval '1 hour'""", (phone,))
        if cur.fetchone():                              # a live Tally session: every message is its next step
            from . import tally_jobs
            if state.get("mode"):
                save_state(cur, phone, {}, touch=True)
            return tally_jobs.handle(cur, phone, low, text)

    low = re.sub(r"^check\s+tally\b", "tally check", low)
    if mtype == "text" and user.get("role") == "owner":
        if low in ("stop", "stop tally", "tally stop"):
            from . import tally_jobs
            return tally_jobs.handle(cur, phone, "stop", text)
        if low in ("ledger", "ledger pdf", "tally ledger", "tally ledger pdf"):
            save_state(cur, phone, {"mode": "tally_ledger_party"}, touch=True)
            return "Which ledger party name? (e.g. OSL, SVT, R.K.)"
        if state.get("mode") == "tally_ledger_party" and not re.match(r"^(tally|check|menu|stop|cancel)\b", low):
            low = "tally ledger " + low + " this month pdf"
        alias = re.fullmatch(r"(.+?)\s+ledger(?:\s+((?:till|until)\s+.+?))?(?:\s+pdf)?", low)
        if alias and not low.startswith(("tally ", "excel ", "add ")):
            low = f"tally ledger {alias[1]} {alias[2] or 'this month'} pdf"
    # Explicit remote-Tally commands must precede workbook normalization,
    # transporter-document shortcuts, and stale local confirmation sessions.
    if mtype == "text" and (user.get("role") or "") == "owner" and re.match(
            r"^(?:tally\s+(?:check|day\s*book|ledger|import|status|live|open|start|session)\b|(?:open|start)\s+tally$)", low):
        from . import tally_jobs
        if state.get("mode"):
            save_state(cur, phone, {}, touch=True)
        reply = tally_jobs.handle(cur, phone, low, text)
        return reply if reply is not None else (
            "Use *tally check 2/11/2026*, *tally ledger svt nov 2026 pdf*, "
            "*tally import 2/11/2026*, or *tally status*.")

    # ---- photos for a bill message: saved at once (own transaction), read now if there is time, else at *done*
    if mtype in ("image", "document"):
        media = msg.get("image") or msg.get("document") or {}
        import time as _time
        pending_q = (state.get("mode") == "billq" and state.get("step") in ("serial", "dates", "start")
                     and _time.time() - float(state.get("at") or 0) < 15 * 60)   # only a question asked minutes ago
        if state.get("mode") != "bill" and not pending_q:
            state = {"mode": "bill", "party": None}
            save_state(cur, phone, state, touch=True)
        from . import db as _db
        with _db.tx() as c2:                       # committed right away: never lost if this request runs out of time
            c2.execute("""INSERT INTO wa_bill_photos (phone, media_id, msg_id) VALUES (%s,%s,%s)
                          ON CONFLICT (msg_id) WHERE msg_id IS NOT NULL DO NOTHING RETURNING id""",
                       (phone, media.get("id"), msg.get("id")))
            row = c2.fetchone()
            if not row:
                c2.execute("SELECT id FROM wa_bill_photos WHERE msg_id=%s", (msg.get("id"),))
                row = c2.fetchone()
        pid = row["id"]
        t0 = getattr(g, "wa_t0", None) if has_request_context() else None
        if t0 is None or _time.time() - t0 < 6:      # the first photo of this request: read it now
            read_bill_photo(cur, pid)
        if pending_q:                                # a photo that came late: it joins the bills being asked about
            from . import bill_flow
            return bill_flow.add_late(cur, phone, state, pid)
        cur.execute("SELECT COUNT(*) AS n FROM wa_bill_photos WHERE phone=%s AND NOT used", (phone,))
        n = cur.fetchone()["n"]
        return (f"📷 {n} bill photo{'s' if n > 1 else ''} received. Send more, or *done* when all are sent."
                if n == 1 or n % 3 == 0 else None)

    # ---- bill message questions (serial? dates?) and corrections after the message
    if mtype == "text" and state.get("mode") == "billq":
        import time as _time
        stale = _time.time() - float(state.get("at") or 0) > 2 * 3600
        command = re.match(r"^(bills?|bill message|menu|hi|hello|hey|help|cancel|stop|tally|excel|close|slip|cash|tank|report)\b", low)
        if not stale and not command:
            from . import bill_flow
            new_state, reply = bill_flow.answer(cur, phone, state, low, text)
            if reply is not None:
                if new_state.get("mode") == "billq":
                    new_state["at"] = _time.time()
                save_state(cur, phone, new_state, touch=True)
                return reply
        save_state(cur, phone, {}, touch=True)            # anything else: the questions are over, the command runs
        state = {}

    # ---- pasted day lines ("Bill 071226 = 1,79,588" …) → the full message with the transporter's name
    if mtype == "text":
        from . import bill_flow
        if bill_flow.looks_like_lines(text):
            import time as _time
            new_state, reply = bill_flow.from_text(cur, phone, text, (user.get("username") or "owner"))
            new_state["at"] = _time.time()
            save_state(cur, phone, new_state, touch=True)
            return reply

    if low in ("cancel", "stop", "no") and state.get("mode"):
        save_state(cur, phone, {}, touch=True)
        return "Cancelled. Send *menu* for options."

    # ---- confirmations
    if state.get("mode") == "confirm":
        if low in ("yes", "y", "ok", "haan", "ha", "confirm"):
            save_state(cur, phone, {}, touch=True)
            return run_confirmed(cur, state)
        save_state(cur, phone, {}, touch=True)
        return "Not done. Send *menu* for options."

    # ---- bill flow: totals are already read — the message comes back at once
    if state.get("mode") == "bill" and low in ("done", "ok", "make", "finish", "bas"):
        read_pending(cur, phone)                    # every photo not read yet is read now, all at the same time
        from . import bill_flow
        new_state, reply = bill_flow.start(cur, phone, state.get("party"), (user.get("username") or "owner"))
        if new_state:
            import time as _time
            new_state["at"] = _time.time()
        save_state(cur, phone, new_state or {}, touch=True)
        return reply

    if low.startswith("join "):                 # Twilio Sandbox join message
        save_state(cur, phone, {}, touch=True)
        cur.execute("UPDATE wa_sessions SET joined_at=NOW() WHERE phone=%s", (phone,))
        return f"✅ Connected to the {station()} assistant.\n\n" + menu_text()
    if (user.get("role") or "") == "owner" and state.get("mode") != "adj":
        from . import wa_tally
        nl = wa_tally.normalize(cur, low, phone)
        if nl and nl != low:
            low = text = nl                                   # understood as one workbook command
    if (user.get("role") or "") == "owner" and state.get("mode") == "autopilot" and low in (
            "ok", "okay", "yes", "y", "send", "import", "upload", "done", "haan", "ha", "confirm", "ok import", "go"):
        from . import wa_tally
        return wa_tally.autopilot_ok(cur, phone, state)   # autopilot: the checked day goes to Tally
    if low in ("yes", "y", "ok", "haan", "ha", "confirm") and state.get("mode") != "confirm":
        return "Nothing is waiting for YES right now. Send the command again (e.g. *excel add 2/11*)."
    words = low.split(" ")
    cmd, rest = (words[0], " ".join(words[1:])) if words else ("", "")
    if wants_documents(low) and cmd not in ("slip", "entry", "cash", "paid", "payment", "received", "receive", "expense", "exp", "kharcha", "lube"):
        return documents_reply(cur, low)
    if low in ("hi", "hello", "hey", "menu", "help", "0", "start", "hii", "hlo", "namaste") or not low:
        save_state(cur, phone, {}, touch=True)
        return menu_reply()
    if cmd in ("more",):
        return menu_reply(more=True)
    if state.get("mode") == "adj" and re.match(r"^(xml|excel|cash|daily|check|tally|upload|change|report|tank|stock|pending|staff|attendance|bills?|menu|hi|hello|cancel|stop|profit|alerts?|rates?|closing)\b", low):
        save_state(cur, phone, {}, touch=True)              # a new command ends an unfinished adjustment
        state = {}
    if (user.get("role") or "") == "owner" and state.get("mode") == "adj":
        from . import wa_tally
        try:
            return wa_tally.adjust(cur, phone, state, low, text)
        except UserError as e:
            return f"❌ {e}"
    if (user.get("role") or "") == "owner":
        from . import wa_pro
        if low in ("staff", "employees"):
            return wa_pro.staff_text(cur)
        from . import tally_jobs
        r_ = tally_jobs.handle(cur, phone, low, text)
        if r_ is not None:
            return r_
        if re.match(r"^(excel|tally excel|xml|daily check|check|cash)\b", low):
            from . import wa_tally
            try:
                r_ = wa_tally.handle(cur, phone, low, text)
            except UserError as e:
                return f"❌ {e}"
            if r_ is not None:
                return r_
        ma = re.match(r"^(attendance|hajiri|haziri)(\s+report)?(\s+(.+))?$", low)
        if ma and not re.search(r"\b(open|extend|till|until|close|normal|reset|hours|morning|evening)\b", low):
            w = _when(ma.group(4) or "") if ma.group(4) else None
            if w and w[0] == "month":
                return wa_pro.attendance_month_text(cur, w[1])
            return wa_pro.attendance_day_text(cur, w[1] if w else today())
        if re.match(r"^(all |monthly )?bills\b", low):
            return wa_pro.monthly_bills(cur, low)
        r_ = wa_pro.ask(cur, phone, low, text)
        if r_ is not None:
            return r_
    if cmd in ("slip", "entry", "cash", "paid", "payment", "received", "receive", "expense", "exp", "kharcha"):
        return entry_reply(cur, phone, low, cmd, rest) if rest else HELP["paid" if cmd in ("paid", "payment", "received", "receive") else "expense" if cmd in ("expense", "exp", "kharcha") else "slip"]
    if cmd in ("7", "lube", "lubes") and rest.startswith("sold"):
        return lube_sold_reply(cur, phone, rest)
    if cmd in ("1", "tank", "tanks", "stock"):
        return tank_text(cur)
    if cmd in ("2", "bill", "bills"):
        rest = re.sub(r"^(message|messages|msg|photo|photos|pics?)\b\s*", "", rest or "").strip()
        save_state(cur, phone, {"mode": "bill", "photos": [], "party": rest or None}, touch=True)
        return ("🧾 *Bill message*" + (f" for *{rest}*" if rest else "") +
                "\nSend the bill photos now (one photo per bill, any number). Then send *done*.")
    if cmd in ("3", "pending", "credit", "due"):
        return pending_text(cur, rest or None)
    if cmd in ("4", "closing", "close"):
        return closing_text(cur)
    if cmd in ("5", "reopen", "open"):
        return ask_reopen(cur, phone, rest)
    if cmd in ("6", "rate", "rates", "price", "prices"):
        return ask_rates(cur, phone, rest) if rest else rates_text(cur)
    if cmd in ("7", "lube", "lubes"):
        return ask_lube(cur, phone, rest) if rest.startswith("add ") else lube_text(cur)
    if cmd in ("8", "report", "today", "summary"):
        d = _date(rest) if rest else None
        return report_text(cur, d)
    if cmd in ("9", "alerts", "alert", "todo"):
        return alerts_text(cur)
    if cmd in ("10", "profit"):
        return profit_text(cur)
    if cmd in ("variation", "loss"):
        return variation_text(cur)
    if cmd in ("score", "scores"):
        return score_text(cur)
    if cmd in ("compare", "comparison"):
        return compare_text(cur)
    if not msg.get("_ai"):
        guess = ai_command(cur, text)
        if guess:
            r = handle(cur, phone, user, {"type": "text", "text": {"body": guess}, "_ai": True})
            if isinstance(r, str) and not r.startswith("🤔"):
                return f"_(understood as: {guess})_\n\n" + r
            if isinstance(r, dict):
                return r
    return "🤔 I didn't understand that. Tap *Open menu* or type *menu*.\n\n" + HELP["slip"].split("\n")[0]


def ask_reopen(cur, phone, rest):
    if not rest:
        return ("🔓 *Reopen dates for the manager*\nSend for example:\n• *reopen 20/10*\n• *reopen 18/10-20/10*\n"
                "• *reopen 20/10 for ramesh* (choose the login)\nIt stays open 24 hours, then locks again by itself.")
    m = re.match(r"^(\S+?)(?:\s*(?:-|to)\s*(\S+))?(?:\s+for\s+(.+))?$", rest)
    d1 = _date(m.group(1)) if m else None
    d2 = _date(m.group(2)) if m and m.group(2) else d1
    if not d1 or not d2:
        return "Date not clear. Example: *reopen 20/10* or *reopen 18/10-20/10*."
    who = (m.group(3) or "").strip() if m else ""
    if who:
        cur.execute("SELECT id, username, full_name FROM users WHERE active AND role<>'owner' AND (LOWER(username)=%s OR LOWER(full_name) LIKE %s)",
                    (who.lower(), f"%{who.lower()}%"))
    else:
        cur.execute("SELECT id, username, full_name FROM users WHERE active AND role='manager' ORDER BY id")
    users = cur.fetchall()
    if len(users) != 1:
        names = ", ".join(u["username"] for u in users) or "none"
        return f"Which login? Add *for <username>* — managers/logins found: {names}."
    u = users[0]
    save_state(cur, phone, {"mode": "confirm", "action": "reopen", "user_id": u["id"], "user": u["username"],
                            "d1": d1.isoformat(), "d2": d2.isoformat()}, touch=True)
    return (f"🔓 Reopen *{d1:%d %b}*" + (f" – *{d2:%d %b}*" if d2 != d1 else "") +
            f" for *{u['full_name'] or u['username']}* for 24 hours?\nReply *YES* to confirm.")


def ask_rates(cur, phone, rest):
    pairs = re.findall(r"\b(hsd|ms|cng|diesel|petrol)\s*[:=]?\s*(\d{1,4}(?:\.\d{1,2})?)", rest)
    alias = {"diesel": "HSD", "petrol": "MS"}
    rates = {alias.get(k, k.upper()): v for k, v in pairs}
    if not rates:
        return "Example: *rate HSD 92.50 MS 101.20* (add *tomorrow* or a date)."
    tail = re.sub(r"\b(hsd|ms|cng|diesel|petrol)\s*[:=]?\s*\d{1,4}(?:\.\d{1,2})?", "", rest).strip()
    d = _date(tail.replace("from", "").strip()) if tail else today()
    if not d:
        return "Date not clear. Use *tomorrow* or a date like *28/10*."
    save_state(cur, phone, {"mode": "confirm", "action": "rates", "rates": rates, "d": d.isoformat()}, touch=True)
    from .services import rates_for
    now_r = rates_for(cur, d)
    lines = [f"💲 Change rates from *{d:%d %b %Y}*" + (" (6 AM price)" if d > today() else "") + ":"]
    for k, v in rates.items():
        lines.append(f"• {k}: ₹{now_r.get(k, '—')} → *₹{v}*")
    return "\n".join(lines) + "\nReply *YES* to confirm."


def ask_lube(cur, phone, rest):
    m = re.match(r"^add\s+(.+?)\s+(\d+(?:\.\d+)?)\s*(?:@|at|rate)\s*(\d+(?:\.\d+)?)$", rest)
    if not m:
        return "Example: *lube add servo 4t 12 @ 280* (name, quantity, purchase rate)."
    name, qty, rate = m.group(1), m.group(2), m.group(3)
    cur.execute("SELECT id, name FROM lube_products WHERE active AND LOWER(name) LIKE %s ORDER BY name", (f"%{name.lower()}%",))
    found = cur.fetchall()
    if len(found) != 1:
        return (f"Which product? Found: {', '.join(p['name'] for p in found[:8])}" if found else f"No lube product matching “{name}”.")
    p = found[0]
    save_state(cur, phone, {"mode": "confirm", "action": "lube", "product_id": p["id"], "name": p["name"], "qty": qty, "rate": rate}, touch=True)
    return f"🛢️ Lube arrived: *{p['name']}* +{qty} @ ₹{rate} (₹{Decimal(qty) * Decimal(rate):,.2f})?\nReply *YES* to confirm."


def run_confirmed(cur, st):
    from . import wa_pro, wa_tally
    r_ = wa_tally.run(cur, st)
    if r_ is not None:
        return r_
    r_ = wa_pro.run(cur, st)
    if r_ is not None:
        return r_
    return _run_confirmed(cur, st)


def _run_confirmed(cur, st):
    from .actions import lube_purchase, reopen_for, set_rates
    from datetime import date
    try:
        if st["action"] == "reopen":
            g_ = reopen_for(cur, st["user_id"], date.fromisoformat(st["d1"]), date.fromisoformat(st["d2"]), 24,
                            "Reopened from WhatsApp by the owner")
            return (f"✅ Opened for *{st['user']}* until {g_['until']:%d %b %I:%M %p}. "
                    f"{len(g_['reopened'])} locked day(s) opened; they lock again automatically.")
        if st["action"] == "rates":
            ch = set_rates(cur, date.fromisoformat(st["d"]), {k: Decimal(v) for k, v in st["rates"].items()})
            return ("✅ Rates saved from " + date.fromisoformat(st["d"]).strftime("%d %b") + ":\n" +
                    "\n".join(f"• {c}: ₹{a or '—'} → ₹{b}" for c, a, b in ch)) if ch else "No rate changed (same as now)."
        if st["action"] == "lube":
            lube_purchase(cur, st["product_id"], st["qty"], st["rate"])
            return f"✅ {st['name']}: +{st['qty']} @ ₹{st['rate']} saved."
        if st["action"] == "slip":
            from .views.transport import create_entry
            form = {"party": str(st["party_id"]), "fuel_code": "HSD", "vehicle_no": st["vehicle"], "cash_taken": st["cash"],
                    "remarks": "via WhatsApp"}
            if Decimal(st["qty"]) > 0:
                form["qty"] = st["qty"]
            else:
                form.update(kind="cash_advance", amount=st["cash"])
            d = date.fromisoformat(st["d"])
            cur.execute("INSERT INTO days (business_date) VALUES (%s) ON CONFLICT DO NOTHING", (d,))
            r, p_ = create_entry(cur, form, d)
            from .security import audit
            audit(cur, "create", "transport_entry", r["id"],
                  f"SL {r['sl_no']} {st['party']}: {r['qty']} {r['fuel_code'] or ''} @ ₹{r['rate']} "
                  f"+ cash ₹{r['cash_taken'] if r['kind'] == 'fuel' else r['debit']} = ₹{r['debit']} (WhatsApp)",
                  after=r, business_date=d)
            return f"✅ Slip saved — SL {r.get('sl_no') or '–'}, {st['party']}, {st['vehicle']}: {inr(r['debit'])}"
        if st["action"] == "paid":
            from .actions import add_payment
            rec = add_payment(cur, st["party_id"], date.fromisoformat(st["d"]), st["amount"], st["pay_mode"], st.get("ref", ""))
            return f"✅ Payment saved — receipt {rec}: {inr(st['amount'])} from {st['party']} ({st['pay_mode']})."
        if st["action"] == "expense":
            from .actions import add_expense
            add_expense(cur, date.fromisoformat(st["d"]), st["amount"], st["category"], st["desc"])
            return f"✅ Expense saved: {inr(st['amount'])} — {st['category']}."
        if st["action"] == "lube_sale":
            from .actions import lube_sale
            name, amt = lube_sale(cur, st["product_id"], st["qty"])
            return f"✅ Lube sale saved: {name} × {st['qty']} = {inr(amt)}."
    except UserError as e:
        return f"❌ Not done: {e}"
    return "Nothing to confirm."


# ------------------------------------------------------------------ bill message from photos (read on arrival)
def read_bill_photo(cur, pid):
    cur.execute("SELECT media_id FROM wa_bill_photos WHERE id=%s", (pid,))
    r = cur.fetchone()
    try:
        raw, path = _read_media(r["media_id"])
        cur.execute("UPDATE wa_bill_photos SET raw=%s, error=NULL, photo_path=%s WHERE id=%s", (json.dumps(raw), path, pid))
    except Exception as e:
        cur.execute("UPDATE wa_bill_photos SET error=%s WHERE id=%s", (str(e)[:200], pid))


def _read_media(media_id):
    """Download one WhatsApp photo, keep a copy for the history, read its TOTAL → (raw, photo_path)."""
    from .scan import read_bill_total
    data, mime = download_media(media_id)
    path = ""
    try:
        from . import storage
        if storage.ready():
            import uuid as _u
            path = f"bill-messages/{today():%Y-%m}/wa-{_u.uuid4().hex}.{'png' if mime == 'image/png' else 'jpg'}"
            storage.put(path, data, mime)
    except Exception:
        path = ""
    return read_bill_total(data, mime), path


def read_pending(cur, phone):
    """All of this phone's unread bill photos, read in parallel (each reader works on its own photo)."""
    import concurrent.futures as cf
    cur.execute("SELECT id, media_id FROM wa_bill_photos WHERE phone=%s AND NOT used AND raw IS NULL ORDER BY id", (phone,))
    rows = cur.fetchall()
    if not rows:
        return
    import time as _time
    started = _time.time()
    failed = []
    with cf.ThreadPoolExecutor(max_workers=min(4, len(rows))) as pool:   # 4 at a time: the readers' rate limits
        futs = {pool.submit(_read_media, r["media_id"]): r for r in rows}
        for f in cf.as_completed(futs):
            try:
                raw, path = f.result()
                cur.execute("UPDATE wa_bill_photos SET raw=%s, error=NULL, photo_path=%s WHERE id=%s",
                            (json.dumps(raw), path, futs[f]["id"]))
            except Exception as e:
                failed.append(futs[f])
                cur.execute("UPDATE wa_bill_photos SET error=%s WHERE id=%s", (str(e)[:200], futs[f]["id"]))
    for r in failed:                                     # a reader was busy: one more calm try each, while time allows
        if _time.time() - started > 30:
            break
        try:
            raw, path = _read_media(r["media_id"])
            cur.execute("UPDATE wa_bill_photos SET raw=%s, error=NULL, photo_path=%s WHERE id=%s", (json.dumps(raw), path, r["id"]))
        except Exception as e:
            cur.execute("UPDATE wa_bill_photos SET error=%s WHERE id=%s", (str(e)[:200], r["id"]))


def bill_message_from_photos(cur, phone, want=None):
    """The photos sent since "bill" → the message (also saved in the website's Bill Message history)."""
    from .scan import bill_message, bill_summary, match_party
    cur.execute("SELECT id, raw, error FROM wa_bill_photos WHERE phone=%s AND NOT used ORDER BY id", (phone,))
    rows = cur.fetchall()
    if not rows:
        return "No photos yet. Send *bill*, then the bill photos, then *done*."
    bills, failed = [], []
    for n, r in enumerate(rows, 1):
        if r["raw"]:
            bills.append(dict(bill_summary(r["raw"]), n=n, raw=r["raw"]))
        else:
            failed.append(n)
    bills.sort(key=lambda b: (b["date"] is None, b["date"] or today()))
    p = None
    if want or bills:
        p, _ = match_party(cur, want or next((b["party"] for b in bills if b["party"]), ""))
    name = p["name"] if p else (want or "Transporter")
    msg = bill_message(name, bills) if bills else ""
    cur.execute("INSERT INTO msg_batches (created_by, party_id, sent_text) VALUES (%s,%s,%s) RETURNING id",
                ("owner (WhatsApp)", p["id"] if p else None, msg))
    bid = cur.fetchone()["id"]
    for b in bills:
        cur.execute("INSERT INTO msg_bills (batch_id, raw) VALUES (%s,%s)", (bid, json.dumps(b["raw"])))
    cur.execute("UPDATE wa_bill_photos SET used=TRUE WHERE phone=%s AND NOT used", (phone,))
    notes = [f"⚠ Bill {b['label']}: TOTAL doesn't match its rows — check it" for b in bills if not b["ok"]]
    notes += [f"⚠ Photo {n} could not be read — send it again" for n in failed]
    if not msg:
        return "❌ None of the photos could be read. Retake them flat and sharp, then send *bill* again."
    return {"texts": [msg, ("\n".join(notes) + "\n\n" if notes else "✅ All totals checked.\n\n") +
                      "Forward the message above to the transporter."]}


# ------------------------------------------------------------------ (old background job — kept for messages already queued)
def bill_job_step(cur, jid, idx):
    """Read photo number idx of a bill job; when all are read, build and send the message (once)."""
    from .scan import bill_summary, read_bill_total
    cur.execute("SELECT * FROM wa_jobs WHERE id=%s", (jid,))
    j = cur.fetchone()
    if not j or j["finished"]:
        return
    photos = j["data"]["photos"]
    if str(idx) not in (j["results"] or {}):
        try:
            data, mime = download_media(photos[idx])
            raw = read_bill_total(data, mime)
            res = {"ok": True, "raw": raw}
        except UserError as e:
            res = {"ok": False, "error": str(e)}
        except Exception:
            res = {"ok": False, "error": "could not read"}
        cur.execute("UPDATE wa_jobs SET results = results || %s::jsonb WHERE id=%s", (json.dumps({str(idx): res}), jid))
    cur.execute("UPDATE wa_jobs SET finished=TRUE WHERE id=%s AND NOT finished AND (SELECT COUNT(*) FROM jsonb_object_keys(results)) >= %s RETURNING *",
                (jid, len(photos)))
    done = cur.fetchone()
    if done:
        finish_bill_job(cur, done)


def finish_bill_job(cur, j):
    from .scan import bill_message, bill_summary, match_party
    results = j["results"]
    bills, failed = [], []
    for i in range(len(j["data"]["photos"])):
        r = results.get(str(i), {})
        if r.get("ok"):
            bills.append(dict(bill_summary(r["raw"]), n=i + 1, raw=r["raw"]))
        else:
            failed.append(i + 1)
    bills.sort(key=lambda b: (b["date"] is None, b["date"] or today()))
    name = None
    want = j["data"].get("party")
    if want or bills:
        p, _ = match_party(cur, want or next((b["party"] for b in bills if b["party"]), ""))
        name = p["name"] if p else (want or "")
        pid = p["id"] if p else None
    else:
        pid = None
    msg = bill_message(name or "Transporter", bills) if bills else ""
    # keep it in the website's Bill Message history too
    cur.execute("INSERT INTO msg_batches (created_by, party_id, sent_text) VALUES (%s,%s,%s) RETURNING id",
                (j["data"].get("user", "whatsapp") + " (WhatsApp)", pid, msg))
    bid = cur.fetchone()["id"]
    for b in bills:
        cur.execute("INSERT INTO msg_bills (batch_id, raw) VALUES (%s,%s)", (bid, json.dumps(b["raw"])))
    notes = [f"⚠ Bill {b['label']}: TOTAL doesn't match its rows — check it" for b in bills if not b["ok"]]
    notes += [f"⚠ Photo {n} could not be read — send it again" for n in failed]
    phone = j["phone"]
    if msg:
        send_text(phone, msg)          # the message alone, ready to forward
    send_text(phone, ("\n".join(notes) + "\n\n" if notes else "✅ All totals checked.\n\n") +
              "Forward the message above to the transporter. Send *bill* for another one, or *menu*.")
    cur.execute("UPDATE wa_sessions SET state='{}'::jsonb WHERE phone=%s", (phone,))


# ------------------------------------------------------------------ app ↔ WhatsApp account subscription (Meta)
def waba_ids():
    """The WhatsApp Business Account id(s) this token can manage: WA_WABA_ID, or read from the token itself."""
    own = [x.strip() for x in os.environ.get("WA_WABA_ID", "").split(",") if x.strip()]
    if own:
        return own, None
    tok = os.environ.get("WA_TOKEN", "")
    try:
        r = requests.get(f"{GRAPH}/{ver()}/debug_token", params={"input_token": tok, "access_token": tok}, timeout=15)
        data = r.json().get("data", {})
        if r.status_code >= 300 or not data.get("is_valid", True):
            return [], (r.json().get("error", {}) or data.get("error", {})).get("message", "token not valid")
        ids = []
        for s in data.get("granular_scopes", []):
            if s.get("scope") in ("whatsapp_business_management", "whatsapp_business_messaging"):
                ids += [i for i in s.get("target_ids", []) if i not in ids]
        return ids, (None if ids else "the token has no WhatsApp account — add WA_WABA_ID in Vercel")
    except Exception as e:
        return [], f"could not ask Meta ({type(e).__name__})"


def subscription_status():
    """[(waba_id, subscribed?, detail)]"""
    ids, err = waba_ids()
    if err and not ids:
        return [], err
    h = {"Authorization": f"Bearer {os.environ.get('WA_TOKEN')}"}
    out = []
    for w in ids:
        try:
            r = requests.get(f"{GRAPH}/{ver()}/{w}/subscribed_apps", headers=h, timeout=15)
            if r.status_code >= 300:
                out.append((w, False, r.json().get("error", {}).get("message", r.text[:120])))
                continue
            apps = [a.get("whatsapp_business_api_data", a).get("name", "?") for a in r.json().get("data", [])]
            out.append((w, bool(apps), ", ".join(apps) if apps else "no app subscribed"))
        except Exception as e:
            out.append((w, False, type(e).__name__))
    return out, None


def subscribe_all():
    ids, err = waba_ids()
    if err and not ids:
        return [], err
    h = {"Authorization": f"Bearer {os.environ.get('WA_TOKEN')}"}
    res = []
    for w in ids:
        r = requests.post(f"{GRAPH}/{ver()}/{w}/subscribed_apps", headers=h, timeout=15)
        ok = r.status_code < 300 and r.json().get("success", False)
        res.append((w, ok, "" if ok else r.json().get("error", {}).get("message", r.text[:160])))
        log("subscribe", f"WhatsApp account {w}: " + ("app subscribed ✓" if ok else res[-1][2]))
    return res, None


def token_info():
    """(text, ok) about WA_TOKEN: never expires / expires in N hours / not valid."""
    tok = os.environ.get("WA_TOKEN", "")
    if not tok or provider() == "twilio":
        return ("", True)
    try:
        r = requests.get(f"{GRAPH}/{ver()}/debug_token", params={"input_token": tok, "access_token": tok}, timeout=8)
        d = r.json().get("data", {})
        if r.status_code >= 300 or not d.get("is_valid"):
            msg = (r.json().get("error") or d.get("error") or {}).get("message", "not valid")
            return (f"❌ NOT VALID — {msg}. Make the permanent token (System user, expiry Never) and Redeploy.", False)
        exp = d.get("expires_at", 0)
        if not exp:
            return ("✅ never expires (permanent token)", True)
        import time
        hours = max(0, int((exp - time.time()) // 3600))
        return (f"⚠️ expires in about {hours} hour(s) — this is a temporary token; the assistant will stop then. "
                "Make the permanent one (System user, expiry Never).", False)
    except Exception:
        return ("(could not check with Meta right now)", True)
