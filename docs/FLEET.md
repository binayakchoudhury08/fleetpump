# FleetPump — one console for every petrol pump

**FleetPump** (repository `binayakchoudhury08/fleetpump`, Vercel project `fleetpump`) is the console: it holds the
code and the list of pumps — licences, names, features, updates — in **its own** Supabase. It runs no pump itself.

Every pump — **Sai Fuel Mart too** — is a client: its own GitHub repository, its own Vercel, its own Supabase.
Sai Fuel Mart keeps its database, logins and data exactly as they are.

## 1. Put the FleetPump console online (once)
1. Supabase → New project `fleetpump` (Mumbai) → Connect → Session pooler URI → this is `DATABASE_URL`.
2. Vercel → Add New → Project → import `binayakchoudhury08/fleetpump` → name it **fleetpump** → Environment Variables:
   | Name | Value |
   |---|---|
   | `FLEET_CONSOLE` | `1` |
   | `DATABASE_URL` | from step 1 |
   | `SECRET_KEY` | any long random text |
   | `SETUP_CODE` | a code you choose, for your first login |
   | `FLEET_SYNC_TOKEN` | any long random text (also used in step 3) |
   | `GITHUB_TOKEN` | a GitHub token (classic, scopes **repo** + **workflow**) — for “Send update now” |
   | `GITHUB_REPO` | `binayakchoudhury08/fleetpump` |
   Deploy → open it → setup code → create your login.
3. GitHub → `fleetpump` → Settings → Secrets and variables → Actions:
   secrets `FLEET_PAT` (the same token) and `FLEET_API_TOKEN` (= `FLEET_SYNC_TOKEN`), variable `FLEET_MASTER_URL`
   (the console's address, e.g. `https://fleetpump.vercel.app`).

## 2. Add Sai Fuel Mart as a client (keeps its data)
1. Console → Generate a pump → name *Sai Fuel Mart*, repository `binayakchoudhury08/sai-fuel-mart`, all features on,
   tick **This pump is already running** → Generate.
2. Sai Fuel Mart's Vercel → Environment Variables → add `LICENCE_KEY` and `LICENCE_SERVER` from its kit → Redeploy.

## 3. New pumps
Console → Generate a pump → give the owner the setup kit (their GitHub repo with you as collaborator, their
Supabase, their Vercel with 5 variables).

## Changes
- Code is changed in `fleetpump`; every push goes to every pump with automatic updates (Sai Fuel Mart included),
  or press **Send update to all pumps now** in the console.
- Only for some pumps: a feature switch on each pump's page. Hold a pump: untick *Get every update*.
- Licence: suspend / renew / valid-until per pump; lock screen 3 days after expiry; 10 days offline grace.
