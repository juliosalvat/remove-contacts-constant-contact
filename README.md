# cleanup_list.py — Constant Contact List Cleanup

A one-shot maintenance script that **prunes a single Constant Contact list down to
only the contacts that were added/updated on specific dates**, removing everyone
else from that list.

> **Scope of removal:** Contacts are removed from the **target list only**. They
> remain in your Constant Contact account and stay on every other list they belong
> to. Nothing is deleted account-wide.

---

## What it does

Given a `TARGET_LIST_ID` and a set of `KEEP_DATES`, the script:

1. **Builds the KEEP set** — the contacts on the list whose `updated_at` falls on
   one of the keep dates (compared in local time, see [Timezones](#timezone-handling)).
2. **Builds the FULL set** — every contact currently on the list.
3. **Computes `REMOVE = FULL - KEEP`** — everyone on the list who isn't in the keep set.
4. **Removes them in bulk** via Constant Contact's async
   `remove_list_memberships` activity endpoint, in batches of 500.

A confirmation prompt sits between step 3 and step 4, showing the counts and a
sample of contacts to be removed vs. kept before anything is changed.

---

## Setup

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

Requires **Python 3.9+** (uses `zoneinfo` from the standard library).

### 2. Configure credentials

All secrets and account-specific settings are read from a **`.env`** file, which
is git-ignored and never committed. Copy the template and fill in your values:

```bash
cp .env.example .env
# then edit .env with your credentials
```

### 3. Run

```bash
python cleanup_list.py
```

The script is interactive — it prints the remove/keep counts and asks
`Are you sure you want to proceed? [y/N]` before making any changes. Answer
anything other than `y`/`yes` to abort safely.

---

## Required environment variables

These live in your `.env` file (see `.env.example` for a ready-to-copy template).

### Constant Contact credentials

| Variable | Required | Description |
|---|---|---|
| `CONSTANT_CONTACT_API_KEY` | Yes | Your app's **API key** (client ID), a UUID from the developer portal. |
| `CONSTANT_CONTACT_CLIENT_SECRET` | Yes | Your app's **client secret**. |
| `CONSTANT_CONTACT_ACCESS_TOKEN` | Yes | OAuth **access token** with `contact_data` scope. Auto-refreshed at runtime. |
| `CONSTANT_CONTACT_REFRESH_TOKEN` | Yes | OAuth **refresh token** (requires `offline_access` scope). Used to mint new access tokens. |
| `CONSTANT_CONTACT_REDIRECT_URI` | No | Redirect URI registered on your app. Default: `https://localhost`. |
| `CONSTANT_CONTACT_TOKEN_EXPIRY` | No | Unix timestamp (seconds) when the access token expires. Default: `0`, which forces a refresh on first run. |

### Run configuration

| Variable | Required | Description |
|---|---|---|
| `TARGET_LIST_ID` | Yes | The ID of the **single list** to prune. |
| `KEEP_DATES` | Yes | Comma-separated `YYYY-MM-DD` dates to keep, e.g. `2026-07-16,2026-07-17`. Contacts updated on these dates stay; everyone else on the list is removed. |
| `KEEP_TIMEZONE` | No | IANA timezone the keep dates are interpreted in. Default: `America/Los_Angeles`. |

If a required variable is missing, the script exits immediately with a message
telling you which one to set.

### Where to get the credentials

1. Create an application in the
   [Constant Contact Developer Portal](https://app.constantcontact.com/pages/dma/portal/)
   to obtain your **API key** and **client secret**.
2. Complete the OAuth2 authorization-code flow (scopes `contact_data` and
   `offline_access`) to obtain an **access token** and **refresh token**. See
   Constant Contact's [OAuth2 guide](https://developer.constantcontact.com/api_guide/server_flow.html).
3. Find your **list ID** via the [Contact Lists API](https://developer.constantcontact.com/api_guide/lists_create.html)
   or the Constant Contact UI.

---

## How it works (step by step)

### 1. Token management
- `ensure_valid_token()` runs before every API call. If the access token is
  expired or within 5 minutes of expiring, `refresh_access_token()` swaps in a
  new one using the refresh token — so long runs never fail on auth.

### 2. Fetching the KEEP set — `fetch_contacts_from_list(..., keep_dates=...)`
- Queries the list with `updated_after` anchored to **local midnight of the
  earliest keep date** (converted to UTC), so the API window matches local-day
  semantics.
- Paginates 500 at a time, then keeps only contacts whose `updated_at`
  (converted to `KEEP_TIMEZONE`) lands on one of `KEEP_DATES`.

### 3. Fetching the FULL set
- Same function, no date filter — paginates the entire list into a
  `{contact_id: email}` dict.

### 4. Computing the remove set
- Simple set difference: `[cid for cid in all_contacts if cid not in keep_contacts]`.
- Prints totals and 5 sample rows for both KEEP and REMOVE, then the
  confirmation gate.

### 5. Bulk removal — `remove_contacts_from_list()`
- Posts each batch of up to 500 IDs to `/activities/remove_list_memberships`.
- Two safety asserts guarantee **exactly one** list is targeted and that it
  matches `TARGET_LIST_ID` — the script can never strip contacts from multiple
  lists by accident.
- Removals are **asynchronous**: the endpoint returns an `activity_id` and
  Constant Contact processes the removal server-side. Monitor progress under
  **Account -> Activity Status**.

---

## Timezone handling

Constant Contact returns `updated_at` in **UTC**. Since "kept on July 16" should
mean the local calendar day, the script:

- Converts each contact's UTC timestamp to `KEEP_TIMEZONE` before comparing dates
  (`to_local_date()`).
- Anchors the `updated_after` API floor at local midnight of the earliest keep
  date, converted back to UTC.

`America/Los_Angeles` automatically handles PST/PDT.

---

## Retry and backoff

Bulk removal calls are wrapped in exponential-backoff retry logic so a transient
server hiccup doesn't abort a long run:

- **Retries on:** HTTP `429, 500, 502, 503, 504` and network errors
  (connection drops, timeouts).
- **Backoff:** `2s -> 4s -> 8s -> 16s -> 32s` (capped at 60s), up to `MAX_RETRIES` (5)
  attempts per batch.
- **Request timeout:** 30s per call, so a hung connection fails fast.
- **Non-transient errors** (`400/401/403`, etc.) raise immediately — retrying
  those is pointless.

Because the script **recomputes the remove set from scratch on every run** and
removal is idempotent, a safe recovery from any failure is simply to **re-run it** —
already-removed contacts naturally fall out of the new remove set.

---

## Tunable constants

These live near the top of `cleanup_list.py` and are not secret:

| Constant | Default | Purpose |
|---|---|---|
| `REMOVE_BATCH_SIZE` | `500` | Contacts per removal call. **500 is the API maximum** — do not raise it. |
| `RATE_LIMIT_PAUSE` | `0.25` | Seconds to pause between API calls. |
| `MAX_RETRIES` | `5` | Retry attempts per batch on transient failure. |
| `BACKOFF_BASE` / `BACKOFF_MAX` | `2.0` / `60.0` | Backoff growth and per-retry cap (seconds). |
| `RETRYABLE_STATUS` | `{429,500,502,503,504}` | HTTP status codes considered transient. |

---

## Safety features

- Interactive confirmation gate with pre-change counts and samples.
- Dual asserts enforcing a single, correct target list.
- List-membership removal only — no account-wide deletion.
- Idempotent and self-recomputing — re-running is always safe.
- Retry/backoff on transient failures.
- All credentials loaded from a git-ignored `.env` file — nothing sensitive in
  the source.

---

## Files

| File | Purpose |
|---|---|
| `cleanup_list.py` | The script. |
| `.env.example` | Template of required environment variables (safe to commit). |
| `.env` | Your real credentials (git-ignored, never committed). |
| `requirements.txt` | Python dependencies. |
| `.gitignore` | Ensures `.env`, caches, and OS cruft stay out of git. |
