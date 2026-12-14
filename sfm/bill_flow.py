"""WhatsApp Bill Message, step by step.

photos → *done* → (1) "in serial, one day each?" → (2) "start 07/12 → end 13/12?" → the message.
After the message: *correct 12/12* reads that day's bill again; *12/12 = 60678* sets it by hand; *ok* ends.

Dates come ONLY from the Date column of the rows (the lower date) — never from the date at the top of the bill.
Everything is kept in msg_batches / msg_bills, shown in Settings → Bill Messages.
"""
import json
import re
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal

from .util import today

YES = {"yes", "y", "ok", "okay", "haan", "ha", "han", "hn", "ji", "correct", "right", "sahi", "yes it is", "yup", "yeah"}
NO = {"no", "n", "nahi", "nhi", "na", "nope", "wrong", "galat"}
END = {"ok", "okay", "done", "thanks", "thank you", "fine", "good", "theek", "thik", "perfect", "send", "bas", "👍"}
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def user_date(s):
    """'7/12', '7-12-26', '07/12/2026', '7 dec', '7 december 2026' → date (the year is guessed: never in the future)."""
    from .scan import parse_date
    s = (s or "").strip().lower().rstrip(".?!")
    m = re.fullmatch(r"(\d{1,2})\s*[./\-: ]\s*(\d{1,2})(?:\s*[./\-: ]\s*(\d{2,4}))?", s)
    if m:
        dd, mm, yy = m.group(1), m.group(2), m.group(3)
    else:
        m = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?\s*([a-z]{3})[a-z]*\.?(?:\s*,?\s*(\d{2,4}))?", s)
        if not m or m.group(2) not in MONTHS:
            return None
        dd, mm, yy = m.group(1), str(MONTHS[m.group(2)]), m.group(3)
    if yy:
        return parse_date(f"{dd}.{mm}.{yy}")
    d = parse_date(f"{dd}.{mm}.{today().year}")
    if d and d > today() + timedelta(days=3):
        d = parse_date(f"{dd}.{mm}.{today().year - 1}")
    return d


def _n(v):
    try:
        return int(re.sub(r"\D", "", str(v or "")) or 0) or None
    except ValueError:
        return None


def _pages(cur, bid):
    cur.execute("SELECT * FROM msg_bills WHERE batch_id=%s ORDER BY page_no NULLS LAST, id", (bid,))
    return cur.fetchall()


def _log(cur, bid, text):
    cur.execute("UPDATE msg_batches SET log = log || %s::jsonb, updated_at=NOW() WHERE id=%s",
                (json.dumps([{"at": today().isoformat(), "text": text}]), bid))


def last_end(cur, party_id, not_bid=None):
    """The last day already billed for this party (from Bill Message history)."""
    if not party_id:
        return None
    cur.execute("""SELECT end_date, sent_text FROM msg_batches WHERE party_id=%s AND id <> %s
                   AND (end_date IS NOT NULL OR sent_text LIKE '%%Bill upto%%') ORDER BY id DESC LIMIT 5""",
                (party_id, not_bid or 0))
    for r in cur.fetchall():
        if r["end_date"]:
            return r["end_date"]
        m = re.search(r"Bill upto (\d{1,2})/(\d{1,2})/(\d{4})", r["sent_text"] or "")
        if m:
            try:
                return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            except ValueError:
                pass
    return None


def best_order(dates, nums):
    """Order of the bill pages, from three signals that each can be wrong once in a while:
    the Date-column date (strongest), the bill number, and the order the photos were sent (weakest).
    The order that agrees with the most pairs wins — one misread date or bill number cannot move a page."""
    import itertools
    n = len(dates)
    if n <= 1:
        return list(range(n))
    known = sorted(x for x in nums if x)
    med = known[len(known) // 2] if known else None
    nums = [x if x and med and abs(x - med) <= 15 * n else None for x in nums]       # 1768 among 1246…1288 → ignored
    dup = Counter(d for d in dates if d)
    W = {}
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            w = 0.0
            if dates[i] and dates[j] and dates[i] != dates[j]:
                dw = 0.75 if dup[dates[i]] > 1 or dup[dates[j]] > 1 else 2.0   # a date seen twice: one of them is misread
                w += dw if dates[i] < dates[j] else -dw
            if nums[i] and nums[j] and nums[i] != nums[j]:
                w += 1.5 if nums[i] < nums[j] else -1.5
            w += 0.5 if i < j else -0.5
            W[i, j] = w                                   # > 0: i should come before j

    def score(order):
        return sum(W[a, b] for k, a in enumerate(order) for b in order[k + 1:])
    if n <= 8:
        return list(max(itertools.permutations(range(n)), key=score))
    order = sorted(range(n), key=lambda i: (dates[i] is None, dates[i] or date.max, nums[i] or 0, i))
    improved = True
    while improved:                                       # move single pages while it helps
        improved = False
        for i in range(n):
            for j in range(n):
                if i == j:
                    continue
                o = order[:]
                o.insert(j, o.pop(i))
                if score(o) > score(order) + 1e-9:
                    order, improved = o, True
    return order


# ------------------------------------------------------------------ 1. photos → draft
def start(cur, phone, want=None, user="owner"):
    """All photos sent since 'bill' → a draft in the history, then question 1."""
    from .scan import bill_summary, match_party, page_entry_date
    cur.execute("SELECT * FROM wa_bill_photos WHERE phone=%s AND NOT used ORDER BY id", (phone,))
    photos = cur.fetchall()
    if not photos:
        return None, "No photos yet. Send *bill*, then the bill photos, then *done*."
    readable = [p for p in photos if p["raw"]]
    failed = [i + 1 for i, p in enumerate(photos) if not p["raw"]]
    if not readable:
        cur.execute("UPDATE wa_bill_photos SET used=TRUE WHERE phone=%s AND NOT used", (phone,))
        return None, "❌ None of the photos could be read. Retake them flat and sharp, then send *bill* again."
    party = None
    if want or readable:
        names = Counter(re.sub(r"\W+", " ", (p["raw"].get("party") or "")).strip().lower() for p in readable)
        names.pop("", None)
        party, _ = match_party(cur, want or (names.most_common(1)[0][0] if names else ""))   # the name most bills agree on
    # page order: printed/written bill numbers when every page has a different one, else the order they arrived
    nums = [_n(p["raw"].get("bill_no")) for p in readable]
    order = best_order([page_entry_date(p["raw"]) for p in readable], nums)
    by_no = all(nums) and len(set(nums)) == len(nums)
    cur.execute("""INSERT INTO msg_batches (created_by, party_id, source, updated_at) VALUES (%s,%s,'whatsapp',NOW())
                   RETURNING id""", (f"{user} (WhatsApp)", party["id"] if party else None))
    bid = cur.fetchone()["id"]
    for k, i in enumerate(order, 1):
        p = readable[i]
        s = bill_summary(p["raw"])
        cur.execute("""INSERT INTO msg_bills (batch_id, raw, photo_path, media_id, page_no, bill_date, read_total)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                    (bid, json.dumps(p["raw"]), p["photo_path"] or "", p["media_id"], k, page_entry_date(p["raw"]),
                     s["total"]))
    cur.execute("UPDATE wa_bill_photos SET used=TRUE WHERE phone=%s AND NOT used", (phone,))
    name = party["name"] if party else (want or "Transporter")
    n = len(readable)
    head = (f"🧾 *{name}* — {len(photos)} photo{'s' if len(photos) > 1 else ''} received, "
            f"{'all' if n == len(photos) else n} read")
    if n > 1 and any(nums):
        head += "\nOrder: " + " → ".join(str(nums[i] or f"photo {i + 1}") for i in order)
    if failed:
        head += (f"\n⚠ Photo {', '.join(map(str, failed))} could not be read. Send {'it' if len(failed) == 1 else 'them'} "
                 "again now — it joins these bills.")
    if n == 1:
        return {"mode": "billq", "step": "dates", "bid": bid}, head + "\n\n" + _date_question(cur, bid)
    return ({"mode": "billq", "step": "serial", "bid": bid},
            head + f"\n\n*Question 1:* Are these {n} bills in serial — one day each, one after another? (yes / no)"
            "\n_(wrong transporter? just send its name)_")


# ------------------------------------------------------------------ 2. dates
def _guess_start(cur, bid):
    """Start date for serial bills: the day after the party's last bill; else the date most pages agree on
    (each page's lower date minus its place in the series — one misread 7↔9 cannot move it)."""
    cur.execute("SELECT party_id FROM msg_batches WHERE id=%s", (bid,))
    party_id = cur.fetchone()["party_id"]
    pages = _pages(cur, bid)
    votes = Counter(p["bill_date"] - timedelta(days=k) for k, p in enumerate(pages) if p["bill_date"])
    read = votes.most_common(1)[0][0] if votes else None
    end = last_end(cur, party_id, bid)
    if end:
        s = end + timedelta(days=1)
        n = len(pages)
        # the history is trusted unless it is clearly off: bills read 3+ days away, or an end date in the future
        if read and (abs((s - read).days) > 2 or s + timedelta(days=n - 1) > today()):
            return read, end, read
        if not read and s + timedelta(days=n - 1) > today():
            return None, end, read
        return s, end, read
    return read, None, read


def _date_question(cur, bid):
    pages = _pages(cur, bid)
    n = len(pages)
    s, last, read = _guess_start(cur, bid)
    if n == 1:
        d = pages[0]["bill_date"] or s
        if not d:
            return "What is the date of this bill (the date in the Date column)? e.g. *7/12*"
        return f"*Question:* Is this bill of *{d:%d/%m/%Y}*? (yes / no)"
    if not s:
        return f"*Question 2:* What is the start date (first bill's Date column)? e.g. *7/12*"
    q = f"*Question 2:* Start *{s:%d/%m/%Y}* → end *{s + timedelta(days=n - 1):%d/%m/%Y}*? (yes / no)"
    if last:
        q += f"\n_(last {_party_name(cur, bid)} bill ended {last:%d/%m/%Y}"
        if read and read != s:
            q += f"; the first bill looks like {read:%d/%m}"
        elif s != last + timedelta(days=1):
            q += f" — these bills are read as starting {s:%d/%m}"
        q += ")_"
    return q


def _party_name(cur, bid):
    cur.execute("SELECT p.name FROM msg_batches b LEFT JOIN parties p ON p.id=b.party_id WHERE b.id=%s", (bid,))
    r = cur.fetchone()
    return (r and r["name"]) or "the"


def _serial(cur, bid, s):
    for k, p in enumerate(_pages(cur, bid)):
        cur.execute("UPDATE msg_bills SET bill_date=%s WHERE id=%s", (s + timedelta(days=k), p["id"]))
    cur.execute("UPDATE msg_batches SET serial=TRUE WHERE id=%s", (bid,))


# ------------------------------------------------------------------ 3. the message
def build(cur, bid):
    from .scan import indian
    cur.execute("SELECT b.*, p.name AS party_name FROM msg_batches b LEFT JOIN parties p ON p.id=b.party_id WHERE b.id=%s", (bid,))
    b = cur.fetchone()
    pages = sorted(_pages(cur, bid), key=lambda p: (p["bill_date"] is None, p["bill_date"] or date.max, p["page_no"] or 0))
    name = b["party_name"] or "Transporter"
    total = sum((Decimal(p["final_total"] if p["final_total"] is not None else p["read_total"] or 0) for p in pages), Decimal(0))
    dated = [p["bill_date"] for p in pages if p["bill_date"]]
    end = max(dated) if dated else None
    lines = [name, f"Bill upto {end:%d/%m/%Y}" if end else "Bill upto", ""]
    for p in pages:
        amt = p["final_total"] if p["final_total"] is not None else p["read_total"] or 0
        label = p["bill_date"].strftime("%d%m%y") if p["bill_date"] else (p["raw"] or {}).get("bill_no") or f"page {p['page_no']}"
        lines.append(f"Bill {label} = {indian(amt)}")
    lines += ["--------------------", f"TOTAL = {indian(total)}"]
    text = "\n".join(lines)
    cur.execute("""UPDATE msg_batches SET sent_text=%s, start_date=%s, end_date=%s, total=%s, updated_at=NOW()
                   WHERE id=%s""", (text, min(dated) if dated else None, end, total, bid))
    return text, pages


def _notes(pages):
    from .scan import bill_summary, indian
    out = []
    for p in pages:
        s = bill_summary(p["raw"] or {})
        lab = p["bill_date"].strftime("%d/%m") if p["bill_date"] else f"page {p['page_no']}"
        other = (p["raw"] or {}).get("_other")
        if p["corrected"]:
            out.append(f"✏ {lab}: {p['corrected']}")
        elif other:
            out.append(f"⚠ {lab}: Claude and Gemini read it differently ({indian(s['total'])} vs {indian(Decimal(other['total']))}) "
                       f"— check that bill, then *correct {lab}* or *{lab} = amount*")
        elif not s["ok"] and (p["raw"] or {}):
            out.append(f"⚠ {lab}: TOTAL {indian(s['total'])} ≠ lines {indian(s['rows_sum'])} — please check")
    return out


def finish(cur, bid, changed=None):
    text, pages = build(cur, bid)
    notes = _notes(pages)
    typed = not any(p["raw"] for p in pages)
    tail = ("\n".join(notes) + "\n\n" if notes else ("✅ Ready.\n\n" if typed else "✅ Every TOTAL matches its lines.\n\n"))
    if changed:
        tail = changed + "\n" + tail
    if typed:
        tail += ("Forward the message above to the transporter.\nTo change a day: *12/12 = 60678*. "
                 "Two days in the wrong place? *swap 7/12 12/12*. Reply *ok* when it's right.")
        return {"mode": "billq", "step": "fix", "bid": bid}, {"texts": [text, tail]}
    tail += ("Forward the message above to the transporter.\n"
             "If a day's amount is wrong, reply *correct 12/12* (I read that bill again), "
             "or set it yourself: *12/12 = 60678*. Two days in the wrong place? *swap 7/12 12/12*. "
             "Reply *ok* when it's right.")
    return {"mode": "billq", "step": "fix", "bid": bid}, {"texts": [text, tail]}


# ------------------------------------------------------------------ answers
def answer(cur, phone, state, low, raw_text):
    """→ (new_state, reply) or (None, None) when the text is not for this flow (a new command)."""
    bid = state.get("bid")
    step = state.get("step")
    t = re.sub(r"[^\w/\-.=:,₹ ]", "", low).strip()
    if t in ("cancel", "stop"):
        return {}, "Bill message stopped. It stays in Settings → Bill Messages."
    if step in ("serial", "dates") and t not in YES and t not in NO and not user_date(t) and len(t) >= 3:
        from .scan import match_party
        p, _ = match_party(cur, t)
        key = re.sub(r"[^a-z0-9]", "", t)
        if p and (re.sub(r"[^a-z0-9]", "", p["name"].lower()).startswith(key[:3])):   # they corrected the transporter
            cur.execute("UPDATE msg_batches SET party_id=%s WHERE id=%s", (p["id"], bid))
            _log(cur, bid, f"transporter set to {p['name']}")
            q = (f"*Question 1:* Are these {len(_pages(cur, bid))} bills in serial — one day each? (yes / no)"
                 if step == "serial" else _date_question(cur, bid))
            return state, f"✅ Transporter: *{p['name']}*.\n\n{q}"
    if step == "serial":
        if t in YES:
            return {"mode": "billq", "step": "dates", "bid": bid}, _date_question(cur, bid)
        if t in NO:
            cur.execute("UPDATE msg_batches SET serial=FALSE WHERE id=%s", (bid,))
            missing = [p["page_no"] for p in _pages(cur, bid) if not p["bill_date"]]
            if missing:
                return ({"mode": "billq", "step": "page_date", "bid": bid, "page": missing[0]},
                        f"I could not read the date (Date column) of bill {missing[0]}. What is its date? e.g. *9/12*")
            _log(cur, bid, "not serial — each bill's own Date column used")
            return finish(cur, bid)
        return None, None                                # another command — the question stays open
    if step == "dates":
        pages = _pages(cur, bid)
        if t in YES:
            if len(pages) == 1:
                d = pages[0]["bill_date"] or _guess_start(cur, bid)[0]
                if not d:
                    return {"mode": "billq", "step": "start", "bid": bid}, "What is the date of this bill? e.g. *7/12*"
                cur.execute("UPDATE msg_bills SET bill_date=%s WHERE id=%s", (d, pages[0]["id"]))
            else:
                s = _guess_start(cur, bid)[0]
                if not s:
                    return {"mode": "billq", "step": "start", "bid": bid}, "What is the start date? e.g. *7/12*"
                _serial(cur, bid, s)
                _log(cur, bid, f"serial from {s:%d/%m/%Y}")
            return finish(cur, bid)
        d = user_date(t)
        if d:                                            # they typed the start date straight away
            return _set_start(cur, bid, d)
        if t in NO:
            return ({"mode": "billq", "step": "start", "bid": bid},
                    "OK — send the correct start date (first bill), e.g. *7/12*" if len(pages) > 1 else
                    "OK — send the correct date of this bill, e.g. *7/12*")
        return None, None
    if step == "start":
        d = user_date(t)
        if not d:
            return None, None
        return _set_start(cur, bid, d)
    if step == "page_date":
        d = user_date(t)
        if not d:
            return None, None
        cur.execute("UPDATE msg_bills SET bill_date=%s WHERE batch_id=%s AND page_no=%s", (d, bid, state.get("page")))
        missing = [p["page_no"] for p in _pages(cur, bid) if not p["bill_date"]]
        if missing:
            return ({"mode": "billq", "step": "page_date", "bid": bid, "page": missing[0]},
                    f"And the date of bill {missing[0]}?")
        return finish(cur, bid)
    if step == "party":
        if "\n" in raw_text or not re.fullmatch(r"[a-z][a-z .&'\-]{1,40}", t) or t in YES or t in NO:
            return None, None                            # not a name: another command
        return answer_party(cur, state, t, raw_text)
    if step == "fix":
        return fix(cur, bid, t, state)
    return None, None


def _set_start(cur, bid, d):
    pages = _pages(cur, bid)
    if len(pages) == 1:
        cur.execute("UPDATE msg_bills SET bill_date=%s WHERE id=%s", (d, pages[0]["id"]))
    else:
        _serial(cur, bid, d)
    _log(cur, bid, f"start date given by owner: {d:%d/%m/%Y}")
    return finish(cur, bid)


FIX_WORDS = r"(?:correct|correction|wrong|fix|check|recheck|re-check|again|galat|change|edit|redo)"


def fix(cur, bid, t, state):
    """After the message: correct one day (read again) or set its amount; *ok* ends."""
    from .scan import indian
    if t in END or t in YES:
        return {}, "👍 Saved in Settings → Bill Messages. Send *bill* for the next one."
    sw = re.fullmatch(r"(?:swap|exchange|interchange|badlo)\s+(\S+(?:\s+[a-z]{3,9})?)\s+(?:and\s+|with\s+|&\s*|<->\s*)?(\S+(?:\s+[a-z]{3,9})?)", t)
    if sw and user_date(sw.group(1)) and user_date(sw.group(2)):      # swap 7/12 12/12 → the two bills change days
        d1, d2 = user_date(sw.group(1)), user_date(sw.group(2))
        p1, p2 = _page_on(cur, bid, d1), _page_on(cur, bid, d2)
        if not p1 or not p2:
            return state, _which(cur, bid, d1 if not p1 else d2)
        cur.execute("UPDATE msg_bills SET bill_date=%s WHERE id=%s", (d2, p1["id"]))
        cur.execute("UPDATE msg_bills SET bill_date=%s WHERE id=%s", (d1, p2["id"]))
        _log(cur, bid, f"swapped {d1:%d/%m} and {d2:%d/%m}")
        return finish(cur, bid, f"🔀 {d1:%d/%m} and {d2:%d/%m} swapped. New message above.")
    m = re.fullmatch(rf"(?:{FIX_WORDS}\s+)?(?:bill\s+)?(?:of\s+)?([\w/\-.: ]+?)\s*(?:=|:|-|is|ko|to|rs\.?|₹|\s)\s*₹?\s*([\d,]{{3,9}})(?:\.\d+)?", t)
    if m and user_date(m.group(1)):                     # 12/12 = 60678 → set by hand
        d, amt = user_date(m.group(1)), Decimal(m.group(2).replace(",", ""))
        p = _page_on(cur, bid, d)
        if not p:
            return state, _which(cur, bid, d)
        old = p["final_total"] if p["final_total"] is not None else p["read_total"]
        cur.execute("UPDATE msg_bills SET final_total=%s, corrected=%s WHERE id=%s",
                    (amt, f"set by you: {indian(old or 0)} → {indian(amt)}", p["id"]))
        _log(cur, bid, f"{d:%d/%m} set by owner {old} → {amt}")
        return finish(cur, bid, f"✏ {d:%d/%m/%Y} changed to {indian(amt)}. New message above.")
    m = re.fullmatch(rf"(?:{FIX_WORDS}\s+)?(?:the\s+)?(?:bill\s+)?(?:of\s+)?([\w/\-.: ]+?)(?:\s+{FIX_WORDS})?(?:\s+bill)?", t)
    d = user_date(m.group(1)) if m else None
    if d and (re.search(FIX_WORDS, t) or user_date(t)):
        p = _page_on(cur, bid, d)
        if not p:
            return state, _which(cur, bid, d)
        return reread(cur, bid, p, d, state)
    if re.search(FIX_WORDS, t):
        return state, "Which day? Reply like *correct 12/12* — or set it: *12/12 = 60678*."
    return None, None                                    # something else: a new command


def _page_on(cur, bid, d):
    return next((p for p in _pages(cur, bid) if p["bill_date"] == d), None)


def _which(cur, bid, d):
    days = ", ".join(p["bill_date"].strftime("%d/%m") for p in _pages(cur, bid) if p["bill_date"])
    return f"No bill on {d:%d/%m} in this message. The days are: {days}."


def reread(cur, bid, p, d, state):
    """Read that day's bill photo again (both readers, extra care) and rebuild the whole message."""
    from .scan import bill_summary, indian, read_bill_total
    from .util import UserError
    try:
        data, mime = _photo(p)
        old = p["final_total"] if p["final_total"] is not None else p["read_total"]
        raw = read_bill_total(data, mime, old_total=old)
    except UserError as e:
        return state, f"❌ Could not read {d:%d/%m} again: {e}\nSet it yourself: *{d:%d/%m} = 60678*"
    except Exception:
        return state, f"❌ Could not read {d:%d/%m} again. Set it yourself: *{d:%d/%m} = 60678*"
    s = bill_summary(raw)
    new = Decimal(s["total"])
    if abs(new - Decimal(old or 0)) <= 1:
        msg = (f"🔁 Read {d:%d/%m/%Y} again: TOTAL is still {indian(new)}"
               f"{' and it matches its lines' if s['ok'] else ''}. If it's still wrong, set it: *{d:%d/%m} = 60678*")
        cur.execute("UPDATE msg_bills SET raw=%s WHERE id=%s", (json.dumps(raw), p["id"]))
        return state, msg
    cur.execute("UPDATE msg_bills SET raw=%s, read_total=%s, final_total=NULL, corrected=%s WHERE id=%s",
                (json.dumps(raw), new, f"read again: {indian(old or 0)} → {indian(new)}"
                 + ("" if s["ok"] else " (lines add up to " + indian(s["rows_sum"]) + ")"), p["id"]))
    _log(cur, bid, f"{d:%d/%m} read again {old} → {new}")
    return finish(cur, bid, f"🔁 {d:%d/%m/%Y} read again: {indian(old or 0)} → *{indian(new)}*. New message above.")


def _photo(p):
    from . import storage
    from .util import UserError
    if p["photo_path"]:
        try:
            data, ctype, _ = storage.get(p["photo_path"])
            if data:
                return data, "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
        except Exception:
            pass
    if p["media_id"]:
        from .wa import download_media
        return download_media(p["media_id"])
    raise UserError("the photo is no longer available")


def _renumber(cur, bid):
    from .scan import page_entry_date
    pages = sorted(_pages(cur, bid), key=lambda p: p["id"])            # arrival order
    nums = [_n((p["raw"] or {}).get("bill_no")) for p in pages]
    pages = [pages[i] for i in best_order([page_entry_date(p["raw"] or {}) for p in pages], nums)]
    for k, p in enumerate(pages, 1):
        cur.execute("UPDATE msg_bills SET page_no=%s WHERE id=%s", (k, p["id"]))
    return pages, nums


def add_late(cur, phone, state, pid):
    """A photo that arrives while the questions are open joins the same bills; the question is asked again."""
    from .scan import bill_summary, page_entry_date
    from .wa import read_bill_photo
    bid = state["bid"]
    cur.execute("SELECT * FROM wa_bill_photos WHERE id=%s", (pid,))
    ph = cur.fetchone()
    if not ph["raw"]:
        read_bill_photo(cur, pid)
        cur.execute("SELECT * FROM wa_bill_photos WHERE id=%s", (pid,))
        ph = cur.fetchone()
    if not ph["raw"]:
        return "📷 Photo received but it could not be read — please send it again (flat and sharp)."
    cur.execute("SELECT 1 FROM msg_bills WHERE batch_id=%s AND media_id=%s", (bid, ph["media_id"]))
    if not cur.fetchone():
        s = bill_summary(ph["raw"])
        cur.execute("""INSERT INTO msg_bills (batch_id, raw, photo_path, media_id, page_no, bill_date, read_total)
                       VALUES (%s,%s,%s,%s,999,%s,%s)""",
                    (bid, json.dumps(ph["raw"]), ph["photo_path"] or "", ph["media_id"], page_entry_date(ph["raw"]), s["total"]))
    cur.execute("UPDATE wa_bill_photos SET used=TRUE WHERE id=%s", (pid,))
    pages, nums = _renumber(cur, bid)
    n = len(pages)
    head = f"📷 Added — now *{n} bills*"
    if any(nums):
        head += "\nOrder: " + " → ".join(str(_n((p["raw"] or {}).get("bill_no")) or f"page {k + 1}") for k, p in enumerate(pages))
    if state.get("step") == "serial":
        return head + f".\n\n*Question 1:* Are these {n} bills in serial — one day each, one after another? (yes / no)"
    return head + ".\n\n" + _date_question(cur, bid)


# ------------------------------------------------------------------ typed / pasted lines → the full message
_DATE_TOK = r"(\d{6}|\d{8}|\d{1,2}\s*[./\-]\s*\d{1,2}(?:\s*[./\-]\s*\d{2,4})?)"
LINE = re.compile(rf"^\s*(?:bill\s*(?:no\.?)?\s*)?{_DATE_TOK}\s*(?:=|:|-|–|→|rs\.?|₹)+\s*₹?\s*([\d,]+)(?:\.\d+)?\s*(?:/-)?\s*$", re.I)
TOTAL = re.compile(r"^\s*(?:grand\s+)?total\s*(?:=|:|-)?\s*₹?\s*([\d,]+)", re.I)


def _tok_date(tok):
    tok = re.sub(r"\s", "", tok)
    if re.fullmatch(r"\d{6}", tok):
        tok = f"{tok[:2]}.{tok[2:4]}.{tok[4:]}"
    elif re.fullmatch(r"\d{8}", tok):
        tok = f"{tok[:2]}.{tok[2:4]}.{tok[4:]}"
    return user_date(tok)


def parse_lines(text):
    """'Bill 071226 = 1,79,588' lines (any order, with or without the name / TOTAL) → (rows, written_total, name)."""
    rows, total, name = [], None, ""
    for ln in (text or "").splitlines():
        s = ln.strip().strip("*_`")
        if not s or re.fullmatch(r"[-=_. ]+", s) or re.match(r"(?i)bill\s+upto", s):
            continue
        m = LINE.match(s)
        if m:
            d = _tok_date(m.group(1))
            if d:
                rows.append((d, Decimal(m.group(2).replace(",", ""))))
                continue
        t = TOTAL.match(s)
        if t:
            total = Decimal(t.group(1).replace(",", ""))
            continue
        if not rows and not name and len(s) <= 60 and not re.search(r"\d{4,}", s):
            name = s
    return rows, total, name


def looks_like_lines(text):
    return len(parse_lines(text)[0]) >= 2


def _party_from_history(cur, amounts):
    """The transporter whose earlier bill photos had these same totals (most matches wins)."""
    if not amounts:
        return None
    cur.execute("""SELECT b.party_id, COUNT(*) AS n FROM msg_bills m JOIN msg_batches b ON b.id=m.batch_id
                   WHERE b.party_id IS NOT NULL AND COALESCE(m.final_total, m.read_total) = ANY(%s)
                   GROUP BY b.party_id ORDER BY n DESC LIMIT 1""", ([float(a) for a in amounts],))
    r = cur.fetchone()
    if r and r["n"] >= max(1, len(amounts) // 2):
        cur.execute("SELECT id, name FROM parties WHERE id=%s", (r["party_id"],))
        return cur.fetchone()
    return None


def from_text(cur, phone, text, user="owner"):
    """Pasted day lines → saved as a bill message; asks the transporter only if it can't be found."""
    from .scan import match_party
    rows, total, name = parse_lines(text)
    party = None
    if name:
        party, _ = match_party(cur, name)
    if not party:
        party = _party_from_history(cur, [a for _, a in rows])
    cur.execute("""INSERT INTO msg_batches (created_by, party_id, source, updated_at) VALUES (%s,%s,'whatsapp',NOW())
                   RETURNING id""", (f"{user} (WhatsApp, typed)", party["id"] if party else None))
    bid = cur.fetchone()["id"]
    for k, (d, a) in enumerate(sorted(rows), 1):
        cur.execute("""INSERT INTO msg_bills (batch_id, raw, page_no, bill_date, read_total, final_total)
                       VALUES (%s,'{}'::jsonb,%s,%s,%s,%s)""", (bid, k, d, a, a))
    _log(cur, bid, f"typed lines: {len(rows)} days" + (f", written TOTAL {total}" if total is not None else ""))
    if not party:
        return ({"mode": "billq", "step": "party", "bid": bid, "written": str(total) if total is not None else "", "name": name},
                f"🧾 {len(rows)} days read. *Which transporter?* (send the name, e.g. *gajalaxmi*)")
    return _text_finish(cur, bid, total)


def _text_finish(cur, bid, written):
    from .scan import indian
    st, reply = finish(cur, bid)
    cur.execute("SELECT total FROM msg_batches WHERE id=%s", (bid,))
    real = cur.fetchone()["total"]
    if written not in (None, "") and abs(Decimal(str(written)) - Decimal(real)) > 1:
        reply["texts"][1] = (f"⚠ Your TOTAL was {indian(Decimal(str(written)))}, but the days add up to *{indian(real)}* — "
                             "the message uses the correct sum.\n" + reply["texts"][1])
    return st, reply


def answer_party(cur, state, t, raw_text):
    from .scan import match_party
    bid = state["bid"]
    p, _ = match_party(cur, t)
    if p:
        cur.execute("UPDATE msg_batches SET party_id=%s WHERE id=%s", (p["id"], bid))
    else:                                                # not a known transporter: use the name as typed
        name = raw_text.strip()[:60]
        cur.execute("SELECT id FROM parties WHERE LOWER(name)=LOWER(%s)", (name,))
        r = cur.fetchone()
        if not r:
            return state, f"No transporter called “{name}”. Send the name as it is in Credit Transport (e.g. *gajalaxmi*)."
        cur.execute("UPDATE msg_batches SET party_id=%s WHERE id=%s", (r["id"], bid))
    return _text_finish(cur, bid, state.get("written") or None)
