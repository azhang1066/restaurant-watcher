# Restaurant Watcher — Working Plan

This file tracks **open work and the decisions behind the design**. It is deliberately not a
second copy of the code's documentation: what each module does and why is in its docstring
(start with `main.py`, `checker.py`, `app.py`, `db.py`), and how to run and operate the tool is
in the [README](README.md). Finished work is dropped once done — `git log` has it. Numbers that
change daily (how many rows are verified, test counts) are not recorded here; ask the database
and `pytest`.

## 1. Overview

**Stack:** Python 3.13, SQLite (stdlib), `requests`, the `anthropic` SDK, `apscheduler`,
`python-dotenv`, `flask`; `pytest` / `ruff` / `mypy` for checks (CI runs all three).

Flat layout, one module per role:

| File | Role |
|---|---|
| `main.py` | The weekly run: lock, retry pending alerts, check each verified restaurant, housekeeping, monitor ping. Also the scheduler. |
| `checker.py` | `check_one()` — one restaurant's whole check; used by the scheduler and the dashboard's Check-now. |
| `db.py` | Schema, versioned migrations, all SQL. Also the small `meta`, `pending_adds` and `api_calls` (spend budget) tables. |
| `places_client.py` | Google Places API (New): text search, status poll, link lookups, typed errors. |
| `maps_link.py` | Reads a pasted Google Maps link (short links expanded to Google hosts only) and decides whether the place is a trackable restaurant or store. |
| `closure_checker.py` | Claude + web search "closing soon" judgment. Raises when it can't read a verdict. |
| `notifier.py` | ntfy + optional SMTP, healthcheck ping. |
| `app.py`, `templates/`, `static/` | Flask dashboard. `static/app.js` holds the delete confirm and the lock-on-submit for POST forms. |
| `seed.py` | Bulk-add from a text file (rows land unverified). |
| `auth.py` | Accounts: login, sign-up rules, loopback-binding guard, in-memory rate limiter. |
| `config.py`, `statuses.py`, `http_session.py` | Env helpers + logging, status constants/labels, the shared retry policy. |

## 2. Design decisions worth keeping

- **Verification gates checking.** Text Search returns exactly one guess with no confidence, so a
  wrong "Lilia" watches as happily as the right one. Unverified rows are skipped entirely (no API
  calls, no alerts); the dashboard's confirm step is the same question asked before the row exists.
- **Result and alert are recorded together.** `check_one()` writes the new status and a
  `pending_alert` marker in one transaction, then sends and clears it. A dead ntfy loses nothing and
  repeats nothing; each run delivers leftovers first, archived rows included.
- **Alerts fire on transitions, not states** — a move *into* a closed status, or the closing-soon
  flag going 0→1. Only a news check moves that flag; plain runs and Check-now carry it forward.
  Archiving keys off the status itself so a stranded row still leaves the active list.
- **The news check is optional and fallible.** A failed or unreadable one keeps the stored flag
  (clearing it would re-arm an alert already sent); it never costs the Places status.
- **Check-now is the cheap half only** (no Claude call, run counter untouched), and is offered only
  for rows a scheduled run would check — one rule, `checker.is_checkable()`.
- **The spending buttons are bounded in layers.** Check now has a per-row cooldown (checked within
  `CHECK_NOW_COOLDOWN_HOURS`, by anyone, is refused); Search and Check now each draw on a rolling
  24-hour budget (`db.spend_budget`, counted *before* the call so a billed failure still counts);
  forms lock their buttons on submit as a convenience. The budgets count dashboard presses only —
  refusing a scheduled check would silently stop the watching, and the dashboard never calls Claude,
  so there is no Claude budget. Provider quotas are the backstop (section 4).
- **Auth is a login on every page, with in-UI sign-up, and every list is private.** Threat model: a few
  trusted people on several devices. Accounts (hashed passwords) live in the `users` table, so one
  works everywhere. `restaurants.user_id` owns each row, and every dashboard query goes through
  `app._uid()` so a request can't read or change another list (another's id is a 404); the scheduler,
  `seed.py` and tests pass no user and see every row. The first account adopts rows that predate
  accounts. Open sign-up on a reachable server would hand strangers the money-spending buttons, so
  `serve()` refuses a non-loopback host unless sign-up takes a code or is off. TLS comes from a proxy or
  from `DASHBOARD_TLS_*`, so the cookie's `Secure` flag (automatic with the latter) and
  `X-Forwarded-For` trust are opt-in. Sessions carry a stamp of the password hash, so a password
  change or reset signs out every other device. Each account has its own email, confirmed by a
  link before the account can be used; that address is used only for confirmation and reset links.
- **Alerts follow the list's owner.** ntfy goes to the owner's own topic (Settings), falling back to
  `NTFY_TOPIC`; email is one address for the whole install, and run-level pushes (failures, scheduler
  gap) go to the install's topic. The spend budgets stay global.
- **Destruction is graded:** archive (a closure; reversible), reject (an unverified wrong match;
  history deleted), delete (anything; confirm dialog, logged with the place_id).
- **Watching the watcher.** A dead scheduler can't report itself: `HEALTHCHECK_URL` is pinged after
  each run for an external monitor, the scheduler pushes on restart after a long gap, and the
  dashboard flags stale rows.

## 3. External services

- **Google Places (New).** `places:searchText` (seed + add form; sends `includedType: restaurant` plus an optional
  `SEARCH_BIAS_LAT/LNG/RADIUS_M` location bias) and `GET /places/{id}` (every run).
  The add-by-link form (`maps_link.py`) makes one of two calls. A link with a place id gets Place
  Details. Any other link gets a Text Search for the link's name, biased to its pin, with no
  `includedType` so stores count, and only the result whose `googleMapsUri` CID matches the link
  is accepted. Both calls ask for `businessStatus,types,primaryType` on top of the name-search
  fields. These are believed to bill at no more than the Pro tier; confirm that against Google's
  field→SKU table before relying on it.
  The status field mask stays at `id,businessStatus,displayName` on purpose — adding rating, hours
  and the like moves the whole call to the Enterprise SKU. 404 → `PlaceNotFound`; 401/403 →
  `PlacesAuthError` (aborts the run); an unknown status value is stored as `UNSPECIFIED`.
- **Anthropic.** Model and tool version are constants overridable from `.env`; the SDK's retries are
  set explicitly (`MAX_RETRIES`, `TIMEOUT_SECONDS`). Truncated, `pause_turn` and non-JSON replies
  are handled in `closure_checker`.
- **ntfy.** Topics are public; the name is the secret, so placeholders are refused. No delivery
  confirmation.

## 4. Known gaps and risks

- **Auth limits.** TLS is optional (`DASHBOARD_TLS_CERT/KEY` → cheroot, else a proxy/tunnel in front;
  README, "Reaching it from a phone"). Sign-up and the email-verification gate both need SMTP, so
  sign-up is refused without it and the gate is skipped (else everyone is locked out). Without SMTP
  there is no emailed reset; `python app.py reset-password` on the server is the only route. The login
  and per-IP rate limits are in-process memory, so they reset on restart and assume one dashboard
  process.
- **Provider-side spend caps are manual and unconfirmed.** The in-app limits (section 2) don't stop
  a bug in the app or the scheduler itself. Set the Google Cloud Places quota + billing budget alert
  and the Anthropic monthly limit (README, "Backstop at the provider"), then delete this line.
  Per-IP limits only slow button-mashing down; they aren't a spend cap.
- **Serial checks.** One restaurant at a time, with retry backoff. Fine at the current size;
  the first thing to revisit is `concurrent.futures`, or per-restaurant cadence.
- **The needs-verifying push repeats every run** while anything is unverified. By design (those
  rows are unwatched), but a seeded file that is never triaged turns it into a standing weekly nag.
- **A temporarily closed place can keep its closing-soon flag indefinitely** — the news check only
  runs on `OPERATIONAL` rows. Deliberate ("closed temporarily" plus "reported closing for good" is
  what the flag is for), but the flag then reflects the last news check, not the present.
- **The restaurants-to-verify queue is manual.** Batch verify exists; there is no one-click "all",
  on purpose — ticking is the act of having looked at the address.
- **Text Search bias is soft, and there is only one circle.** It sends `includedType: restaurant` and,
  when `SEARCH_BIAS_LAT/LNG` are set, a location bias circle. Both are preferences, not filters, so
  wrong matches are fewer but the confirm step still matters. The list covers several cities, so one
  bias circle would favor one city and make matches elsewhere worse. Leave it unset unless the list
  becomes one city; putting the city in the query does the same job.

## 5. Work plan

### Phase 1 — Scale polish (only once the list outgrows a serial loop)
- Concurrency in the per-restaurant loop, or batched status checks if Places ever supports them.
- Per-restaurant cadence (e.g. news-check flagged restaurants more often).
- Move the lock and run state wholly into the database if a second host ever runs the scheduler.

## 6. Next steps

1. Set the provider-side caps (section 4) **before** the first full run. The list is now at real
   length, so the first scheduled run is the biggest single spend the app makes: one Places status
   call per row, plus a Claude news check on the rows that are due for one.
2. Run the scheduler against the real list. So far only Check-now has touched it; no scheduled run
   has happened. Record how long the serial loop takes and what it costs; that measurement decides
   whether Phase 1 is needed. Then watch the first genuine status transition end to end.
3. Set `HEALTHCHECK_URL` against a real monitor and confirm that stopping the scheduler alerts.
4. Deal with the seed leftovers in `not_added.txt` (names that didn't resolve to a place): retry
   each from the add form with a more specific query, or drop it.
