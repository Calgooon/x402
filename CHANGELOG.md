# Changelog

## 1.1.5

**Migration: update.** A copy older than 1.1.3 (1.1.2 included) should be updated before it is used for a payment. Installed plugin copies update from the manifest's `version`: `/plugin marketplace update calgooon-x402`, then `/plugin update x402@calgooon-x402`. Records left in `~/.x402/pending/` by 1.1.3 or 1.1.4 are read by 1.1.5 unchanged.

- **One payment per request, recorded first.** Before the wallet's `createAction` is called, the helper writes the request's id, the server and its key, the derivation prefix and suffix, the satoshis and the payee script to `~/.x402/pending/<id>.json`. When the wallet answers, the transaction joins the record (renamed `<txid>.json`). If the record cannot be written, no payment is made.
- **A lost wallet answer is never paid again.** The helper asks the wallet (`listActions` over its newest actions, matched by the payee script; no label, since MetaNet Client asks permission per label) what it did, records the txid and status (or that the wallet has none, or could not be asked) and stops with the record's path. `retry-payment` on that record only asks again. A refusal the wallet confirms closes the record as `wallet-refused`.
- **The answer table** (`PAID_ANSWERS` in `lib/payment.py`, the same table in the README) under both the fleet's codes and the reference middleware's: a 409 KEEPS the record (`replayed-unconfirmed`), with the txid, prefix and suffix an operator needs; a signed 503 `ERR_HEADER_SERVICE_UNAVAILABLE` now re-presents the same payment, as `ERR_PAYMENT_UNAVAILABLE` and `retryable: true` already did; 400s under either name (`ERR_PAYMENT_INVALID`, `ERR_INVALID_PAYMENT`, `ERR_INVALID_DERIVATION_PREFIX`, `ERR_MALFORMED_PAYMENT`, `ERR_PAYMENT_FAILED`) and 413 stop with the record kept and the txid named.
- **A served payment's record is closed, not deleted**: moved to `~/.x402/closed/` and kept 30 days, then pruned.
- **Paid sends wait 900 seconds** for their answer (`X402_PAID_TIMEOUT`); a timeout re-presents the same payment (issue #7).
- **`auth` imports a refund** carried in any signed body, as `pay` does, so a `/status` poll with either command takes a deferred refund (issue #8).
- **SKILL.md** no longer says no agent advertises multipart; every x402agency.com agent does (issue #1).
- **Multipart signing switch** `X402_SIGN_MULTIPART_BOUNDARY`, off: on, a `multipart/form-data` content type is signed whole, boundary included, as the reference signs it. Off until the doors in production read both forms. The wire bytes are unchanged.
- **Handshake session nonce is 48 bytes** (the reference's auth middleware refuses an `initialNonce` of any other length; the fleet's doors accept any). Witnessed against a production door.
- **Any 4xx to a presented payment stops**, signed or not, with the record kept and the door's code and description named (a 422 work-bound decline is the same result as a 400).
- **No label on the wallet action**: MetaNet Client asks permission for each new label. A lost answer is matched by the payment's payee script.
- **Checks:** `tests/test_one_payment.py` counts `createAction` for every answer, header and multipart; `scripts/reference-check/` runs the helper against the reference's own auth and payment middleware.

## 1.1.4

Honour Retry-After on signed 503 payment-unavailable or retryable responses, reusing the identical payment; separate six-attempt bound; waits capped at the quote window.

## 1.1.3

Retry identical payments after lost responses without paying twice; save pending requests by txid; `retry-payment` and `import-refund`.

## 1.1.2

Documentation of the MetaNet Client and headless wallet paths; generated service table.

## 1.1.1

Sessions keyed by (server URL, client identity key); `X402_WALLET_URL`.
