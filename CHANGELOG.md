# Changelog

## 1.1.6

**No default changed.** The multipart signing switch is still off unless you set it; the threshold (8,192 bytes of payment JSON), the header path, the table of answers and the one-payment rule are as in 1.1.5. Records left in `~/.x402/pending/` by 1.1.5 are read by 1.1.6 unchanged. Installed plugin copies update from the manifest's `version`: `/plugin marketplace update calgooon-x402`, then `/plugin update x402@calgooon-x402`.

- **The multipart signing switch has three states**, named in one place (`lib/headers.py`, and the README's "Large payments"): `off`, the default, signs a multipart content type as its media type alone; `on` signs it whole, boundary included, as the reference does; `auto` signs the media type alone and, if the door answers that multipart request with an unsigned 401, presents the same payment once more signed whole, then stops. `X402_SIGN_MULTIPART_BOUNDARY=1` and `--sign-multipart-whole` work exactly as in 1.1.5 (they mean `on`).
- **One fallback, under `auto` only.** The second try carries the same payment bytes, the same body and the same derivation prefix and suffix, with a new signature (and a fresh sign-in if the door asks for one). The wallet is never asked for a second payment. A signed 401, and any 401 to a payment sent in the header, is not a trigger.
- **Any 401 to a multipart payment names the remedy**, signed or not, under every state: the switch, and `retry-payment --sign-multipart off|on|auto`, which presents the same payment in the form you name while the quote window is open.
- **The record says how the payment travelled.** Every record (from the moment the transport is chosen) and every closed record keep `transport` (`header` or `multipart`), `payment_json_bytes`, `transaction_bytes`, `request_body_bytes`, `signing_form` (`media-type` or `whole`, multipart only) and `signing_fallback_used`. The `payment` member of `pay`'s output carries the same.
- **The multipart body as the reference builds it.** The boundary is `----BsvPayment` and 16 random bytes in hex (32 characters), drawn again if it occurs in the payment or the body; the parts, their order and their headers equal ts-stack's `buildMultipartPayment` byte for byte (pinned by `tests/multipart_vectors.json`). An empty request body now travels as an empty `body` part, as the reference sends it.
- **To turn `auto` on:** `export X402_SIGN_MULTIPART_BOUNDARY=auto`. A future release will sign whole by default once the public x402agency.com agents read both forms.
- **Checks:** `tests/test_multipart_forms.py` runs each state against a door that reads only the media-type form, one that reads only the whole form and one that reads both, counting one `createAction` in every run; a request's signed preimage is pinned against 1.1.5's. `scripts/reference-check/` adds `auto` against the reference's middleware and compares the reference's own multipart body with the helper's.

## 1.1.5

**Migration: update.** A copy older than 1.1.3 (1.1.2 included) should be updated before it is used for a payment. Installed plugin copies update from the manifest's `version`: `/plugin marketplace update calgooon-x402`, then `/plugin update x402@calgooon-x402`. Records left in `~/.x402/pending/` by 1.1.3 or 1.1.4 are read by 1.1.5 unchanged.

- **One payment per request, recorded first.** Before the wallet's `createAction` is called, the helper writes the request's id, the server and its key, the derivation prefix and suffix, the satoshis and the payee script to `~/.x402/pending/<id>.json`. When the wallet answers, the transaction joins the record (renamed `<txid>.json`; only a 64-hex txid names a file). If the record cannot be written, no payment is made.
- **A lost wallet answer is never paid again, and never called "no payment".** The helper asks the wallet (`listActions`, matched by the payee script compared lowercased; the newest 50 read from both ends of the list, since BRC-100 promises no order; no label, since MetaNet Client asks permission per label) what it did, and records the txid and status, "not found yet", or that the wallet could not be asked. A wallet that never answered may still be completing the payment (an approval prompt): the helper says it was not found YET, not to pay again, to approve or reject in the wallet, then run `retry-payment`, which only asks again and reaches back over every action since the first lookup. "It made no payment" is said only for a refusal the wallet answered and confirms (`wallet-refused`). A `found` record is never downgraded.
- **The quote window bounds when a send starts.** A paid send waits 900 seconds for its answer (`X402_PAID_TIMEOUT`); a send that started inside the five-minute window and got no answer is presented once more after its timeout, even after the window closed (issue #7). A door's own answer reaches the caller as that answer, whenever it arrives, never relabelled as an expired quote. A window that closes with no final answer keeps the record as `window-closed`, naming the door's last answer, saying whether the payment was ever sent, and naming any `prediction_id`, `job_id`, `poll_url` or `owed_url` a signed answer (a journal 202) gave.
- **The answer table** (`PAID_ANSWERS` in `lib/payment.py`, the same table in the README) under both the x402agency.com doors' codes and the reference middleware's: 408, 429 and any signed `retryable: true` present the same payment again after `Retry-After` (seconds or an HTTP date), as a signed 503 `ERR_PAYMENT_UNAVAILABLE` or `ERR_HEADER_SERVICE_UNAVAILABLE` does; a signed 202 is bounded by the window, not by three tries; a 409 KEEPS the record (`replayed-unconfirmed`) and, after a lost answer, says plainly that the door took the first send and you have paid; an `ERR_QUOTE_EXPIRED` means the door took nothing only on a payment's first send: to a payment presented before (`expired-after-send`) it says the door may already have taken it, since most doors check the quote before the payment, never suggests paying again, and names the door's status or owed route if one was given, else the operator; 400s under either name and 413 stop with the record kept and the door's code named. A paid send never follows a redirect: a 3xx stops and names its target.
- **`retry-payment`** presents any record holding a transaction while its quote window is open, and refuses after it; it signs a multipart payment as the `X402_SIGN_MULTIPART_BOUNDARY` switch says at retry time (or whole with `--sign-multipart-whole`), and a 401 to a multipart send names the switch. `pay` lists, before it pays, each record `retry-payment` can still act on (no transaction yet, or `presenting` inside its window) with its command; a record past its window is not listed again.
- **A served payment's record is closed, not deleted**: moved to `~/.x402/closed/` without the request body, the caller's headers or the payment transaction (the txid, prefix, suffix, satoshis, URL, state and times stay), kept 30 days, then pruned. `~/.x402` and its folders are 0700, records and session files 0600; a write error names the record's path and never prints the record.
- **Refunds.** `auth` imports a refund carried in any signed body, as `pay` does, so a `/status` poll with either command takes a deferred refund (issue #8). A served refund the wallet does not accept is saved to a record with an `import-refund` command, and the command exits non-zero. `pay` and `retry-payment` print the payment's state and any refund.
- **A paid GET or HEAD** carries its payment in the header, never a multipart body, or is refused before the wallet is called. An upload refused after its payment names the record and `retry-payment`, never a new payment.
- **SKILL.md** no longer says no agent advertises multipart; every x402agency.com agent does (issue #1). Its test-server section now names the offline suite and the local reference check instead of a hosted test server.
- **Multipart signing switch** `X402_SIGN_MULTIPART_BOUNDARY`, off: on, a `multipart/form-data` content type is signed whole, boundary included, as the reference signs it. Off until the x402agency.com doors read both forms. The wire bytes are unchanged.
- **Handshake session nonce is 48 bytes** (the reference's auth middleware refuses an `initialNonce` of any other length; the x402agency.com doors accept any).
- **Any other 4xx to a presented payment stops**, signed or not, with the record kept and the door's code and description named (a 422 work-bound decline is the same result as a 400).
- **No label on the wallet action**: MetaNet Client asks permission for each new label. A lost answer is matched by the payment's payee script.
- **Checks:** `tests/test_one_payment.py` counts `createAction` for every answer, header and multipart, including answers that arrive after the clock has moved inside a send; `tests/test_review_folds.py` holds one test per fold; `scripts/reference-check/` runs the helper against the reference's own auth and payment middleware.

## 1.1.4

Honour Retry-After on signed 503 payment-unavailable or retryable responses, reusing the identical payment; separate six-attempt bound; waits capped at the quote window.

## 1.1.3

Retry identical payments after lost responses without paying twice; save pending requests by txid; `retry-payment` and `import-refund`.

## 1.1.2

Documentation of the MetaNet Client and headless wallet paths; generated service table.

## 1.1.1

Sessions keyed by (server URL, client identity key); `X402_WALLET_URL`.
