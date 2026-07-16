"""
Remove all contacts from a Constant Contact list that were NOT added on
the specified KEEP_DATES.

Strategy:
  1. Fetch contacts updated on/after the earliest keep date, then filter
     to only those whose updated_at date matches one of the KEEP_DATES
  2. Fetch ALL contacts from the list (the FULL set)
  3. Compute REMOVE set = FULL - KEEP
  4. Batch remove via /activities/remove_list_memberships

Requirements:
    pip install -r requirements.txt   # requests, python-dotenv

Configuration:
    Copy .env.example to .env and fill in your Constant Contact credentials
    and run settings. See README.md for details.

Usage:
    python cleanup_list.py
"""

import os
import time
import requests
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

# Load environment variables from a local .env file (never committed to git).
load_dotenv()


def _require_env(name: str) -> str:
    """Fetch a required environment variable or fail with a clear message."""
    value = os.environ.get(name)
    if not value:
        raise SystemExit(
            f"Missing required environment variable: {name}\n"
            f"Copy .env.example to .env and fill in your Constant Contact "
            f"credentials. See README.md for details."
        )
    return value


# --- Configuration -----------------------------------------------------------
# Secrets and account-specific IDs are loaded from the environment (.env file).
CONSTANT_CONTACT_API_KEY = _require_env("CONSTANT_CONTACT_API_KEY")
CONSTANT_CONTACT_ACCESS_TOKEN = _require_env("CONSTANT_CONTACT_ACCESS_TOKEN")
CONSTANT_CONTACT_REFRESH_TOKEN = _require_env("CONSTANT_CONTACT_REFRESH_TOKEN")
CONSTANT_CONTACT_CLIENT_SECRET = _require_env("CONSTANT_CONTACT_CLIENT_SECRET")
CONSTANT_CONTACT_REDIRECT_URI = os.environ.get(
    "CONSTANT_CONTACT_REDIRECT_URI", "https://localhost")
# Access-token expiry (Unix seconds). Optional: defaults to 0 so the script
# refreshes the token immediately on first use if not provided.
TOKEN_EXPIRY = int(os.environ.get("CONSTANT_CONTACT_TOKEN_EXPIRY", "0"))

# The single list to prune (account-specific ID).
TARGET_LIST_ID = _require_env("TARGET_LIST_ID")

# Dates to KEEP, as a comma-separated YYYY-MM-DD list in KEEP_DATES.
# e.g. KEEP_DATES="2026-07-16,2026-07-17"
KEEP_DATES = [d.strip() for d in _require_env("KEEP_DATES").split(",") if d.strip()]
# KEEP_DATES are interpreted in this timezone (Constant Contact returns
# updated_at in UTC, so we convert each contact's timestamp to local time
# before comparing the date). "America/Los_Angeles" auto-handles PDT/PST.
KEEP_TIMEZONE = ZoneInfo(os.environ.get("KEEP_TIMEZONE", "America/Los_Angeles"))

BASE_URL = "https://api.cc.email/v3"
TOKEN_URL = "https://authz.constantcontact.com/oauth2/default/v1/token"
RATE_LIMIT_PAUSE = 0.25
REMOVE_BATCH_SIZE = 500

# Retry/backoff for transient failures (gateway timeouts, rate limits, etc.)
MAX_RETRIES = 5
BACKOFF_BASE = 2.0        # seconds; delay = BACKOFF_BASE * (2 ** attempt)
BACKOFF_MAX = 60.0        # cap the per-retry delay
# HTTP status codes worth retrying (transient server-side / throttling)
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


# --- Token Management --------------------------------------------------------

def refresh_access_token() -> str:
    """
    Use the refresh token to get a new access token.
    Updates the global ACCESS_TOKEN and TOKEN_EXPIRY.
    """
    global CONSTANT_CONTACT_ACCESS_TOKEN, TOKEN_EXPIRY

    print("  Token expired or expiring soon. Refreshing...")
    resp = requests.post(
        TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": CONSTANT_CONTACT_REFRESH_TOKEN,
            "client_id": CONSTANT_CONTACT_API_KEY,
            "client_secret": CONSTANT_CONTACT_CLIENT_SECRET,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    resp.raise_for_status()
    data = resp.json()

    CONSTANT_CONTACT_ACCESS_TOKEN = data["access_token"]
    TOKEN_EXPIRY = int(time.time()) + data.get("expires_in", 86400)

    # Update the global headers with the new token
    HEADERS["Authorization"] = f"Bearer {CONSTANT_CONTACT_ACCESS_TOKEN}"

    print(f"  Token refreshed. New expiry: {datetime.fromtimestamp(TOKEN_EXPIRY).strftime('%Y-%m-%d %H:%M:%S')}")
    return CONSTANT_CONTACT_ACCESS_TOKEN


def ensure_valid_token():
    """Check if token is expired or expiring within 5 minutes. Refresh if needed."""
    buffer = 300  # 5 minute buffer
    if time.time() >= (TOKEN_EXPIRY - buffer):
        refresh_access_token()

# --- Helpers -----------------------------------------------------------------

HEADERS = {
    "Authorization": f"Bearer {CONSTANT_CONTACT_ACCESS_TOKEN}",
    "Content-Type": "application/json",
    "Accept": "application/json",
}


def to_local_date(ts: str) -> str:
    """
    Convert an ISO-8601 UTC timestamp from Constant Contact
    (e.g. '2026-06-24T15:30:00.000Z') to a YYYY-MM-DD date string in
    KEEP_TIMEZONE (America/Los_Angeles). Falls back to the raw UTC date
    if the timestamp can't be parsed.
    """
    if not ts:
        return ""
    # fromisoformat (pre-3.11) doesn't accept a trailing 'Z'
    iso = ts.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return ts[:10]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KEEP_TIMEZONE).strftime("%Y-%m-%d")


def fetch_contacts_from_list(list_id: str, updated_after: str = None,
                             keep_dates: list[str] = None) -> dict:
    """
    Paginate through contacts on a list.
    If updated_after is provided, only returns contacts modified on/after that date.
    If keep_dates is provided, further filters to only contacts whose updated_at
    date (YYYY-MM-DD) is in the keep_dates list.
    Returns a dict of {contact_id: email} for easy lookup.
    """
    contacts = {}
    skipped = 0
    url = f"{BASE_URL}/contacts"
    params = {
        "lists": list_id,
        "limit": 500,
        "include": "list_memberships",
    }
    if updated_after:
        params["updated_after"] = updated_after

    keep_dates_set = set(keep_dates) if keep_dates else None

    page = 1
    while url:
        ensure_valid_token()
        print(f"    Page {page} ... ({len(contacts)} contacts so far)")
        resp = requests.get(url, headers=HEADERS, params=params)
        resp.raise_for_status()
        data = resp.json()

        for c in data.get("contacts", []):
            cid = c.get("contact_id", "")
            email = c.get("email_address", {}).get("address", "")
            if cid:
                if keep_dates_set:
                    updated_at = c.get("updated_at", "")
                    # Convert the UTC timestamp to local (LA) date before matching
                    contact_date = to_local_date(updated_at)
                    if contact_date not in keep_dates_set:
                        skipped += 1
                        continue
                contacts[cid] = email

        next_link = data.get("_links", {}).get("next", {}).get("href")
        if next_link:
            url = f"https://api.cc.email{next_link}"
            params = {}
        else:
            url = None

        page += 1
        time.sleep(RATE_LIMIT_PAUSE)

    if keep_dates_set:
        print(f"    (Filtered by dates: {', '.join(sorted(keep_dates_set))} "
              f"[{KEEP_TIMEZONE.key}]; skipped {skipped} contacts outside those dates)")

    return contacts


def remove_contacts_from_list(contact_ids: list[str], list_id: str) -> str:
    """
    Remove a batch of contacts from a SINGLE list using the bulk activity endpoint.
    Max 500 contact_ids per call.

    IMPORTANT: This ONLY removes list membership. Contacts remain in your
    Constant Contact account and on all other lists they belong to.
    """
    url = f"{BASE_URL}/activities/remove_list_memberships"
    payload = {
        "source": {
            "contact_ids": contact_ids,
        },
        # ONLY the target list -- never pass multiple list IDs here
        "list_ids": [list_id],
    }

    # Safety: ensure we never accidentally pass more than one list
    assert len(payload["list_ids"]) == 1, "SAFETY: Must only target exactly one list"
    assert payload["list_ids"][0] == TARGET_LIST_ID, "SAFETY: List ID mismatch"

    last_exc = None
    for attempt in range(MAX_RETRIES + 1):
        ensure_valid_token()
        try:
            resp = requests.post(url, headers=HEADERS, json=payload, timeout=30)
            # Retry transient server-side / throttling responses
            if resp.status_code in RETRYABLE_STATUS and attempt < MAX_RETRIES:
                raise requests.exceptions.HTTPError(
                    f"{resp.status_code} retryable", response=resp)
            resp.raise_for_status()
            return resp.json().get("activity_id", "unknown")
        except (requests.exceptions.HTTPError,
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout) as exc:
            # Don't retry non-transient HTTP errors (e.g. 400/401/403)
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status is not None and status not in RETRYABLE_STATUS:
                raise
            last_exc = exc
            if attempt >= MAX_RETRIES:
                break
            delay = min(BACKOFF_BASE * (2 ** attempt), BACKOFF_MAX)
            print(f"    Transient error ({status or type(exc).__name__}); "
                  f"retry {attempt + 1}/{MAX_RETRIES} in {delay:.0f}s...")
            time.sleep(delay)

    # Exhausted all retries
    raise last_exc


def check_activity_status(activity_id: str) -> dict:
    """Poll an activity to check its status."""
    ensure_valid_token()
    url = f"{BASE_URL}/activities/{activity_id}"
    resp = requests.get(url, headers=HEADERS)
    resp.raise_for_status()
    return resp.json()


# --- Main --------------------------------------------------------------------

def main():
    start_time = datetime.now()
    print(f"Started at: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Target list: {TARGET_LIST_ID}")
    print(f"Keep dates:  {', '.join(KEEP_DATES)}")
    print()

    # Check token before we begin
    ensure_valid_token()
    print(f"  Token valid until: {datetime.fromtimestamp(TOKEN_EXPIRY).strftime('%Y-%m-%d %H:%M:%S')}")
    print()

    # -----------------------------------------------------------------
    # Step 1: Fetch contacts updated on the KEEP_DATES (the KEEP set)
    # -----------------------------------------------------------------
    earliest_date = min(KEEP_DATES)
    # Anchor the floor at LOCAL (LA) midnight of the earliest keep date,
    # converted to UTC, so the API window matches the local-day semantics.
    earliest_local_midnight = datetime.strptime(earliest_date, "%Y-%m-%d").replace(
        tzinfo=KEEP_TIMEZONE)
    updated_after = earliest_local_midnight.astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z")
    print("[1/4] Fetching contacts updated on {0} ({1}) (contacts to KEEP)...".format(
        ', '.join(KEEP_DATES), KEEP_TIMEZONE.key))
    print(f"      (UTC window floor: updated_after={updated_after})")
    keep_contacts = fetch_contacts_from_list(
        TARGET_LIST_ID,
        updated_after=updated_after,
        keep_dates=KEEP_DATES,
    )
    print(f"  Contacts to KEEP: {len(keep_contacts):,}")
    print()

    # -----------------------------------------------------------------
    # Step 2: Fetch ALL contacts from the list
    # -----------------------------------------------------------------
    print("[2/4] Fetching ALL contacts from the list...")
    all_contacts = fetch_contacts_from_list(TARGET_LIST_ID)
    print(f"  Total contacts on list: {len(all_contacts):,}")
    print()

    # -----------------------------------------------------------------
    # Step 3: Compute the REMOVE set
    # -----------------------------------------------------------------
    print("[3/4] Computing contacts to remove...")
    remove_ids = [cid for cid in all_contacts if cid not in keep_contacts]

    print(f"  Total on list:    {len(all_contacts):,}")
    print(f"  Keep ({', '.join(KEEP_DATES)}): {len(keep_contacts):,}")
    print(f"  Remove:           {len(remove_ids):,}")
    print()

    if not remove_ids:
        print("Nothing to remove. All contacts match the keep dates.")
        return

    # Show a few samples of what will be removed
    print("  Sample contacts to be REMOVED (first 5):")
    for cid in remove_ids[:5]:
        print(f"    {cid} - {all_contacts[cid]}")

    print()
    print("  Sample contacts to be KEPT (first 5):")
    for cid in list(keep_contacts.keys())[:5]:
        print(f"    {cid} - {keep_contacts[cid]}")

    # -----------------------------------------------------------------
    # Confirmation gate
    # -----------------------------------------------------------------
    print()
    print(f"  About to remove {len(remove_ids):,} contacts from list {TARGET_LIST_ID}")
    print(f"  and keep {len(keep_contacts):,} contacts.")
    answer = input("\n  Are you sure you want to proceed? [y/N]: ").strip().lower()
    if answer not in ("y", "yes"):
        print("\nAborted. No contacts were removed.")
        return

    # -----------------------------------------------------------------
    # Step 4: Batch remove contacts from the list
    # -----------------------------------------------------------------
    print(f"\n[4/4] Removing {len(remove_ids):,} contacts in batches of {REMOVE_BATCH_SIZE}...")
    activity_ids = []
    total_batches = (len(remove_ids) + REMOVE_BATCH_SIZE - 1) // REMOVE_BATCH_SIZE

    for i in range(0, len(remove_ids), REMOVE_BATCH_SIZE):
        batch = remove_ids[i:i + REMOVE_BATCH_SIZE]
        batch_num = (i // REMOVE_BATCH_SIZE) + 1
        print(f"  Batch {batch_num}/{total_batches}: removing {len(batch)} contacts...")

        activity_id = remove_contacts_from_list(batch, TARGET_LIST_ID)
        activity_ids.append(activity_id)
        time.sleep(RATE_LIMIT_PAUSE)

    # -----------------------------------------------------------------
    # Summary
    # -----------------------------------------------------------------
    elapsed = datetime.now() - start_time
    print(f"\n{'='*60}")
    print(f"COMPLETED in {elapsed}")
    print(f"{'='*60}")
    print(f"\n  Contacts removed from list: {len(remove_ids):,}")
    print(f"  Contacts kept on list:      {len(keep_contacts):,}")
    print(f"  Bulk activities submitted:  {len(activity_ids)}")
    print(f"\n  Activity IDs (first 10):")
    for aid in activity_ids[:10]:
        print(f"    {aid}")
    if len(activity_ids) > 10:
        print(f"    ... and {len(activity_ids) - 10} more")

    print(f"\n  Monitor in Constant Contact: Account > Activity Status")
    print(f"\n  NOTE: Contacts are removed from list {TARGET_LIST_ID} ONLY.")
    print(f"  They still exist in your account and on all other lists.")



if __name__ == "__main__":
    main()
