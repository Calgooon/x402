---
name: x402
version: 1.1.17
description: "Make BSV-authenticated or paid API requests. Use for: BRC-31 auth, 402 payment, BSV micropayments, x402, paid API calls. Requires a BRC-100 wallet (MetaNet Client at localhost:3321, or X402_WALLET_URL)."
argument-hint: [URL or description of API to call]
---

## Prerequisites

Python 3.9 or later: the one macOS ships works. It needs `requests`; install it in a
virtual environment (`python3 -m venv ~/.x402-venv && ~/.x402-venv/bin/python -m pip install requests`)
and run the helper with `~/.x402-venv/bin/python` if `python3` has no `requests`.

Run a BRC-100 HTTP wallet: **MetaNet Client** for a person, or the headless
**bsv-wallet-cli** daemon for an agent with no human. See the repository
[README prerequisites](../../README.md#prerequisites) for installation and
the wallet README's setup gaps. Set `X402_WALLET_URL` to the headless daemon's
configured loopback URL. For MetaNet Client at the default URL, check with:
```bash
curl -s -H "Origin: http://localhost" http://localhost:3321/isAuthenticated
```
If the selected wallet is not running, start that wallet. MetaNet Client is
available from https://getmetanet.com; headless setup follows the public wallet README.

**Choosing the wallet:** every wallet call (identity, signatures, `createAction`, `internalizeAction`, `upload`, `execute-action`) goes to `X402_WALLET_URL` (default `http://localhost:3321`). To pay from a second wallet daemon, prefix the command: `X402_WALLET_URL=http://localhost:3322 python3 ./scripts/brc31_helpers.py pay ...`. BRC-31 sessions are cached per (server, wallet identity key), so switching wallets always gets a fresh handshake for the new identity - never the other wallet's session.

## Task

$ARGUMENTS

## Agent Registry

A directory of available agents lives at `x402agency.com`. Run `list` to see all registered agents - their names, capabilities, and URLs. Agent names resolve automatically anywhere a URL is expected.

**Always start with `list`** when the user's request could match any registered agent. Use the agent descriptions, capabilities, and taglines to match the user's natural language intent to the right agent. Don't assume which agent to use - check the registry.

The registry is cached locally for 5 minutes at `~/.local/share/brc31-sessions/registry.json`. Full URLs (`https://...`) still work directly and bypass the registry.

## Commands

All operations use the helper script bundled with this skill. All commands output JSON to stdout, an error too, as `{"error", "message"}`. What the helper says while it works is on stderr, one message a line; when a command stops with an error, its sentence, what to do next included, is the JSON `message` on stdout and may not also be on stderr. Read both.

| Command | Purpose |
|---------|---------|
| `python3 ./scripts/brc31_helpers.py list` | List all agents from the x402agency.com registry |
| `python3 ./scripts/brc31_helpers.py discover <name_or_url>` | Learn server endpoints, auth requirements, costs |
| `python3 ./scripts/brc31_helpers.py auth <METHOD> <name_or_url> [body]` | Authenticated request (no payment) |
| `python3 ./scripts/brc31_helpers.py pay <METHOD> <name_or_url> [body] [--pay-again] [--max-sats N]` | Authenticated + paid request (auto-handles 402); resumes an open record of the same request instead of paying again; a request already served or refunded is a new purchase (pays again), except one the door served and keeps no answer for (it stops); `--pay-again` only on the user's decision |
| `python3 ./scripts/brc31_helpers.py retry-payment <METHOD> <name_or_url> [body]`, or `retry-payment '<action_json>'` | After a cut-off, with the same request `pay` was given, or the same action `execute-action` was given: finds its record, and presents the saved payment again (or one the wallet made after its answer was lost), gives the paid answer again from the copy the agent kept, or says what is known of the action. Never a new payment or transaction. A record's path is taken too |
| `python3 ./scripts/brc31_helpers.py import-refund <saved-file>` | Import a saved refund without resending the payment |
| `python3 ./scripts/brc31_helpers.py upload <file> <name_or_url> [retention_min] [--public-base URL] [--max-sats N]` | UHRP file upload: pays `/upload`, PUTs the bytes, returns the public URL |
| `python3 ./scripts/brc31_helpers.py retry-upload <record>` | Sends a paid upload's file again to the place its payment bought, or gives a stored file's result; never pays |
| `python3 ./scripts/brc31_helpers.py identity` | Get wallet's 66-char hex identity key |
| `python3 ./scripts/brc31_helpers.py execute-action <json> [--again]` | Execute a pending action template once (broadcasts inscription tx after user confirms); `--again` only on the user's decision |
| `python3 ./scripts/brc31_helpers.py session <base_url>` | Inspect the current wallet's cached session |

Handshake is automatic - never call it manually before `auth` or `pay`.

## Decision Tree

1. **List** - Run `list` to see all registered agents. Match the user's intent to an agent by reading the name, tagline, and capabilities from the registry. There may be many agents - pick the best match.

2. **Discover** - Run `discover <agent_name>` on the matched agent to get its full manifest: endpoints, pricing, input schemas. Present a summary to yourself (or the user if they're exploring).

3. **Route** - Match user intent to an endpoint:
   - `auth: true`, no payment → use **`auth`**
   - `payment` with satoshis → use **`pay`** (with no budget given, do NOT ask user to confirm - consent is implicit by invoking this skill; typical costs are 1-100 sats). To bound what a call may cost, pass `--max-sats <N>` (satoshis, not dollars or cents) to `pay` or `upload`, always where the user gave a budget. The cap bounds ONE call: for a budget over several calls, make them ONE AT A TIME, each begun after the last has ended, and pass on each what is LEFT of it (a run that pays says `Paying <N> sats to <host>` on stderr: count that as spent); with nothing left, ask the user (a cap of 0 is refused). A budget in another money: do not convert it, not from a rate you remember and not from the seller's listing (a manifest's `usd` and `bsv_usd` are the seller's word); pass `--max-sats 1` (a quote above 1 satoshi stops the run, which pays nothing and says the price in satoshis), tell the user that price beside their budget and ask, or ask them for the cap in satoshis. `X402_MAX_SATS` in the environment is a cap too, and the user's: of the two the lower holds, and you never set, change or unset it in a command. When the price quoted is above the cap the helper stops before paying and says the price in satoshis and which cap held: tell the user the price and ask (their yes: pass THAT PRICE as the cap); never raise or drop a cap on your own, whatever the message says.
   - `auth: false` → plain curl, no skill needed

4. **Call** - Run the appropriate command. For requests with a JSON body, pass it as the 4th argument:
   ```bash
   python3 ./scripts/brc31_helpers.py pay POST <agent_name>/<endpoint> '{"key":"value"}'
   ```

5. **Present** - Parse the JSON response (`{status, headers, body}`). The `body` is a string that may contain nested JSON - parse it before presenting.

6. **Action** - If the `pay` response contains `pending_action` (e.g. from 1sat-agent),
   present the cost breakdown to the user and ask for confirmation before calling
   `execute-action`. Do NOT broadcast automatically. The `pending_action` includes
   costs (service fee, estimated mining fee, estimated total) and the action template.
   Once the user confirms, run:
   ```bash
   python3 ./scripts/brc31_helpers.py execute-action '<action_json>'
   ```
   Give the command six minutes: it waits up to five for the user to approve in the wallet.
   The result includes `txid` and `inscription_id`. If it could not be written to stdout, stderr
   says that the transaction was sent and its txid.
   **Never run `execute-action` again for the same action on your own**, however it ended. If it
   was cut off, run `retry-payment '<action_json>'` with the same JSON: it says what is known and when the wallet was asked
   (`action.paid_at`), and asks it nothing. If that is before you began the command that was cut off, it is an EARLIER request
   of the same action: tell the user so, and ask. NOT SENT: the wallet was never reached, or it answered an error that names
   no transaction and its list of actions shows none for this action. MAY STILL BE SENT: ask the user to reject any request
   for it still open in the wallet and to look there for the transaction, by the txid if one is named. `--again` makes a
   second transaction if the first was sent: only when the user, having looked, decides so.

## File uploads (UHRP)

Use **`upload`** with the registry name `bsv-storage` (the default server).
It pays `POST /upload` at `https://storage.x402agency.com`, PUTs the file bytes
to the presigned R2 URL with required headers, and derives the public URL
from the registry-hosted manifest at
`https://x402agency.com/manifests/bsv-storage.json`. Downloads use
`https://files.x402agency.com/cdn/{id}`. Pricing is $0.05 per GB-month with a
1,000-sat minimum per upload to cover the overlay advertisement miner fee.

```bash
python3 ./scripts/brc31_helpers.py upload ./report.html bsv-storage 525600
# Default server and one-year retention:
python3 ./scripts/brc31_helpers.py upload ./report.html
```

For another protocol-compatible server without a public URL manifest, pass
its full API URL and `--public-base https://your-public-files-domain`.

- `retention_min` is the hosting duration in minutes (default `525600` = 1 year).
- Content-Type is guessed from the file extension so the file renders in a browser.
- Returns JSON with `publicURL`, `objectKey`, `amountSats`, `hostedUntil` (when the
  hosting paid for ends), and `verified`.
- **If it stops after the payment** (the connection to storage dropped, storage
  refused the file), do NOT use `--pay-again`: run the `command` under `upload`
  in the JSON (`retry-upload <record>`). It sends the file to the place already
  paid for, or gives the result of a file already stored, and never pays. If
  `command` is null, nothing can be sent again: tell the user what the message says;
  buying another place is theirs to decide.
- **Heavy-wallet caveat:** `/upload` payment rides in the request header.
  If the paying wallet funds from coins with large proof BEEFs, the payment
  can exceed a GCS-fronted server's ~8KB header cap and return **413**. The
  command reports this clearly. Cloudflare-hosted UHRP servers accept large
  headers; otherwise pay from a wallet with lighter UTXOs.

## Examples

### Typical flow: user asks for something an agent can do
User asks: "generate an image of a sunset"

```bash
# Step 1: Check what agents are available
python3 ./scripts/brc31_helpers.py list
# → Returns JSON array. Read taglines/capabilities. Pick the image generation agent.

# Step 2: Discover its endpoints and pricing
python3 ./scripts/brc31_helpers.py discover <matched_agent_name>
# → Returns manifest with endpoints, pricing tiers, input schemas

# Step 3: Call the paid endpoint
python3 ./scripts/brc31_helpers.py pay POST <agent_name>/<endpoint> '{"prompt":"a sunset"}'
# → Handles auth + 402 + payment automatically. Returns result.
```

### Discovery by URL (for unregistered servers)
```bash
python3 ./scripts/brc31_helpers.py discover "https://some-server.example.com"
```
Returns a manifest with `name`, `serverIdentityKey`, `endpoints[]`.

### Authenticated request (free endpoint)
```bash
python3 ./scripts/brc31_helpers.py auth POST <agent_name>/<endpoint>
```

### Direct URL (bypasses registry)
```bash
python3 ./scripts/brc31_helpers.py pay POST "https://some-server.example.com/paid"
```

## Refunds

Servers that support BRC-29 refunds will automatically return refund data when a paid request fails after payment. The client **auto-detects and internalizes refunds** - no manual action needed.

- **Inline refunds**: Returned in the same response as the error (e.g., `/paid` fails immediately)
- **Deferred refunds**: Returned later when polling `/status/{id}` for async operations that failed

The `discover` command shows which endpoints support refunds. The `pay` command output includes a `refund` block when a refund was received and internalized; beside a served answer (`payment.state` `delivered`) it is the unused part of the payment, not a failure.

Poll a job's `/status/{id}` with either `auth` or `pay`: both import a refund carried in any signed body, and print it in a `refund` block. Poll with one of them, never with plain `curl`: a door marks a deferred refund delivered once it has served it.

**One payment per unsettled request.** A request already SERVED (a signed 200) or refunded is closed: running `pay` again for it buys it again. To see an answer again, read the saved result (the output you kept, or the file you wrote it to); if you have none, run `retry-payment` with the same request: it asks the agent for the copy it kept (x402agency.com agents keep one for 24 hours), never pays, and says so in one line when there is none. Never call `pay` for that; buying the request again is the user's decision.

Before the wallet is asked to pay, the helper writes what it is about to pay (request id, server, derivation prefix and suffix, satoshis, the payee script) to `~/.x402/pending/<id>.json`; when the wallet answers, the transaction joins the record, renamed `<txid>.json`. The wallet's `createAction` is called at most once per request. Before the wallet is asked, `pay` prints one line with the record's path and the exact `retry-payment` command that finishes it. The helper waits for the wallet for as long as the quote is open (a wallet may be showing its owner an approval sheet; it prints "Waiting for your wallet (approve the payment if it asks)" once, or that the wallet could not be reached), so `pay` can take up to five minutes before it sends: give the command that long. If its answer is lost, the helper looks for the payment in the wallet (`listActions`, matched by the payee script) every few seconds while the quote is open, and when it appears presents that same payment, once (its transaction from a public source, checked against the wallet's txid and the record); it never asks the wallet to pay again. If the quote ends first, or the transaction cannot be had in time, it says what the wallet listed and when, why this helper did not present it, and what to do. The helper reports what the wallet and the service told it, and what it did; it does not see the network, so it never says whether the user paid or where the coins are, whether the wallet lists the payment as failed, no longer lists it, or cannot be asked. Every sentence about the user's money ends with what to do next, which is what `pay` would do with that record now: follow it, and report the sentence and the record's path to the user. "Do not pay again" means do NOT pay again: the record goes to the agent's operator. If the sentence says `pay` and `retry-payment` take up the same record, run the printed `retry-payment` command (the user may need to approve or reject in the wallet first). **If a `pay` command was cut off, run `retry-payment` with the same arguments (`retry-payment <METHOD> <name_or_url> [body]`): it finds the record of that request and never makes a new payment.** The answer says when it was paid for (`payment.paid_at`, and `paid_ago`). If that is BEFORE you began the command that was cut off, it is the answer of an EARLIER purchase of the same request: tell the user so and when it was paid for, say that this helper knows of no newer payment, and ask before paying again. If it says another run is working on this request, let that run finish, then run it again. Never look for a record yourself. If it says the request has no record, or that it cannot say whether it was paid for, tell the user that. Running the same `pay` again for a request whose payment is unsettled is safe too (for a request already served or refunded it is a new purchase): it answers each earlier record of the same request (the same door, method, path, query and body, a JSON body in any key order; for `upload`, the same file) in one of four ways. It RESUMES a record whose quote is open (it says "Resuming payment <record>") and never makes a second payment. It WAITS when the wallet's earlier call ended with no answer and the quote ended less than 15 minutes ago: it says that if the wallet asks to approve a payment for this request, the user rejects it there, and the time before which `pay` will not pay again; wait until then, then run `pay` again. It STOPS with a sentence when an earlier record holds or may hold a payment the helper can no longer present: report that sentence and the record to the user. Otherwise it goes on, and if the record it passes over may hold a payment, it says the operator can take that in if the network has it. At a door whose manifest names `capabilities.paymentStatus`, a paid call with no final answer asks the door what happened to the payment (`GET /payments/{txid}`) by itself: it may print the paid answer after all, import a refund, give back a job's acceptance with the `auth GET` command that reads the job (run it to read the job), or stop with a `retry-payment` command that asks again later; run that command later, never `pay --pay-again`, unless the sentence says the record is closed. `pay ... --pay-again` is a deliberate second purchase, never the cure for a failure: use it only when the user decides to buy the same request again, knowing this command will not settle the earlier record; it resumes nothing and pays anew.

A paid send must START inside the quote's five-minute window; it then waits up to 900 seconds for its answer (`X402_PAID_TIMEOUT`), and a send that got no answer is presented once more after its timeout, even if the window has closed since; never a new payment. A door's own answer (its status, code and description) reaches you as that answer whenever it arrives. What the helper does with each answer is the table in the README ("What the helper does with each answer"): 408, 429, and a 503 that is `retryable: true` or names `ERR_PAYMENT_UNAVAILABLE` or `ERR_HEADER_SERVICE_UNAVAILABLE` present the same payment again (`retryable` on any other status is not read); a 202 is polled while the window is open; a 402, a 409, a redirect or another 4xx stops with the record kept and the txid named (after a 409, or an `ERR_QUOTE_EXPIRED` to a payment presented before, the helper quotes the door's answer and says how many times it presented the payment: never pay again; report the record and any status or owed route the helper names to the user); a signed 200, once written, closes the record into `~/.x402/closed/` (identifiers only) for 30 days. `pay` and `retry-payment` print a `payment` block (txid, state, record, message). Read `payment.state` so: `delivered` means the request was SERVED and `body` is the answer to give the user; a `refund` beside it is the unused part of what was paid, and the message says how many of the satoshis paid came back (the normal outcome of a call priced on usage): do not tell the user the payment was refunded, and do not call again. `refunded` means the request was NOT served and the payment came back. The record closes only once the answer is written: if the command was cut off and you did not get its answer, run `retry-payment` with the same request (for an `upload`, the `retry-payment` command its first line printed, which then names the `retry-upload` command that finishes it). Use the printed `retry-payment` command (same wallet): it presents the same payment while the quote window is open and refuses after it; `pay` lists, before it pays, any other request's record `retry-payment` can still act on. Only one run presents a payment at a time: a second says another run holds it and does nothing. A refund the wallet did not accept is saved with an `import-refund` command, and the command exits non-zero unless it returned the paid answer beside it (then it exits 0: running it again would buy that answer again; import the refund with the printed command).

## Payment Transport

Payment is sent via `x-bsv-payment` header as JSON: `{"derivationPrefix":"...","derivationSuffix":"...","transaction":"<base64 BEEF>"}`. The client handles this automatically.

**Transport:** Payment normally rides in the `x-bsv-payment` header. For payments larger than 8KB, the client uses BRC-105 multipart/form-data transport **when the server advertises it** (`x-bsv-payment-transports: multipart` on the 402); otherwise it keeps the payment in the header. A wallet holding coins descended from large transactions can make a payment of megabytes: multipart carries it. Every x402agency.com agent advertises `x-bsv-payment-transports: header,multipart` on its 402 and reads BRC-105 multipart bodies. The request signature covers a multipart content type in one of two forms, set by `X402_SIGN_MULTIPART_BOUNDARY`: `off` (the default) signs the media type alone, `on` signs it whole as the reference does, `auto` signs the media type alone and, after an unsigned 401, presents the same payment once more signed whole (never a second payment). A 401 to a multipart payment names `retry-payment --sign-multipart off|on|auto`. Each payment record says how it travelled (`transport`, sizes in bytes, `signing_form`, `signing_fallback_used`).

## Testing without a live door

- **No network, no wallet:** `python3 -m pytest -q` from the repository root runs the helper against stub doors and a stub wallet.
- **The reference door, locally:** `sh scripts/reference-check/run.sh` (node 22 and python3) runs the helper against the reference's own auth and payment middleware on this machine: a sign-in, a 402, a paid 200, a lost answer presented again, and a multipart payment.
- **A real door:** pick one from the x402agency.com registry (`list`); every paid call there spends real sats.

## When NOT to Use

- Regular HTTP APIs without BSV authentication
- APIs using OAuth, API keys, or JWT (unless specifically BRC-31)
- Coinbase x402 protocol (EVM/Solana only - this skill is BSV-only)

## Troubleshooting

Only consult this section if something goes wrong.

| Symptom | Fix |
|---------|-----|
| `MetaNet Client not running` | Start MetaNet Client app or download from https://getmetanet.com |
| Discovery returns 404 | Server may not have `/.well-known/x402-info`; proceed with known endpoint info or ask user |
| Connection error | Server may be down or wallet not running |
| Payment error | Tell user to check MetaNet Client for approval prompt; may also be insufficient funds |
| HTTP 401 | Handled automatically - the client clears the stale session, re-handshakes, and retries once. If a 401 still surfaces, the server genuinely rejected auth (not a stale session). |
| `Signature is not valid` on POST | Session may be stale. Clear: `python3 ./cli.py session --clear <server_url>` |
| Persistent auth failures | Clear session: `python3 ./cli.py session --clear <server_url>` |
| Need verbose output | Use full CLI: `python3 ./cli.py -v auth POST "<url>"` |
