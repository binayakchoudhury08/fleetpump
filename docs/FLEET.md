# Selling the software to other petrol pumps (Fleet)

One codebase, many pumps. Sai Fuel Mart's own site is the **main site**: it gives out licences and
sends every code update to the other pumps. Each other pump has **its own** GitHub repository, Vercel
and Supabase — its data never touches yours.

## One-time setup (you)
1. GitHub → Settings → Developer settings → Personal access tokens → **Tokens (classic)** →
   scopes **repo** + **workflow**.
2. This repository → Settings → Secrets and variables → Actions:
   - secret `FLEET_PAT` = that token
   - secret `FLEET_API_TOKEN` = the token shown on **Settings → Fleet (pumps) → How updates reach the pumps**
   - variable `FLEET_MASTER_URL` = your site's address (e.g. `https://sai-fuel-mart.vercel.app`)

## A new pump
1. Settings → Fleet (pumps) → **Generate a new pump**: name, tagline, place, owner, features, valid until.
2. Open its **Setup kit** and give it to the pump owner (or do it with them):
   GitHub repo (you as collaborator, Write) → write the repo on the pump's page → **Send update to all pumps now**
   → Supabase → Vercel (import the repo, add the 5 variables) → first login with the setup code.
3. The pump's site shows its own name; it checks its licence every 6 hours.

## Changes
- **For every pump**: change the code as usual — every push to `main` goes to all pumps with automatic updates.
- **Only for some pumps / not for Sai Fuel Mart**: put the change behind a feature key in `sfm/fleet.py`
  (`FEATURES`), then switch it on per pump (its page) or off for this site (Fleet → Features of this site).
- **Hold one pump** on its current version: untick *Get every update automatically* on its page.

## Licence
- Suspend, renew or set *valid until* on the pump's page. Suspended, or 3 days past *valid until* → lock screen.
- A pump that cannot reach the main site keeps working for 10 days, then locks until it can.
- The data always stays in the pump's own Supabase.
