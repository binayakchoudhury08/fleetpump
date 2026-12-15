"""Fleet — sell this software to other petrol pumps (master site only) + the licence check-in API."""
import json
import os
import re
import secrets
from datetime import date, timedelta

from flask import Blueprint, Response, abort, flash, jsonify, redirect, render_template, request, url_for

from .. import db
from ..fleet import CLIENT_OFF_BY_DEFAULT, FEATURES, _get, _put, answer, is_master, new_key, version
from ..security import audit, claim_form_token, current_user, login_required
from ..util import UserError

bp = Blueprint("fleet", __name__)
api = Blueprint("api_fleet", __name__)

FIELDS = ("name", "tagline", "place", "address", "phone", "gstin", "owner_name", "owner_phone", "github_repo",
          "message", "notes")


def _master_only():
    if not is_master():
        abort(404)


def _repo():
    return os.environ.get("GITHUB_REPO") or "binayakchoudhury08/fleetpump"


def _sync_token(cur):
    if os.environ.get("FLEET_SYNC_TOKEN"):
        return os.environ["FLEET_SYNC_TOKEN"].strip()
    t = _get(cur, "fleet_sync_token")
    if not t:
        t = secrets.token_urlsafe(24)
        _put(cur, "fleet_sync_token", t)
    return t


def _form_pump(form):
    out = {k: re.sub(r"\s+", " ", (form.get(k) or "").strip())[:200] for k in FIELDS}
    out["notes"] = (form.get("notes") or "").strip()[:2000]
    out["github_repo"] = re.sub(r"^https?://github\.com/|\.git$|/$", "", out["github_repo"])
    if out["github_repo"] and not re.fullmatch(r"[\w.-]+/[\w.-]+", out["github_repo"]):
        raise UserError("GitHub repository must look like owner/repo, e.g. ramfuels/pump-software.")
    if not out["name"]:
        raise UserError("Write the pump's name.")
    out["gstin"] = out["gstin"].upper()[:15]
    try:
        out["valid_until"] = date.fromisoformat(form.get("valid_until")) if form.get("valid_until") else None
    except ValueError:
        raise UserError("Valid until must be a date.")
    out["status"] = "suspended" if form.get("status") == "suspended" else "active"
    out["auto_update"] = form.get("auto_update") == "1"
    out["existing"] = form.get("existing") == "1"
    out["features"] = {k: form.get(f"f_{k}") == "1" for k in FEATURES}
    return out


@bp.route("/fleet")
@login_required("owner")
def index():
    _master_only()
    with db.tx() as cur:
        cur.execute("SELECT * FROM fleet_pumps ORDER BY name")
        pumps = cur.fetchall()
        mine = _get(cur, "fleet_self_features", {}) or {}
        token = _sync_token(cur)
    return render_template("fleet/index.html", pumps=pumps, FEATURES=FEATURES, mine=mine, version=version(),
                           token=token, repo=_repo(), today=date.today(), master_url=request.host_url.rstrip("/"))


@bp.route("/fleet/self", methods=["POST"])
@login_required("owner")
def self_features():
    """Switch a feature off for THIS site only (Sai Fuel Mart) — e.g. something built only for client pumps."""
    _master_only()
    with db.tx() as cur:
        claim_form_token(cur)
        f = {k: request.form.get(f"f_{k}") == "1" for k in FEATURES}
        _put(cur, "fleet_self_features", f)
        audit(cur, "update", "settings", None, "Fleet: features of this site — " +
              ", ".join(f"{k} {'on' if v else 'off'}" for k, v in f.items()))
    from .. import fleet
    fleet._memo["f"] = None
    flash("Features of this site saved.", "success")
    return redirect(url_for("fleet.index"))


@bp.route("/fleet/new", methods=["GET", "POST"])
@login_required("owner")
def new():
    _master_only()
    if request.method == "GET":
        return render_template("fleet/edit.html", p=None, FEATURES=FEATURES, OFF=CLIENT_OFF_BY_DEFAULT,
                               default_until=date.today() + timedelta(days=365))
    p = _form_pump(request.form)
    with db.tx() as cur:
        claim_form_token(cur)
        key = new_key()
        cur.execute("""INSERT INTO fleet_pumps (licence_key, name, tagline, place, address, phone, gstin, owner_name,
                       owner_phone, github_repo, auto_update, status, valid_until, features, message, notes, secret_key, setup_code, existing)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (key, p["name"], p["tagline"], p["place"], p["address"], p["phone"], p["gstin"], p["owner_name"],
                     p["owner_phone"], p["github_repo"], p["auto_update"], p["status"], p["valid_until"],
                     json.dumps(p["features"]), p["message"], p["notes"], secrets.token_hex(32),
                     f"{secrets.randbelow(900000) + 100000}", p["existing"]))
        pid = cur.fetchone()["id"]
        audit(cur, "create", "fleet_pump", pid, f"Fleet: new pump “{p['name']}” (licence {key})")
    flash(f"“{p['name']}” generated. Follow the setup kit below to put it online.", "success")
    return redirect(url_for("fleet.pump", pid=pid) + "#kit")


def _pump(cur, pid):
    cur.execute("SELECT * FROM fleet_pumps WHERE id=%s", (pid,))
    p = cur.fetchone()
    if not p:
        abort(404)
    return p


@bp.route("/fleet/<int:pid>", methods=["GET", "POST"])
@login_required("owner")
def pump(pid):
    _master_only()
    with db.tx() as cur:
        p = _pump(cur, pid)
        if request.method == "POST":
            claim_form_token(cur)
            f = _form_pump(request.form)
            cur.execute("""UPDATE fleet_pumps SET name=%s, tagline=%s, place=%s, address=%s, phone=%s, gstin=%s,
                           owner_name=%s, owner_phone=%s, github_repo=%s, auto_update=%s, status=%s, valid_until=%s,
                           features=%s, message=%s, notes=%s, existing=%s WHERE id=%s""",
                        (f["name"], f["tagline"], f["place"], f["address"], f["phone"], f["gstin"], f["owner_name"],
                         f["owner_phone"], f["github_repo"], f["auto_update"], f["status"], f["valid_until"],
                         json.dumps(f["features"]), f["message"], f["notes"], f["existing"], pid))
            audit(cur, "update", "fleet_pump", pid,
                  f"Fleet: “{f['name']}” saved — {f['status']}, valid until {f['valid_until'] or '—'}, "
                  f"updates {'auto' if f['auto_update'] else 'held'}, off: "
                  + (", ".join(k for k, v in f["features"].items() if not v) or "none"))
            flash(f"“{f['name']}” saved. The pump picks it up at its next check-in (within 6 hours, or at once "
                  "when its owner opens Settings → Licence → Check now).", "success")
            return redirect(url_for("fleet.pump", pid=pid))
        token = _sync_token(cur)
    return render_template("fleet/edit.html", p=p, FEATURES=FEATURES, OFF=CLIENT_OFF_BY_DEFAULT,
                           kit=_kit(p, request.host_url.rstrip("/")), token=token, repo=_repo())


@bp.route("/fleet/<int:pid>/kit.txt")
@login_required("owner")
def kit_txt(pid):
    _master_only()
    with db.tx() as cur:
        p = _pump(cur, pid)
    k = _kit(p, request.host_url.rstrip("/"))
    text = "\n".join([f"SETUP KIT — {p['name']}", "=" * 40, ""] +
                     [f"{i}. {s['title']}\n   " + "\n   ".join(s["lines"]) + "\n" for i, s in enumerate(k["steps"], 1)] +
                     ["Environment variables for Vercel:", ""] + [f"{n} = {v}" for n, v, _ in k["env"]])
    name = re.sub(r"[^A-Za-z0-9 _.-]", "", p["name"]).strip() or "pump"
    return Response(text, mimetype="text/plain",
                    headers={"Content-Disposition": f'attachment; filename="Setup kit {name}.txt"'})


@bp.route("/fleet/<int:pid>/renew", methods=["POST"])
@login_required("owner")
def renew(pid):
    _master_only()
    months = int(request.form.get("months") or 12)
    with db.tx() as cur:
        claim_form_token(cur)
        p = _pump(cur, pid)
        start = max(p["valid_until"] or date.today(), date.today())
        y, m = divmod(start.month - 1 + months, 12)
        import calendar
        new_until = date(start.year + y, m + 1, min(start.day, calendar.monthrange(start.year + y, m + 1)[1]))
        cur.execute("UPDATE fleet_pumps SET valid_until=%s, status='active' WHERE id=%s", (new_until, pid))
        audit(cur, "update", "fleet_pump", pid, f"Fleet: “{p['name']}” renewed {months} months → {new_until:%d %b %Y}")
    flash(f"Renewed until {new_until:%d %b %Y}.", "success")
    return redirect(url_for("fleet.pump", pid=pid))


@bp.route("/fleet/<int:pid>/delete", methods=["POST"])
@login_required("owner")
def delete(pid):
    _master_only()
    with db.tx() as cur:
        claim_form_token(cur)
        p = _pump(cur, pid)
        cur.execute("DELETE FROM fleet_pumps WHERE id=%s", (pid,))
        audit(cur, "delete", "fleet_pump", pid, f"Fleet: “{p['name']}” removed (licence {p['licence_key']} stops working)")
    flash(f"“{p['name']}” removed — its licence key no longer works.", "success")
    return redirect(url_for("fleet.index"))


@bp.route("/fleet/push", methods=["POST"])
@login_required("owner")
def push_now():
    """Start the GitHub workflow that copies the current code to every client repository now."""
    _master_only()
    import requests
    tok = os.environ.get("GITHUB_TOKEN")
    with db.tx() as cur:
        claim_form_token(cur)
    if not tok:
        raise UserError("GITHUB_TOKEN is not set in Vercel (the same token the Tally robot uses).")
    r = requests.post(f"https://api.github.com/repos/{_repo()}/actions/workflows/fleet-sync.yml/dispatches", timeout=15,
                      headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"},
                      json={"ref": os.environ.get("GITHUB_REF", "main")})
    if r.status_code >= 300:
        raise UserError(f"GitHub refused to start the update ({r.status_code}): {r.text[:160]}")
    flash("Update started — every client pump with automatic updates gets the current code in 1–2 minutes, "
          "then its Vercel deploys it.", "success")
    return redirect(url_for("fleet.index"))


def _kit(p, master):
    if p.get("existing"):                                # already running (e.g. Sai Fuel Mart): only join the fleet
        env = [("LICENCE_KEY", p["licence_key"], "this pump's licence"),
               ("LICENCE_SERVER", master, "the FleetPump console — the pump checks its licence here")]
        steps = [
            {"title": "Repository", "lines": [
                f"Write its GitHub repository here (e.g. binayakchoudhury08/sai-fuel-mart) and keep “Get every update” ticked.",
                "If the repository belongs to someone else, they add you as collaborator (Write)."]},
            {"title": "Its Vercel", "lines": [
                "Vercel → the pump's project → Settings → Environment Variables → add the two below → Redeploy.",
                "Nothing else changes: same database, same logins, same data."]},
            {"title": "Check", "lines": [
                "Open the pump's site → Settings → Licence → Check now. It shows Active.",
                "This page shows “last seen” and its version."]},
        ]
        return {"env": env, "steps": steps}
    env = [
        ("DATABASE_URL", "(from the pump's Supabase — step 3)", "the pump's own database"),
        ("SECRET_KEY", p["secret_key"], "keeps logins safe — do not share"),
        ("SETUP_CODE", p["setup_code"], "needed once, to create the owner's login"),
        ("LICENCE_KEY", p["licence_key"], "this pump's licence"),
        ("LICENCE_SERVER", master, "your site — the pump checks its licence here"),
    ]
    me = _repo().split("/")[0]
    steps = [
        {"title": "GitHub (the pump owner)", "lines": [
            "Create a free GitHub account (github.com) if they have none.",
            "Create a new PRIVATE repository, empty (no README), e.g. pump-software.",
            f"Settings → Collaborators → Add people → {me} (Write access). You accept the invitation from your email.",
            f"Write the repository here (owner/repo) and Save — e.g. {(p['owner_name'] or 'owner').split()[0].lower() if p['owner_name'] else 'owner'}/pump-software."]},
        {"title": "Send the code", "lines": [
            "Fleet → “Send update to all pumps now” (or just wait for your next code change — it goes to every pump).",
            "The pump's repository now has the full software."]},
        {"title": "Supabase (the pump owner)", "lines": [
            "supabase.com → New project (region: Mumbai). Keep the database password.",
            "Connect → Session pooler → copy the URI, put the password in it → this is DATABASE_URL."]},
        {"title": "Vercel (the pump owner)", "lines": [
            "vercel.com → sign up with the same GitHub account → Add New → Project → Import the repository.",
            "Environment Variables: add the five below, then Deploy.",
            "Optional later: ANTHROPIC_API_KEY / GEMINI_API_KEY (page reading), WhatsApp keys, Supabase storage keys."]},
        {"title": "First login", "lines": [
            "Open the Vercel address → it asks for the setup code → create the owner's login.",
            f"The site shows “{p['name']}” by itself (it reads its name from your licence server)."]},
    ]
    return {"env": env, "steps": steps}


# ------------------------------------------------------------------ public API
@api.route("/api/fleet/checkin", methods=["POST"])
def checkin():
    if not is_master():
        abort(404)
    payload = request.get_json(silent=True) or {}
    with db.tx() as cur:
        return jsonify(answer(cur, payload))


@api.route("/api/fleet/targets")
def targets():
    """For the fleet-sync GitHub workflow: which repositories get the code (auto-update, licence active)."""
    if not is_master():
        abort(404)
    with db.tx() as cur:
        token = os.environ.get("FLEET_SYNC_TOKEN", "").strip() or _get(cur, "fleet_sync_token")
        if not token or not secrets.compare_digest(request.headers.get("X-Fleet-Token", ""), token):
            abort(403)
        cur.execute("""SELECT github_repo FROM fleet_pumps WHERE github_repo <> '' AND auto_update AND status='active'
                       ORDER BY id""")
        repos = [r["github_repo"] for r in cur.fetchall()]
    return Response("\n".join(repos) + ("\n" if repos else ""), mimetype="text/plain")


# ------------------------------------------------------------------ client: Settings → Licence
@bp.route("/licence")
@login_required("owner")
def licence():
    from .. import fleet
    with db.tx() as cur:
        s = _get(cur, "licence_state", {}) or {}
    return render_template("fleet/licence.html", s=s, master=is_master(), version=version(),
                           server=fleet.server(), reason=fleet.lock_reason() if not is_master() else None,
                           FEATURES=FEATURES)


@bp.route("/licence/check", methods=["POST"])
@login_required("owner")
def licence_check():
    from .. import fleet
    with db.tx() as cur:
        claim_form_token(cur)
    s = fleet.check_in(force=True) or {}
    if s.get("error"):
        flash(f"Could not reach the licence server: {s['error']}", "error")
    else:
        flash(f"Licence checked: {s.get('status')}.", "success")
    return redirect(url_for("fleet.licence"))
