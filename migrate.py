#!/usr/bin/env python3
"""
Shopify offline-token migration: exchange non-expiring offline access tokens
for expiring ones (access token + refresh token), safely and resumably.

Implements "Option 2: migrate all installations at once" from
https://shopify.dev/docs/apps/build/authentication-authorization/migrate-to-expiring-offline-access-tokens

Safety model
- A successful exchange PERMANENTLY invalidates the old token. So:
  * the input file is backed up before anything is sent;
  * every result (including the new token pair) is appended to a log *before*
    moving on, so a crash never loses a pair;
  * a shop already marked "migrated" in the log is never exchanged again;
  * a request whose response was lost is retried with the same old token,
    which Shopify answers with the same pair for up to 7 days.
- Stores are processed one at a time (no concurrent exchange for one store).
- --dry-run checks the input and prints the plan without calling Shopify.

Standard library only. Python 3.9+.

Input: JSON list of {"shop": "x.myshopify.com", "accessToken": "shpat_..."}
Env:   SHOPIFY_CLIENT_ID, SHOPIFY_CLIENT_SECRET
"""
import argparse
import datetime as dt
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
OFFLINE_TOKEN = "urn:shopify:params:oauth:token-type:offline-access-token"
SHOP_RE = re.compile(r"^[a-z0-9][a-z0-9-]*\.myshopify\.com$")
TRANSIENT = {429, 500, 502, 503, 504}


def now():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.replace(microsecond=0).isoformat()


def load_input(path):
    with open(path, encoding="utf-8") as f:
        rows = json.load(f)
    if not isinstance(rows, list):
        raise SystemExit("Input must be a JSON list of {shop, accessToken}.")
    seen, problems, good = set(), [], []
    for i, r in enumerate(rows):
        shop = str(r.get("shop", "")).strip().lower()
        tok = str(r.get("accessToken", "")).strip()
        if not SHOP_RE.match(shop):
            problems.append(f"row {i}: bad shop domain {shop!r}")
        elif not tok:
            problems.append(f"row {i}: {shop} has no accessToken")
        elif shop in seen:
            problems.append(f"row {i}: duplicate shop {shop}")
        else:
            seen.add(shop)
            good.append({"shop": shop, "accessToken": tok})
    return good, problems


def load_log(path):
    """Latest record per shop."""
    state = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    rec = json.loads(line)
                    state[rec["shop"]] = rec
    return state


def append_log(path, rec):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
        f.flush()
        os.fsync(f.fileno())


def post_form(url, data, timeout):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            payload = {"raw": raw.decode(errors="replace")[:500]}
        return e.code, payload


def exchange(base, shop, old_token, cid, secret, timeout, retries):
    """Return (status, payload). Retries network errors, 429 and 5xx with the
    same subject token (safe: Shopify returns the same pair for 7 days)."""
    url = f"{base(shop)}/admin/oauth/access_token"
    data = {
        "grant_type": TOKEN_EXCHANGE,
        "client_id": cid,
        "client_secret": secret,
        "subject_token": old_token,
        "subject_token_type": OFFLINE_TOKEN,
        "requested_token_type": OFFLINE_TOKEN,
        "expiring": "1",
    }
    delay = 2
    for attempt in range(retries + 1):
        try:
            status, payload = post_form(url, data, timeout)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            status, payload = 0, {"error": "network", "detail": str(e)}
        if status not in TRANSIENT and status != 0:
            return status, payload
        if attempt < retries:
            time.sleep(delay)
            delay = min(delay * 2, 60)
    return status, payload


def verify(base, shop, token, api_version, timeout):
    url = f"{base(shop)}/admin/api/{api_version}/graphql.json"
    req = urllib.request.Request(
        url, data=json.dumps({"query": "{ shop { name } }"}).encode(),
        method="POST",
        headers={"Content-Type": "application/json",
                 "X-Shopify-Access-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = json.loads(r.read() or b"{}")
            return r.status == 200 and "errors" not in body
    except Exception:
        return False


def classify(status, payload):
    err = payload.get("error") if isinstance(payload, dict) else None
    if status == 200 and payload.get("access_token") and payload.get("refresh_token"):
        return "migrated"
    if err == "invalid_subject_token":
        # Already exchanged >7 days ago, revoked, or not a legacy offline token.
        return "needs_reauth"
    if status == 401:
        return "unauthorized"          # wrong client creds or app uninstalled
    if status == 402:
        return "store_frozen"
    if status in TRANSIENT or status == 0:
        return "transient_failed"      # safe to re-run later
    return "failed"


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", help="JSON file: [{shop, accessToken}, ...]")
    ap.add_argument("--log", default="migration-log.jsonl")
    ap.add_argument("--out", default="migrated-tokens.json",
                    help="Final shop -> new token pair map for writing back to your DB")
    ap.add_argument("--batch-size", type=int, default=10)
    ap.add_argument("--pause", type=float, default=5.0, help="Seconds between batches")
    ap.add_argument("--limit", type=int, default=0, help="Only migrate the first N pending shops (0 = all)")
    ap.add_argument("--retries", type=int, default=4)
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--verify", action="store_true", help="Test each new token with a read-only GraphQL call")
    ap.add_argument("--api-version", default="2026-10")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--yes", action="store_true", help="Skip the confirmation prompt")
    ap.add_argument("--base-url", default=os.environ.get("SHOPIFY_BASE_URL", ""),
                    help=argparse.SUPPRESS)  # testing only: http://127.0.0.1:PORT
    a = ap.parse_args()

    base = (lambda shop: a.base_url.rstrip("/")) if a.base_url else (lambda shop: f"https://{shop}")

    rows, problems = load_input(a.input)
    for p in problems:
        print("INPUT PROBLEM:", p, file=sys.stderr)
    state = load_log(a.log)
    done = {s for s, r in state.items() if r["status"] == "migrated"}
    pending = [r for r in rows if r["shop"] not in done]
    if a.limit:
        pending = pending[:a.limit]

    print(f"{len(rows)} valid shops, {len(done)} already migrated, "
          f"{len(pending)} to process, {len(problems)} input problems.")
    if a.dry_run or not pending:
        print("Dry run: nothing sent." if a.dry_run else "Nothing to do.")
        write_out(a.out, a.log)
        return 0 if not problems else 1

    cid = os.environ.get("SHOPIFY_CLIENT_ID")
    secret = os.environ.get("SHOPIFY_CLIENT_SECRET")
    if not cid or not secret:
        raise SystemExit("Set SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET.")

    if not a.yes:
        print("\nWARNING: a successful exchange permanently invalidates each old token.")
        print("Your app must read the new tokens (see --out) before its next API call.")
        if input("Type MIGRATE to continue: ").strip() != "MIGRATE":
            print("Aborted.")
            return 1

    os.makedirs("backups", exist_ok=True)
    backup = os.path.join("backups", f"input-{now().strftime('%Y%m%dT%H%M%SZ')}.json")
    shutil.copy2(a.input, backup)
    print(f"Backup of legacy tokens: {backup} (keep it 7+ days: needed for recovery)")

    counts = {}
    for i, row in enumerate(pending):
        if i and i % a.batch_size == 0:
            time.sleep(a.pause)
        t0 = now()
        status, payload = exchange(base, row["shop"], row["accessToken"],
                                   cid, secret, a.timeout, a.retries)
        result = classify(status, payload)
        rec = {"shop": row["shop"], "status": result, "http": status, "at": iso(t0)}
        if result == "migrated":
            rec.update({
                "access_token": payload["access_token"],
                "refresh_token": payload["refresh_token"],
                "expires_at": iso(t0 + dt.timedelta(seconds=int(payload.get("expires_in", 3600)))),
                "refresh_token_expires_at": iso(t0 + dt.timedelta(
                    seconds=int(payload.get("refresh_token_expires_in", 7776000)))),
                "scope": payload.get("scope"),
                "recovery_until": iso(t0 + dt.timedelta(days=7)),
            })
        else:
            rec["error"] = payload
        append_log(a.log, rec)  # persisted before anything else happens
        if result == "migrated" and a.verify:
            ok = verify(base, row["shop"], rec["access_token"], a.api_version, a.timeout)
            append_log(a.log, {**rec, "verified": ok})
        counts[result] = counts.get(result, 0) + 1
        print(f"[{i+1}/{len(pending)}] {row['shop']}: {result} (HTTP {status})")

    write_out(a.out, a.log)
    print("\nSummary:", json.dumps(counts))
    print(f"New token pairs: {a.out}  |  Full log: {a.log}")
    print("Both files contain live secrets: restrict access, never commit them.")
    return 0 if set(counts) <= {"migrated"} else 2


def write_out(out_path, log_path):
    state = load_log(log_path)
    migrated = {s: {k: r[k] for k in ("access_token", "refresh_token", "expires_at",
                                      "refresh_token_expires_at", "scope")}
                for s, r in state.items() if r["status"] == "migrated"}
    if migrated:
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(migrated, f, indent=2)


if __name__ == "__main__":
    sys.exit(main())
