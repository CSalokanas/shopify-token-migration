# shopify-token-migration

Safely move a public Shopify app's installs from **non-expiring offline access tokens** to **expiring tokens** (access token + refresh token) before Shopify's deadlines:

| Date | What happens to apps still using non-expiring offline tokens |
|---|---|
| **1 Jan 2027** | Delisted from the Shopify App Store, new installs blocked |
| **15 Jan 2027** | Merchants see warnings in their admin |
| **1 Apr 2027** | Admin API calls with those tokens fail with HTTP 403 |

Source: [Shopify changelog](https://shopify.dev/changelog/migrate-to-expiring-offline-access-tokens-before-january-2027), [migration guide](https://shopify.dev/docs/apps/build/authentication-authorization/migrate-to-expiring-offline-access-tokens). Custom apps and merchant-created apps are not affected.

This tool implements Shopify's **Option 2** (exchange every stored token at once, no merchant action, no reinstall). Python 3.9+, standard library only, no install step.

## Why a tool instead of a 20-line loop

A successful exchange **permanently invalidates the old token**. If your loop crashes after Shopify answered but before you saved the new pair, that store is cut off. This tool:

- backs up the legacy tokens before sending anything (Shopify lets you re-run an exchange with the old token for **7 days** to get the same pair back);
- writes each result to an append-only log, flushed to disk, before moving on;
- never exchanges a store twice, so it is safe to re-run after any failure;
- retries network errors, 429 and 5xx with the same token, as Shopify recommends;
- processes stores one at a time, in batches, with a dry run and a typed confirmation;
- optionally checks every new token with a read-only GraphQL call (`--verify`).

## Steps

**1. Make new tokens expiring first.** Otherwise new installs keep getting legacy tokens.
Apps on Shopify's Remix / React Router template: in `shopify.server.ts`, inside `shopifyApp({...})`, add
```ts
future: { expiringOfflineAccessTokens: true },
```
then deploy (`shopify app deploy` plus your normal hosting deploy). Other stacks: add `expiring=1` to your token requests and store the `refresh_token`. Your app must also **refresh** tokens (they last 1 hour; refresh tokens 90 days). The template does this for you.

**2. Export your stored offline tokens** to `tokens.json`:
```json
[{"shop": "example.myshopify.com", "accessToken": "shpat_..."}]
```
Template apps keep them in the Prisma `Session` table (rows with `isOnline = false`). Example for SQLite:
```bash
sqlite3 -json prisma/dev.sqlite "select shop, accessToken from Session where isOnline = 0;" > tokens.json
```
Check your own schema; column names can differ.

**3. Dry run**, then migrate one test store, then the rest:
```bash
export SHOPIFY_CLIENT_ID=...  SHOPIFY_CLIENT_SECRET=...
python migrate.py tokens.json --dry-run
python migrate.py tokens.json --limit 1 --verify
python migrate.py tokens.json --verify
```

**4. Write the new pairs back** from `migrated-tokens.json` into your session storage (access token, refresh token, both expiry times), **before your app's next API call for that store**. For the template, that means updating `accessToken`, `expires`, and the refresh-token fields of the offline `Session` row. Simplest: stop background jobs during steps 3-4.

**5. Confirm** in the Dev Dashboard: *Logs*, filter Token type = "Offline, non-expiring" for GraphQL and REST requests. Nothing new should appear. The warning there looks back 14 days, so old entries fade out.

## Result statuses

| Status | Meaning | What to do |
|---|---|---|
| `migrated` | New pair saved | Write it back (step 4) |
| `needs_reauth` | `invalid_subject_token`: token already exchanged >7 days ago, revoked, or not a legacy offline token | Store gets a new token next time the merchant opens the app (token exchange) |
| `unauthorized` | 401: wrong client ID/secret, or app uninstalled | Check credentials; drop uninstalled shops |
| `store_frozen` | 402: store frozen | Retry later |
| `transient_failed` | Network/429/5xx after all retries | Just re-run |

## Files it creates (contain live secrets: never commit)

`backups/input-*.json` (legacy tokens, keep 7+ days), `migration-log.jsonl`, `migrated-tokens.json`.

## Test

```bash
python test_migrate.py
```
Runs the tool end to end against a local fake Shopify endpoint (success, retry after 503, invalid token, frozen store, wrong secret, re-run safety).

**Verified against real Shopify (2 Dec 2026, API 2026-10, development store):** a legacy non-expiring offline token was exchanged in under 1 second; the new token passed the GraphQL check; the old token was rejected with HTTP 401 right after; the refresh token returned a fresh pair (`expires_in` 3599, refresh 90 days) that also worked; a second run correctly skipped the already-migrated store.

## Need it done for you?

If your app was built by someone who is no longer around, I do fixed-price migrations: migration, write-back, refresh handling and verification, with a rollback plan. **[Pricing and free check](https://csalokanas.github.io/shopify-token-migration/)**

## License

MIT. No warranty: test on a development store first.
