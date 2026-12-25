# Utilities — BRC-31 Authentication & BRC-29 Payment Client Library
> Python client library implementing BRC-31 mutual authentication and BRC-29 micropayments over HTTP, backed by MetaNet Client wallet.

## Overview

This library provides the complete client-side implementation for BSV-authenticated and paid HTTP requests. It handles:

- **BRC-31 mutual authentication**: Handshake, session management, request signing, and BRC-104 header construction
- **BRC-29 micropayments**: Parsing 402 responses, deriving payment keys, building P2PKH transactions, and auto-retrying with payment
- **Binary serialization**: Wire-compatible request/response serialization matching the TS SDK and Rust server implementations
- **MetaNet Client integration**: Wallet operations (identity keys, key derivation, signatures, transaction creation) via the local HTTP API

All cryptographic operations are delegated to the wallet at `X402_WALLET_URL` (default MetaNet Client, localhost:3321). The library uses the `requests` HTTP library for both wallet calls and server requests.

## Files

| File | Purpose |
|------|---------|
| `__init__.py` | Package marker; no public exports |
| `auth_request.py` | Main entry point for BRC-31 authenticated requests |
| `handshake.py` | BRC-31 initialRequest/initialResponse handshake flow |
| `headers.py` | BRC-104 header filtering, auth header construction, handshake body building |
| `metanet.py` | HTTP wrapper for MetaNet Client wallet API (localhost:3321) |
| `nonce.py` | Nonce and request ID generation (32-byte random, base64 encoding) |
| `payment.py` | BRC-29 payment construction and 402 auto-retry flow |
| `payment_status.py` | After a paid call with no signed final answer, at a door whose manifest names `capabilities.paymentStatus`: asks `GET /payments/{txid}` and acts on it (`STATUS_ANSWERS`, the table; `BOUNDS`, every ask-again bound; `door_link`, the one check of a link a door names; `receipt`, the one shape of `refund`). `settle` returns the paid answer, raises a stop, or returns None for 1.1.8's stop. `give_again` asks the same route once for a record closed as delivered (`retry_payment` on it, through `RecordClosed`): the kept answer (`_kept_answer`: the member's own text, cut from the signed answer by `_member`) or a job's link, or one line; it writes no record |
| `upload.py` | `do_upload` (pay `/upload`, PUT the file, derive the public URL) and `retry_upload` (send a paid upload's file again from its record, or give a stored file's result; never pays, calls no wallet). The place a paid answer names is `payment.upload_slot`, kept in the record's `upload` by `_in_hand`, the one step of every path on which that answer comes into hand: on disk, with a refund the wallet has not taken in, before any wallet call or request that follows (`tests/test_answer_on_disk.py` ends a run at each of them); `slot_of` says whether it lives, its file is stored and the result not given, it has expired (`_slot_until`: the earlier of the address's end and the hosting's) or was never named, and `earlier_answer` reads it; an expired place's file is found only by its own bytes (`_serves`), in one look of at most `ASK_TIMEOUT`; of storage's error only its code and message are said (`_storage_said`); a record that cannot be closed stays in `pending/` (`_close_record`); every stop after the payment is `_stop`'s, every result `_result`'s; an entry point calls `given(result)` once it has written it |
| `action.py` | `execute-action`: `execute(action, again)` writes the action's record (`action-<sha256 of what the wallet is asked, in one form: _canonical>.json`, in `pending/` then `closed/`, by `payment`'s own save, close and lock), asks the wallet once with `ACTION_WAIT`, and returns the result or raises `ActionStop` with what is known. An error closes the record as not sent only when it is a refusal (`MetaNetClientError.refused`, the one test for an action and a payment: answered, not `stands`, not `failed`) and `_is_listed`, through `payment._read_deep`, finds the action nowhere in the wallet's list; `txids` in the record are all the wallet named, in order, and a record with no `txid` of its own holds those of earlier requests only (`_named`); `said(record)` is what a record knows. Its states are `payment.ACTION_STATES`, its words forms of `MONEY_CLAUSES` |
| `channels.py` | The two output channels (`data`: stdout, `say`: stderr, one line a message), the log installer, and `fmt`: every message is a literal template and its values; a number or an `own(...)` value (one the helper made) is written as it is, every other string quoted (`_quoted`). Strings read from outside stay plain `str` |
| `beef.py` | BEEF V1/V2/Atomic reader; checks a found payment's transaction and cuts its Atomic BEEF; the public source |
| `serialize.py` | Binary serialization/deserialization of BRC-31 request/response payloads |
| `session.py` | Session persistence to disk (`~/.local/share/brc31-sessions/`) |

## Key Functions

### authenticated_request (auth_request.py)

```python
def authenticated_request(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: bytes | str | None = None,
    session: Session | None = None,
) -> requests.Response
```
- **Purpose:** Make a fully signed BRC-31 authenticated HTTP request. This is the Python equivalent of `AuthFetch.fetch()` from the TS SDK.
- **Flow:** Parse URL → get/create session → normalize body (compact JSON) → generate nonce + request ID → filter signable headers → serialize to binary → sign via wallet → attach BRC-104 auth headers → send request
- **Returns:** Raw `requests.Response` — caller inspects status (200 = success, 402 = payment needed, 401 = session expired)
- **Raises:** `AuthRequestError` for local protocol failures; `MetaNetClientError` for wallet issues

### paid_request (payment.py)

```python
def paid_request(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    body: bytes | str | None = None,
    max_payment_attempts: int = 3,
) -> requests.Response
```
- **Purpose:** High-level entry point for paid endpoints. Makes an authenticated request, and if the server returns 402, automatically constructs and submits a BRC-29 payment, then retries.
- **Flow:** `authenticated_request()` → if 402: parse payment headers → draw the suffix, derive the payee script → write `~/.x402/pending/<request id>.json` (state `creating`) → `create_payment()` (ONE `createAction`, no label) → rename the record `<txid>.json` → send with `x-bsv-payment` (or multipart) → re-present the identical payment per `PAID_ANSWERS` (2, 5, 10 seconds, within five minutes; each send waits `X402_PAID_TIMEOUT`, default 900 s)
- **Waiting on the wallet:** `createAction` waits for the time left in the quote (`metanet.create_action(timeout=...)`), not a fixed 120 s; `_approval_notice` prints "Waiting for your wallet (approve the payment if it asks)" once after `APPROVAL_NOTICE_AFTER` (5 s); `_say_waiting` says "unreachable" when the wallet cannot be asked. The record path and `retry-payment` command are printed before `createAction`.
- **Lost wallet answer:** `createAction` raised → `_after_wallet_error` → `_find_and_present`: `listActions` over the newest 50 actions (and every action since the first look), matched by the payee script, every `FIND_INTERVAL` (3 s) while the quote is open → record `wallet-answer-lost` with what the wallet said; never a second `createAction`. `_read_deep` is the one read that says whether the wallet holds a transaction it did not answer with, for a payment and an action (`SCAN_CAP` a side, within `STOP_LOOK_BUDGET`): it shows it, shows nothing, or is not known (`LISTS_UNKNOWN`); after the wallet was reached, only "nothing" lets a run ask it again without the user's word. "Nothing" needs every page whole and agreeing with the first count, and the entry two pages share the same in both (`metanet._scan_once`); else `scan_actions` starts again within its budget. A refusal so confirmed (no action, or only a `failed` one, pays the script) closes the record as `wallet-refused`; one not known is a STOP. An error with `failed` (HTTP 5xx, or no object) is no answer; one with `stands` (`metanet._beside_a_transaction`; also a success with no usable transaction that names one or gives its bytes) is `wallet_call` `stands`: its txids are kept in `txids`, and after the quote it is a STOP that only `--pay-again` passes. `_wallet_lists` is the one reader of `listActions` for a record (sent / unsent / nothing / cannot-ask, and the look: nothing split into nothing and `only-failed`; a sent finding is never replaced, a later failed listing is kept beside it as `wallet_failed_at`; an unsent finding now failed or unlisted becomes `failed`/`gone`, and the record closes `no-payment-found`); `_ask_wallet`, `_lists_now` and `_look` (one bounded read before a stop speaks) use it.
- **Money sentences:** `money_words(History, look, clock, verdict)` makes every sentence about the buyer's money; `_money(record, look)` is the only way in (it takes the verdict from `earlier_answer` for the record as it now stands, so a site closes or marks the record before it asks). A clause is one of four kinds (`CLAUSE_KIND`): SEEN (`wallet`, `door`, `source`: what a named source said, with its time; a source's own words through `_quoted`), DID (`helper`: what this helper did, from its record), DO (`next`: `next_form(verdict)`, NEXT_FOR and a STOP's form by its reason (STOP_FOR), never chosen per case, plus `retry`/`routes`/`import` under their own conditions), IF (`if`: a conditional). There is no fifth kind: no clause says whether the buyer paid or where coins are. Every clause's words live once in `MONEY_CLAUSES[tag][form]`; `money_words` only picks (tag, form) pairs and joins them with `CONNECTORS`. A site's own sentence about what it did or what to do is a form too, through `words(tag, form, x)`. `tests/test_money_words.py` is the table: the exact (tag, form) set for every history, look and clock, and that the DO is `pay`'s verdict; `tests/test_money_prose_sites.py` fails on a money word in any literal outside the registry unless it is in `tests/money_prose_allowed.json` (one reason word each). A new sentence means a new form, never a string at a site. `tests/test_reviewed_sequences.py` runs the reviewers' sequences through `cli.main` and, after each step, does what the printed instruction said; `tests/test_money_sequences.py` holds the named sequences, under a fake wallet that leaves failed actions out (as both real toolboxes do) and one that lists them. A stop's look (`_look`, `_lists_now`) has one time budget, `STOP_LOOK_BUDGET` (30 s, through `scan_actions_paying(budget=)`); over it the wallet could not be asked.
- **Found payment:** `_present_found`: the transaction's BEEF from `lib/beef.py` `fetch_beef` (WhatsOnChain, every 3 s until the quote ends), kept only if `atomic_payment` checks it (parses; hashes to the wallet's txid; output 0 pays the record's script the quoted amount; ancestry complete back to proven transactions) → Atomic BEEF of the payment and its ancestry → `_present_payment` (the same step `paid_request` takes after a wallet answer) → `_send_pending`. Record member `transaction_source`; a refusal is kept as `transaction_refused`; `_present_payment` drops `UNDELIVERED` and `recovery_message` when the transaction joins. Quote ended, nothing in time, or refused → `_undelivered`: one sentence naming the txid and the door's host; the record is not listed by `open_records` again.
- **Once per request:** before the 402, under the request's lock (`_RecordLock("request-" + sha256(identity, request_key))`, held until the intent record is written), `_guard` reads every pending record of the same request, and every closed `served-not-kept` record of it (the door served it and keeps no copy of the answer: STOP, only `--pay-again` buys again) and every closed upload whose result has not been given (`slot_of`); the records of one request are those `_is_of` says are of this identity and key (`request_key`: door, method, path, query, `request_digest`: JSON with keys sorted at every depth, plus `request_tag` (upload: file sha256); same identity) and asks `earlier_answer(record, now, lists_now)` for RESUME / WAIT / STOP / IGNORE; `retry_payment`'s end-of-quote path asks the same function. Nothing else decides it. `tests/test_earlier_answer.py` is the table over every state, and checks README "One request, one payment" row for row. `pay_again` resumes nothing and marks RESUME/WAIT/STOP records `bought_again_at` under each record's lock. `_RecordLock` (flock on `~/.x402/locks/<name>`) is held by `paid_request` from the record's write to the end and by `retry_payment`; the record is read again under it.
- **A cap on one call's price:** `paid_request(max_sats=N)`; `_quote_and_pay`, the one place the 402 is parsed, raises `_over_cap` when the quote is above it, before the record is written and before any wallet call that pays or derives the payee: the stop holds `quoted_sats` and `max_sats` (`upload.STOP_FIELDS`), names which cap held and gives the next step that fits it (`raise_cap`; `raise_env` when the environment's is below the price), and the records a `--pay-again` run marked are unmarked. A run that goes on from an earlier record says the cap does not apply (`cap_unused`). Both entry points read the cap with `cap_words` (the flag out of a command's words) and `spending_cap` (the flag's number and `X402_MAX_SATS`, both read, each a `UsageError` before any request when wrongly written; the lower holds, as a `Cap`, a number that keeps where each stood), and refuse a word that begins with a dash and is no flag of the command, or stands past its last place (`placed`, over `PLACES`; `execute-action` too), with `known_words`: `pay` has no place for a word that begins with a dash, its body, when it begins with one, being the one word after `--` (`marked_body`, which `record_for` reads too), and `upload` has two, which `known_words` names. `tests/test_max_sats.py`.
- **Found by the request:** both entry points give `retry-payment`'s words to `record_for`, which tells an action, a path and a request apart and returns the record's path for `retry_payment`: `_record_of_request` (`request_key`, `request_digest`, the wallet identity, over `pending/` and `closed/`; the wallet is asked who it is only once a record is at the request's address, or a `request-*` lock file is there: the request's lock (`_request_lock`), tried once without waiting, held by another run is a stop, `another_begun`) or `action.record_of` (the name `action._asked` gives, as for `execute`). `newest` picks by `created_at` and names each. A closed record keeps two digests (`_tie`), which name its wallet and request only to a holder of that wallet's public key: `wallet_tie` (identity, record id), read by `_another_wallet_s` when only the record is known (a path), and `request_tie` (identity, record id, `request_key`), read by `_is_of`, the one test that a record is of this request and this wallet; both also read the `identity_key` of a record closed earlier. `UNKEPT_KEEPS` (`identity_key`, `request_sha256`) stay beside them in the two kinds that have always held them, `served-not-kept` and an `upload`'s until its result is given, so that every version of this helper from 1.1.9 on reads those rightly; no other closed record holds either. Once an `upload`'s result is given its record drops all four. `_current_record` follows a record by its file's name, then by its request id.
- **Recovery:** `retry-payment <file>` replays the saved payment with the original wallet and never creates a payment; on a record without a transaction it runs `_find_and_present` (waits while the quote is open, presents a found payment). A signed 200 or an imported refund moves the record to `~/.x402/closed/` (kept 30 days, pruned on the next paid request): as `delivered` when the answer is below 400, what came back beside it kept in `refunds` (`_came_back`), else as `refunded`; `_outcome` reads the word older versions wrote; a 409 keeps it as `replayed-unconfirmed`. `_say_recovered` says what became of the first answer: `first_unwritten` when the record says an answer came (`answered`, written by `_close_answered` when a served answer comes into hand), else `first_lost`; `first_given` from `give_again`. `_dated`, in `_ending`, says when an answer's payment was made (`paid_when`: `paid_at`, `paid_ago` and the words, from the record's `created_at`) unless this run made it (`_PAID_HERE`, set in `_pay_once`); `upload._dated` and `action.facts` say the same of an upload's result and an action.
- **Given once written:** both entry points run their command inside `handing_over()`: the close of a served answer (`_close_answered`), and the clearing of `ungiven` on a record that saved a refund beside one, wait in memory until the command has written everything and returns; the record's lock is held until then; a stop, an error or an interrupt drops the steps and leaves the record open. `_ungiven` saves the answer itself (status, headers, body, how it was got) in the record with the refund the wallet did not take: `earlier_answer` resumes such a record and `payment_status.give_saved` gives it from there, the refund offered once more, no door asked; `settle` never asks about a record holding a saved refund (`response`), so only the wallet taking the refund closes it. An upload's record closes at once: it keeps the answer itself (`slot_of`). Outside `handing_over` (a library caller) nothing waits: the answer is given when the call returns, and `ungiven` is on disk only until then. `_hand_over` writes the record before it offers a second receipt. When stdout does not take the answer (`Unwritten`), `ended()` in `channels.py` says so on stderr, with the command `got_again_by` noted, and the exit code is 1; when it was a stop or a usage error of `brc31_helpers.py` that could not be written, stderr carries its own message, and a stop of `cli.py`, already said there, adds nothing; `execute-action` adds that the transaction was sent (under `noSend`: made and not sent), with its txid when the wallet named a valid one.
- **A door's asked wait:** a wait that a signed answer to a presentation asked for is kept while the payment can still be presented at the end of it; when it cannot, the helper goes on as if no wait had been asked. `_keep_wait` is that rule for every presentation of a payment presented before (`_send_pending`, `_present_again`, and the re-send after a 401 through `authenticated_request(_again=)`); `_hear_wait` keeps the latest time asked for in this run (`_ASKED_UNTIL`, by txid; dropped once it was kept or did not fit, cleared by `_ending`). Each path passes its own `wait`, which waits nothing when the time does not fit: the quote's end in the loop, `BOUNDS` and the quote in `payment_status` (`_Budget.wait_to_present`). In the loop, a signed answer's wait that does not fit is `UNNAMED_WAIT`, as for an answer that named none; a wait of the helper's own that does not fit, or an unsigned 408's or 429's, ends the loop. No run makes more sends than 1.1.10 could: one a second of the quote and six, one more in the other form under `auto`, each once more after a 401 (`test_no_run_makes_more_sends_than_the_most`).
- **Multipart signing switch:** `X402_SIGN_MULTIPART_BOUNDARY`, three states named in `headers.py` (`SIGNING_STATES`): `off` (default; also unset or `0`), the media type only (today's doors); `on` (also `1`), a `multipart/form-data` content type signed whole, boundary included, as the reference signs it; `auto`, the media type first and, on an UNSIGNED 401 to a multipart send, the same payment once more signed whole (never a second `createAction`; not on a signed 401 or a header payment). `retry-payment --sign-multipart off|on|auto` names the form for one retry; `retry_payment` reads `signing`, then an explicit `sign_whole` (True or False), then the switch, then off; under auto it starts in the form other than the one the record last tried (only the last form is kept, so after manual retries in both forms that may be a form already refused), and refuses (presenting nothing) a record whose `signing_fallback_used` shows the automatic fallback tried both.
- **How it paid:** records (open from the transport choice, and closed) and `pay`'s `payment` output carry `TRANSPORT_KEYS`: `transport`, `payment_json_bytes`, `transaction_bytes`, `request_body_bytes` (the caller's body), `multipart_body_bytes` (the whole multipart body; null for a header payment), `signing_form`, `signing_fallback_used`.
- **Multipart body:** `build_multipart_body` equals the reference's `buildMultipartPayment` byte for byte (`tests/multipart_vectors.json`); boundary `----BsvPayment` + 32 hex, redrawn on a collision with either part.
- **Payment transport:** If payment JSON exceeds 8KB (`MULTIPART_THRESHOLD`) **and** the server advertises multipart support (`x-bsv-payment-transports: multipart`), sends payment (+ any original body) as BRC-105 multipart/form-data; otherwise sends payment JSON in the `x-bsv-payment` header. Typical payments (~2KB) use the header.

### do_handshake (handshake.py)

```python
def do_handshake(server_url: str) -> Session
```
- **Purpose:** Perform the BRC-31 initialRequest/initialResponse exchange with `{server_url}/.well-known/auth`.
- **Flow:** Generate 32-byte client nonce → get identity key from wallet → POST initialRequest JSON → parse server's initialResponse (body or headers) → validate `yourNonce` echo → persist and return `Session`
- **Raises:** `HandshakeError` on connection, timeout, missing fields, or nonce mismatch

### get_or_create_session (handshake.py)

```python
def get_or_create_session(server_url: str, ttl: int = 3600) -> Session
```
- **Purpose:** Load a cached session from disk or create a new one via handshake. Default TTL is 1 hour.

### serialize_request / serialize_response (serialize.py)

```python
def serialize_request(
    request_id_bytes: bytes,
    method: str,
    path: str | None,
    query: str | None,
    signable_headers: list[tuple[str, str]],
    body: bytes | None,
) -> bytes

def serialize_response(
    request_id_bytes: bytes,
    status_code: int,
    signable_headers: list[tuple[str, str]],
    body: bytes | None,
) -> bytes
```
- **Purpose:** Encode HTTP requests/responses into BRC-31 binary wire format for signing/verification.
- **Wire format (request):** `[32-byte request_id][varint method][optional path][optional query][varint header_count + pairs][optional body]`
- **Wire format (response):** `[32-byte request_id][varint status_code][varint header_count + pairs][optional body]`
- **Empty sentinel:** 9 bytes of `0xFF` encodes missing/empty optional fields (path, query, body). Matches TS SDK `writeVarIntNum(-1)`.

### deserialize_request / deserialize_response (serialize.py)

```python
def deserialize_request(payload: bytes) -> dict
def deserialize_response(payload: bytes) -> dict
```
- **Purpose:** Decode BRC-31 binary payloads back into components. Returns dicts with keys like `request_id`, `method`, `path`, `query`, `headers`, `body` (or `status_code` for responses).

### filter_signable_headers (headers.py)

```python
def filter_signable_headers(headers: dict[str, str]) -> list[tuple[str, str]]
```
- **Purpose:** Select and sort headers that are included in the BRC-31 signature.
- **Rules:** Include `x-bsv-*` (excluding `x-bsv-auth-*`), `authorization`, and `content-type` (media-type only, params stripped). Output is sorted alphabetically by lowercase key.

### build_auth_headers (headers.py)

```python
def build_auth_headers(
    identity_key: str,
    message_type: str,
    nonce_b64: str,
    your_nonce_b64: str | None = None,
    signature_hex: str = "",
    request_id_b64: str | None = None,
    initial_nonce_b64: str | None = None,
) -> dict[str, str]
```
- **Purpose:** Construct the `x-bsv-auth-*` header dict for a BRC-31 message.
- **Headers produced:** `x-bsv-auth-version`, `x-bsv-auth-identity-key`, `x-bsv-auth-message-type`, `x-bsv-auth-nonce`, and conditionally `x-bsv-auth-your-nonce`, `x-bsv-auth-signature`, `x-bsv-auth-request-id`, `x-bsv-auth-initial-nonce`.

### MetaNet Client functions (metanet.py)

| Function | Wallet API | Purpose |
|----------|-----------|---------|
| `get_identity_key()` | `POST /getPublicKey` | Get wallet's identity public key (66-char hex) |
| `get_public_key(protocol_id, key_id, counterparty, for_self)` | `POST /getPublicKey` | BRC-42 key derivation for payment/auth keys |
| `create_signature(data, protocol_id, key_id, counterparty)` | `POST /createSignature` | Sign data with derived ECDSA key |
| `create_action(outputs, description, ...)` | `POST /createAction` | Create and broadcast a BSV transaction |

All MetaNet functions communicate via JSON. Byte arrays are sent/received as JSON number arrays `[0-255]` and converted to/from Python `bytes`.

### create_payment (payment.py)

```python
def create_payment(
    derivation_prefix: str,
    server_identity_key: str,
    satoshis: int,
    server_url: str = "",
) -> dict
```
- **Purpose:** Build a complete BRC-29 payment: derive key → build P2PKH script → create transaction → return payment JSON.
- **Returns:** `{"derivationPrefix": "...", "derivationSuffix": "...", "transaction": "<base64 BEEF tx>"}`
- **Key derivation:** Uses protocol `[2, "3241645161d8"]` with key ID `"{derivationPrefix} {derivationSuffix}"` and the server's identity key as counterparty.

### Session (session.py)

```python
class Session:
    server_url: str
    server_identity_key: str
    server_nonce_b64: str
    client_nonce_b64: str
    client_identity_key: str
    timestamp: float
```
- **Persistence:** JSON files in `~/.local/share/brc31-sessions/`, named by first 16 hex chars of `SHA256(server_url + "\n" + client_identity_key)`.
- **Identity binding:** `load_session()`/`clear_session()` default to the wallet's current identity key (one cached `getPublicKey` per process). A stored session whose `client_identity_key` differs, or is missing (pre-1.1.1 file), is deleted and not returned.
- **TTL:** Default 1 hour. Expired sessions are auto-deleted on load.
- **Functions:** `save_session()`, `load_session()`, `clear_session()`, `clear_all_sessions()`

## Protocol Constants

| Constant | Value | Location | Purpose |
|----------|-------|----------|---------|
| `AUTH_PROTOCOL` | `[2, "auth message signature"]` | auth_request.py, handshake.py | BRC-31 general message signature protocol ID |
| `PAYMENT_PROTOCOL` | `[2, "3241645161d8"]` | payment.py | BRC-29 payment key derivation protocol ID |
| `AUTH_VERSION_VALUE` | `"0.1"` | headers.py | BRC-104 auth version |
| `PAYMENT_VERSION` | `"1.0"` | payment.py | BRC-29 payment protocol version |
| `HANDSHAKE_PATH` | `"/.well-known/auth"` | handshake.py | Server handshake endpoint |
| `X402_WALLET_URL` (env) | `"http://localhost:3321"` | metanet.py `wallet_url()` | Wallet address; `METANET_URL` env is accepted as a fallback |
| `EMPTY_SENTINEL` | `b'\xff' * 9` | serialize.py | Binary "missing/empty" marker in wire format |
| `MULTIPART_THRESHOLD` | `8192` (8KB) | payment.py | Above this, payment uses BRC-105 multipart transport (when the server advertises it) |

## Exception Hierarchy

| Exception | Module | Raised When |
|-----------|--------|-------------|
| `AuthRequestError` | auth_request.py | Local protocol failures (serialization, signing, wallet errors) |
| `HandshakeError` | handshake.py | Handshake connection, timeout, missing fields, nonce mismatch |
| `PaymentError` | payment.py | Payment construction/submission failures, invalid 402 headers |
| `MetaNetClientError` | metanet.py | Wallet unreachable, timeout, or error response; `too_large` when it answered HTTP 413: on the request that signs, `authenticated_request` says so with the size, and on the one that checks, the verdict is `NOT_VERIFIED` and `response.unverified` holds the words |

## Request Flow

### Authenticated Request (no payment)
```
authenticated_request(method, url, headers, body)
  ├─ urlparse(url)
  ├─ get_or_create_session(server_base)
  │   ├─ load_session() — check disk cache
  │   └─ do_handshake() — if no valid session
  │       └─ POST /.well-known/auth (initialRequest → initialResponse)
  ├─ normalize body (compact JSON)
  ├─ generate_nonce() + generate_request_id()
  ├─ filter_signable_headers(headers)
  ├─ serialize_request(...) — BRC-31 binary format
  ├─ create_signature(serialized, ...) — via MetaNet Client
  ├─ build_auth_headers(...) — x-bsv-auth-* headers
  └─ requests.request(method, url, merged_headers, body)
```

### Paid Request (with 402 handling)
```
paid_request(method, url, headers, body)
  ├─ authenticated_request(method, url, headers, body)
  ├─ if response.status == 402:
  │   ├─ parse_402_response(response)  — extract satoshis, derivation_prefix
  │   ├─ create_payment(derivation_prefix, server_key, satoshis)
  │   │   ├─ generate random derivation_suffix
  │   │   ├─ get_public_key(PAYMENT_PROTOCOL, key_id, server_key)
  │   │   ├─ build_p2pkh_script(derived_pubkey)
  │   │   └─ create_action(outputs, ...) — via MetaNet Client
  │   ├─ attach payment as x-bsv-payment header (or multipart if >8KB & server supports it)
  │   └─ authenticated_request(method, url, headers_with_payment, body)
  └─ return response
```

## Usage Patterns

### From the skill CLI (cli.py)
The library is called from `skills/x402/cli.py` which provides the user-facing interface. Typical usage:

```python
from lib.auth_request import authenticated_request
from lib.payment import paid_request

# Simple authenticated GET
response = authenticated_request("GET", "https://server.example/api/data")

# POST with automatic 402 payment handling
response = paid_request(
    "POST",
    "https://server.example/paid-endpoint",
    headers={"content-type": "application/json"},
    body='{"key": "value"}',
)
```

### JSON body normalization
String bodies that are valid JSON are automatically compacted to `json.dumps(json.loads(body), separators=(",", ":"))` to ensure signed bytes match what the server reconstructs. Non-JSON string bodies are encoded as UTF-8 unchanged.

### Crypto fallback
`payment.py` includes a pure-Python RIPEMD-160 implementation (`_ripemd160_pure`) as a fallback for systems where OpenSSL has RIPEMD-160 disabled (FIPS mode). The primary path uses `hashlib.new("ripemd160")`.

## Important Implementation Details

- **Signing key ID format:** `"{per_message_nonce_b64} {server_session_nonce_b64}"` — space-separated base64 strings
- **Payment key ID format:** `"{derivation_prefix} {derivation_suffix}"` — space-separated strings
- **Content-type handling:** If body is present but no content-type header is provided, defaults to `application/json`
- **Output ordering:** `create_action` is called with `randomize_outputs=False` to ensure the payment output is at index 0 (required by BRC-29)
- **Transaction format:** Transactions from `create_action` are base64-encoded BEEF format for the `x-bsv-payment` header
- **All wallet byte arrays** are transmitted as JSON number arrays `[0, 1, ..., 255]` and converted to/from Python `bytes`
