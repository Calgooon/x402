# x402

Claude Code skill for BSV micropayments. Discover, authenticate, and pay AI services with Bitcoin SV - all from natural language.

Who this is for, what it must never fail, and what holds it: [NORTH-STAR.md](NORTH-STAR.md).

## What It Does

Say what you want. The skill handles the rest:

```
/x402 generate an image of a mountain sunset
/x402 transcribe this audio file
/x402 search twitter for AI agent discussions
/x402 upload this file to bsv-storage for a year
```

Under the hood:

1. **Discovers** available services from the [x402agency.com](https://x402agency.com) agent directory
2. **Authenticates** with [BRC-31](https://brc.dev/31) mutual auth (automatic handshake + session caching)
3. **Pays** with [BRC-29](https://brc.dev/29) micropayments (automatic 402 handling, transaction creation)
4. **Refunds** automatically - both service-failure refunds (a paid request fails) and excess refunds (you overpaid a token-priced agent) are detected and internalized to your wallet with no manual steps

## Available Services

The skill discovers agents from [x402agency.com/.well-known/agents](https://x402agency.com/.well-known/agents):

<!-- services:start -->
| Agent | What it does | Price range | Delivery |
|:------|:-------------|:------------|:---------|
| Nano Banana 2.1 | New - launched 2026-10-06 · AI Image Generation with Search Grounding | $0.042-$0.14175 USD (per-resolution; 1K to 4K) | async |
| Nano Banana 2 | AI Image Generation with Search Grounding | $0.08375-$0.18875 USD (per-resolution; 1K to 4K) | async |
| Nano Banana Pro | AI Image Generation with Safety Controls | $0.1875-$0.375 USD (per-resolution; 1K to 4K) | async |
| Veo Agent | AI Video Generation | $0.5-$1.5 USD (per-second; 4s silent to 8s + audio) | async |
| Whisper Agent | Speech-to-Text | $0.0006375-$0.019125 USD (per-minute; 1 min to 30 min) | sync |
| X Research Agent | Twitter/X Research API | $0.00625-$3.125 USD (per-resource; Counts: 1 page, mode recent to Search: limit 100, 5 pages (maximum)) | sync |
| Kling Agent | AI Video Generation (Kling) | $0.175-$1.155 USD (per-second; v1 Standard 5s to v3 Standard 3s + audio + voice) | async |
| 1Sat Agent | 1Sat Ordinals Inscriptions | $0.0001-$0.032 USD (per-byte (mining fee + 25%); 1 KB (200 sats min) to 500 KB max (64,000 sats)) | sync |
| OpenAI Agent | AI Chat Completions (GPT-5.x) | $0.002079-$0.94035 USD (per-token; gpt-5-nano (4K out) to gpt-5.5-pro (4K out)) | sync |
| Claude Agent | AI Chat Completions (Claude) | $0.02685-$0.2685 USD (per-token; claude-haiku-4-5 (4K out) to claude-fable-5 (4K out)) | sync |
| PolyMirror Agent | Polymarket Whale Tracking | $0.005-$0.01 USD (per-request; /leaderboard to /trader) | sync |
| BSV Storage | File Hosting (UHRP) | $0.0006083333333333333-$0.6083333333333334 USD (per-GB-month; 1 MB / 1 year (1,000-sat minimum) to 1 GB / 1 year (1,000-sat minimum)) | sync |
| MessageBox | P2P Message Relay | $0 USD (recipient-controlled; Free delivery) | sync |
| Web Reader Agent | URL → Clean Markdown | $0.003-$0.005 USD (per-request; Read URL to Web search) | sync |
<!-- services:end -->

Ranges use the minimum and maximum USD tier examples exactly as listed by the registry, with their labels and pricing model. They are not universal per-request quotes; use `discover` for endpoint pricing.

Our `bsv-storage` server uses Cloudflare R2 for bytes and on-chain UHRP advertisements; the registry hosts its discovery manifest, and the helper derives downloads on `files.x402agency.com` automatically.

## Install

Requires [Claude Code](https://docs.anthropic.com/en/docs/claude-code) and either wallet path below.

```
/plugin marketplace add calgooon/x402
/plugin install x402@calgooon-x402
```

> **Troubleshooting:** If you get a "Failed to finalize marketplace cache" error, run `/plugin`, select **Manage marketplaces > Add marketplace**, and paste `https://github.com/Calgooon/x402`. Then run `/plugin install x402@calgooon-x402`.

### Prerequisites

Python 3.9 or later: the one macOS ships works. Install `requests` into a virtual environment (a system or Homebrew Python refuses a plain `pip install` as externally managed):

```sh
python3 -m venv ~/.x402-venv
~/.x402-venv/bin/python -m pip install requests
```

Then run the helper with `~/.x402-venv/bin/python` wherever these pages say `python3`. The helper works with the Mac's own Python and its LibreSSL, over HTTPS with certificates checked. A Python older than 3.9, or one without `requests`, gets one sentence saying what to do and exit code 2, not a traceback.

Then choose a wallet. Both paths speak BRC-100 over HTTP; the helper sends every wallet call to `X402_WALLET_URL`.

1. **For a person: MetaNet Client.** Download [MetaNet Client](https://getmetanet.com) and run it at `localhost:3321`, the helper's default wallet URL.
2. **For an agent with no human: bsv-wallet-cli.** Use the self-hosted headless daemon from the [public wallet README](https://github.com/Calhooon/bsv-wallet-cli#readme). Its current installation and inspection commands are:

   ```sh
   cargo install bsv-wallet-cli --version 0.7.4 --locked --root ./wallet-tools
   ./wallet-tools/bin/bsv-wallet --help
   ./wallet-tools/bin/bsv-wallet respend --help
   ```

   The wallet README names `daemon` for the monitor plus HTTP server and `serve` for the HTTP server alone. It directs readers to command help for arguments and to source for configuration defaults. It does not provide complete initialization/start commands, an identity command, funding commands, or the HTTP port. Follow that README and the installed command help to initialize, start, identify, and fund the wallet; those missing commands are not assumed here.

   Once it is running, set the helper's URL to its configured loopback HTTP port, replacing `<its port>`:

   ```sh
   export X402_WALLET_URL="http://127.0.0.1:<its port>"
   ```

   Check the identity through the x402 helper:

   ```sh
   python3 skills/x402/scripts/brc31_helpers.py identity
   ```

## Usage

The `/x402` command is the entry point. You can use it conversationally or with specific commands:

### Natural language
```
/x402 generate a photo of a cat in a top hat
/x402 upload report.pdf to bsv-storage for 1 year
/x402 search twitter for "bitcoin scaling" from the last 24 hours
/x402 transcribe meeting.wav
```

### Specific commands
```
/x402 list                              # List all agents in the directory
/x402 discover banana                   # Show endpoints, pricing, schemas for an agent
/x402 discover bsv-storage                # Registry-hosted storage discovery
/x402 auth GET bsv-storage/list           # Authenticated request (no payment)
/x402 pay POST banana/generate {"prompt":"a sunset"}  # Paid request
```

### Command reference

| Command | What it does |
|:--------|:-------------|
| `/x402 list` | List all registered agents with capabilities and pricing |
| `/x402 discover <agent>` | Fetch the x402-info manifest - endpoints, schemas, pricing, error codes |
| `/x402 auth <METHOD> <agent/path>` | Make a BRC-31 authenticated request (no payment) |
| `/x402 pay <METHOD> <agent/path> [body] [--pay-again] [--max-sats N]` | Make an authenticated + paid request (auto-handles 402 flow, auto-internalizes refunds); resumes an open record of the same request instead of paying again; a request already served or refunded is a new purchase, except one the door served and keeps no answer for ("One request, one payment"); with `--max-sats N`, stops before paying when the price quoted is above N satoshis ("A cap on what a call may cost") |
| `upload <file> [server] [minutes] [--max-sats N]` | Pay for a place for the file (no more than the cap, when one is given), send it there, and return its public URL; run again after a run that did not finish, it uses the same paid place, or gives the stored file's result, and says when it was paid for |
| `retry-upload <record>` | Send a paid upload's file again to the place its payment bought, or give a stored file's result; never pays ("A paid upload that does not finish") |
| `retry-payment <METHOD> <agent/path> [body]`, `retry-payment <json>` or `retry-payment <record>` | After a cut-off: finds the record of that request (as given to `pay`) or action (as given to `execute-action`), or takes the record's path ("The request finds its record"). Presents a saved payment again, never a new one; for a served request, gets the answer the service kept ("A given answer can be asked for again"); for an action, says what is known and asks the wallet nothing. Each says when the payment was made, or the wallet asked ("An earlier payment's answer says when") |
| `/x402 execute-action <json> [--again]` | Broadcast a pending action template (e.g. a 1Sat inscription) returned by `pay`, after you confirm; the same action is asked of your wallet once ("One action, one request to the wallet") |
| `/x402 identity` | Show your wallet's identity key |
| `/x402 session <url>` | Inspect a cached BRC-31 session |

Agent names (`banana`, `bsv-storage`, `whisper`, etc.) resolve automatically. Full URLs work too.

Results are on stdout (the JSON result, and a paid response body as the service sent it); what the helper says while it works is on stderr, one line per message. When a command of `scripts/brc31_helpers.py` stops with an error, its sentence, what to do next included, is the JSON `message` on stdout and may not also be on stderr, so read both; `cli.py` prints that sentence on stderr, as `Error: ...`. When the result of `execute-action` cannot be written to stdout, stderr says that the transaction was sent, its txid and inscription id, and that the action must not be executed again (under `noSend`, that it was made and not sent); the exit code is 1.

### A cap on what a call may cost

`pay` and `upload` take `--max-sats <N>`, a whole number of satoshis, 1 or more, anywhere among their words, as `--max-sats N` or `--max-sats=N`. A word that begins with a dash and is no flag of the command is refused by name before any request, so a cap that is misspelled stops the run. Three places may hold such a word: `pay`'s body, when it is the last word or has a space in it, and is not shaped as the cap (dashes, then "max"); the name of `upload`'s file, when that file is there; and `upload`'s minutes, a number. The helper holds the cap against the price in the service's signed 402 that this run reads, the quote it then pays (`_quote_and_pay` in `lib/payment.py`). When that price is above N the run stops before the wallet is asked for anything that spends: it exits 1, says in one line the price, the cap and how to go on, and puts both on stdout as numbers, `quoted_sats` and `max_sats`. It writes no payment record, and the earlier records a `--pay-again` run passes over are left as they were. A price at N or below is paid, and the run prints what a run with no cap prints. A run that goes on from an earlier record makes no new payment request, so no cap applies to it, and it says so in a line.

`X402_MAX_SATS` is the same cap for every `pay` and `upload` run that gives no flag; the flag wins. A value that is no whole number of 1 or more, in the flag or in the environment, is refused by name before any request. With neither there is no cap. `execute-action` takes none: what an action costs is for the wallet to show. All of it is held by `tests/test_max_sats.py`.

## Examples

### Generate an image
```
/x402 generate a photo of a cat wearing a top hat
→ discovers banana agent, pays ~9,000 sats, returns image URL
```

### Upload a file

The upload command defaults to `bsv-storage` at `storage.x402agency.com`.
Storage costs $0.05 per GB-month with a 1,000-sat minimum per upload.

```
/x402 upload report.pdf to bsv-storage for 1 year
→ discovers bsv-storage, requests the exact quote (1,000-sat minimum), pays, PUTs the bytes, and verifies the public URL
```

If the file does not reach storage after the payment, the error names the payment, its record and the one command that sends the file again to the same place, with no new payment (below, "A paid upload that does not finish").

### Search Twitter
```
/x402 find tweets about bitcoin scaling from the last 24 hours
→ discovers x-research agent, pays ~3,000 sats, returns sorted results
```

### Transcribe audio
```
/x402 transcribe meeting.wav
→ discovers whisper agent, pays based on audio length, returns text
```

### Inscribe an image as a 1Sat Ordinal
```
/x402 inscribe this image as an ordinal
→ discovers 1sat-agent, pays service fee, builds script, wallet broadcasts, returns txid
```

## How It Works

```
/x402 <user request>
  → skill runs `list` to find matching agent by capabilities
  → skill runs `discover <agent>` to read the x402-info manifest
  → skill reads endpoint schemas, pricing, auth requirements
  → skill runs `pay POST <agent>/<endpoint> '{...}'`
    → BRC-31 handshake (automatic, cached 1 hour)
    → initial request → server returns 402 with price
    → wallet creates payment transaction
    → retry with x-bsv-payment header → server accepts, returns result
  → skill presents result to user
```

All payment is automatic - no confirmation prompts for typical micropayments (1–100,000 sats).

## Status

| Version | State |
|:--|:--|
| **1.1.15** | Current. A caller can cap what one call may cost. |
| 1.1.14 | Superseded. Update when convenient. |
| 1.1.13 | Superseded. Update when convenient. |
| 1.1.12 | Superseded. Update when convenient. |
| 1.1.11 | Superseded. Update when convenient. |
| 1.1.10 | Superseded. Update when convenient. |
| 1.1.9 | Superseded. Update when convenient. |
| 1.1.8 | Superseded. Update: it does not ask a door what happened to a payment. |
| 1.1.7 | Superseded. Update: a payment approved after 120 seconds in the wallet is not delivered. |
| 1.1.6 | Superseded. Does not start on Python 3.9; update when convenient. |
| 1.1.5 | Superseded. Update when convenient. |
| 1.1.3, 1.1.4 | Superseded. Update. |
| 1.1.2 and older | Superseded. **Update before the next payment.** |

Installed copies update from the manifest's `version`: run `/plugin marketplace update calgooon-x402`, then `/plugin update x402@calgooon-x402` (or reinstall).

## One payment per request

Before the wallet is asked to pay, the helper writes down what it is about to pay: the request's id, the server and its identity key, the derivation prefix and suffix, the satoshis, and the payee script. The record is `~/.x402/pending/<id>.json`, readable only by you. The helper then calls the wallet's `createAction` once. When the wallet answers, the transaction joins the record, which is renamed `~/.x402/pending/<txid>.json`, and the payment is presented to the door.

**The record and its command come first.** Before `createAction` is called, `pay` prints one line naming the record's path and the exact `retry-payment` command that finishes it, so a command stopped at any later moment has already said both.

**The request finds its record.** `retry-payment` takes, in place of a record's path, the same arguments `pay` was given (`retry-payment POST <agent/path> '<body>'`), or the action's JSON `execute-action` was given. It finds that request's or that action's own record, open or closed, by what `pay` and `execute-action` know it by (for a request: the wallet identity, the door, method, path, query and body, a JSON body in any key order), and then does what it does with that record's path. It never makes a new payment and never asks the wallet for a new transaction, whatever it is given. What it is given is told apart by its first word and by how many words there are: a first word that begins with `{` is an action; one other word is a path; two or more are a request, whose first word is a method, with no `/` or `.` in it. When there are several records (the request was bought again), it takes the newest by its own `created_at`, says how many there are and names each. When this wallet has none, one line says so and the exit code is 1 (the wallet is asked only who it is, and only when a record here is at the request's address or a run has left a request's lock here); a record of the same request paid from another wallet is found from that wallet, and nothing of it is said; when a record at that address does not say which request it is of (an `upload`'s, or one closed before 1.1.13), the line says that instead. An `upload` is found by the command it printed first (`retry-payment` with its record's path), at any time while the record is kept; the same `upload` run again goes on from it only until its result has been given, and after that is a new purchase. `--pay-again` and `--again` may stand anywhere among these words and change nothing here. While another run of the same request is working on it, one that has not written its record yet included, it says so, to let that run finish, and gives no answer (exit code 1); a run that has ended, however it ended, holds nothing. Held by `tests/test_found_by_its_request.py` and `tests/test_says_when_paid.py`.

**An earlier payment's answer says when.** Every answer to a payment that this very run did not make says when that payment was made: what `retry-payment` gives, by request or by path; what `pay` gives when it goes on from an earlier record; a saved answer; and an `upload`'s result given or finished later. The `payment` object (for an `upload`'s result, the result itself) holds `paid_at`, the time its record was made, in UTC to the second (`2026-12-25T07:03:20Z`), and `paid_ago`, how long ago that is by this machine's clock (`14 s`, `7 h 12 min`, `3 d`); its `message` begins with the same in words, "This is the answer to the payment made at 2026-12-25T07:03:20Z, 7 h 12 min ago.", and stderr says it on one line. After a cut-off, a time before you began that command means an earlier purchase of the same request: this helper knows of no newer payment for it. What an earlier run knows of an action says when your wallet was asked for it, in words and in an `action` object on stdout (`txid`, `paid_at`, `paid_ago`). A record that does not hold its time gives neither field, and the words say the time is not recorded; when the clock now reads earlier than the record, there is no `paid_ago`. An answer to the payment the run itself made holds none of this. Held by `tests/test_says_when_paid.py`.

**The wallet is waited on while the quote lives.** A wallet may show its owner an approval sheet before it pays. The helper waits for `createAction`'s answer for as long as the quote is open (about 295 seconds of a five-minute quote; 1.1.7 stopped at 120), and after 5 seconds of silence prints once: "Waiting for your wallet (approve the payment if it asks)". A wallet that cannot be reached is said to be so, not waited on for an approval. When the answer was lost and the payment is then found in the wallet, the helper says so in one line: what the wallet listed and when, and that it is presenting that payment now. `pay` can take up to the quote's five minutes before it sends; if the command is stopped meanwhile, run its `retry-payment` command, or the same `pay` again: it resumes the record (below).

**No path calls `createAction` twice for one request.** If the wallet's answer is lost (a timeout, a dropped connection), the helper asks the wallet what it did (BRC-100 `listActions`, matched by the payment's payee script, which is unique to its prefix and suffix, compared lowercased; no label is used, because MetaNet Client asks permission for each new label). BRC-100 promises no order, so it reads the newest 50 actions from both ends of the wallet's list, and reaches back over every action since its first look on each later one. Until the wallet shows the payment, it looks again every 3 seconds while the quote is open. After an error that names no transaction, the wallet's list is read deep before the helper says that it refused: as far as the helper reads any list (5,000 actions from each end), for at most 30 seconds in all. That read shows nothing only when every page came back whole and all agree: each as many actions as were asked for, the same count of actions on every page as at first, and the one action that two neighbouring pages share the same in both (by its txid, else its reference, else all of it). Otherwise it starts again from the count, a second later, within the same 30 seconds. A list that cannot be read, or not whole in that time, leaves it not known: the record stays open, and `pay` stops on it. A failure of the wallet itself (HTTP 5xx) is no refusal: it counts as no answer. After an error that names a transaction, says how one was sent, or is the review-actions error or a timeout (HTTP 408), and after a success that names a transaction and gives none that can be used, the helper looks for the payment while the quote is open; after that `pay` never goes on by itself, whatever the list shows: the record keeps the txid the wallet named, and only `--pay-again` buys anew. `execute-action` judges an error by the same test.

**A payment found is a payment presented.** When the wallet shows the payment sent (`completed`, `unproven` or `sending`) while the quote is open, the helper presents that same payment, once, as if the wallet had answered. No BRC-100 call returns a listed action's transaction: `listActions` carries none, and `listOutputs` gives whole transactions only for the wallet's own baskets (MetaNet Client keeps the `default` basket, where the change lands, to itself). So the transaction and its ancestors' proofs come from a public source, WhatsOnChain (`/v1/bsv/main/tx/<txid>/beef`, asked every 3 seconds while the quote is open), and are used only if they check: the bundle parses, its transaction hashes to the txid the wallet named, that transaction's output 0 pays the record's payee script the quoted amount, and every ancestor the door needs is in it, back to transactions with a merkle proof. Nothing the record already holds is taken from the source; the payment presented carries the record's own derivation prefix and suffix. A transaction that fails a check is refused, and the helper says which check. Each merkle proof in the bundle must compute to one root from every transaction it holds (the door checks that root against the chain). The source is asked over HTTPS for the txid only; a redirect is never followed, an answer over 8 MiB is refused, and one deadline, the quote's end, bounds the whole fetch. The txid is written to the record the moment the wallet shows it, before anything is fetched. A payment the wallet lists but has not sent (`unprocessed`, `unsigned`, `nosend`) is never presented: the helper says the wallet listed it as not yet sent, with its status and when. If the wallet later lists it as failed, or no longer lists it, the helper says exactly that, with the time, closes the record as `no-payment-found`, and says that if the network has a payment for the request, the agent's operator can take it in from that record, and that `pay` will make a new payment. If the wallet cannot be asked again, it says when it last listed the payment and that it could not be asked now.

**When it cannot be presented.** If the quote has ended, or the transaction cannot be had (or is refused) in time, the helper says that your wallet listed payment `<txid>` to the agent's host as sent (its status, and when it was asked), what the public source said or why this helper did not present it, what the wallet lists now (if it was asked again), that if the network has that payment, the agent's operator can take it in or refund it from the record, and what to do: do not pay again, give the record to the agent's operator; while the quote is still open, also that `retry-payment` on the record presents the same payment again. Most buyers who see a refused broadcast will see "does not list it": the wallet toolbox, in TypeScript (MetaNet Client) and in Rust, leaves a failed action out of its list, so a refused broadcast shows as not listed, never as failed. The record gains `UNDELIVERED` (that sentence), written first in the file so a reader cannot miss it; its `state` keeps its meaning. `pay` does not list that record again. If the payment is presented after all, the record loses `UNDELIVERED` and answers by what was sent. **What the helper can and cannot know.** It reports what your wallet and the service told it, and what it did itself; it does not see the network. So no sentence says whether you paid, or where your coins are. Every sentence about your money says, in this order: what a named source said and when (your wallet, the service, the public source; a source's own words are quoted, on one line, cut at 200 characters), what this helper did (presented the payment, how many times, or not), and last what to do next, which is always what `pay` would do with that record now (the table below): present the same payment, wait, stop and give the record to the agent's operator, or make a new payment. One function makes them (`money_words` in `lib/payment.py`), from the record, what the wallet lists now (a stop reads the wallet once before it speaks, for at most 30 seconds in all; a read that takes longer counts as "could not be asked") and the clock; each clause's words are written once, in one table (`MONEY_CLAUSES`), marked as one of four kinds: what a source said, what the helper did, what to do, or a condition. `tests/test_money_words.py` checks every sentence against the exact clauses each state allows, and that its instruction is the one `pay` would follow; `tests/test_money_prose_sites.py` fails on any money word written anywhere else in the helper. A wallet that answered with a refusal, and whose list, read deep, shows no payment for the request, closes the record as `wallet-refused`. A record that once said `found` is never downgraded by a later miss. A failed paid call never means pay again: the record holds what the agent's operator needs.

Every send of a presented payment carries the same bytes, re-signed, and never follows a redirect. The quote's five-minute window bounds when a send STARTS, never how long its answer takes: each send waits up to 900 seconds for its answer (`X402_PAID_TIMEOUT`, in seconds), because a generation job can take minutes, and a send that started inside the window and got no answer is presented once more after its timeout, even if the window has closed since. A door that journals its payments (nano-banana) answers that late send from its journal; most doors check the quote before the payment and answer `ERR_QUOTE_EXPIRED` (the table below says what the helper does then). A door's own answer, whenever it arrives, reaches you as that answer (its status, code and description), never relabelled as an expired quote. A paid GET or HEAD carries its payment in the header (it has no body), or is refused before the wallet is called if the door takes no header payment.

**An answer counts as given once it is written.** `pay` and `retry-payment` hold the paid answer in memory, write it on stdout, and only then close its record. A run stopped before the whole of it is written leaves the record open in `~/.x402/pending/`, as it was when the payment was sent. The next `pay` of the same request, or `retry-payment` with the same request, goes on from that payment as from any open record and makes no new one (when stdout does not take the answer, stderr names that command, and the exit code is 1): it presents the same payment while the quote is open, and at a door that answers what happened to a payment it gives the door's kept copy ("What happened to my payment", below). The record stays locked until the answer is written, so another run does not take it up meanwhile. A refund your wallet took in is noted when it is taken in, so it is not asked for again, and the outcome still says how much came back; one your wallet did not take in is saved in the record at once, together with the answer. When that answer was not written, the next `pay` of the same request, or `retry-payment` on the record, gives it from the record as the first run would have, at any age and at any door: the refund is offered to your wallet once more, the door is asked nothing, and no payment is made. A saved refund stays in its record, with its `import-refund` command, until your wallet takes it in: no answer of a door closes such a record. An `upload` has its own form of this rule: its record keeps the paid answer until the file's result is written (below). A program that calls `paid_request` or `retry_payment` itself has the answer when the call returns, and the record closes then.

### One request, one payment

The rule in one line: `pay` never pays twice for a request whose payment is unsettled; a request already served or refunded is a new purchase, and `pay` run again for it pays again (the second and third rows of the table), except one whose door said it served the payment and keeps no copy of the answer (`served-not-kept`, the first row), and an `upload` whose paid answer named no place for its file and carried no new refund: only `--pay-again` buys those again. To see an answer again, read the saved result; do not run `pay`.

Before it asks for a 402, `pay` (and `upload`, and any caller of `paid_request`) looks in `~/.x402/pending/` for every record of the SAME request: the same door (scheme, host and port, the default port filled in), method, path and query, and the same body, paid from the same wallet identity. Headers are not compared. A JSON body is compared with its keys sorted at every depth, so the same body rebuilt in another key order is the same request (the bytes sent are never changed); any other body by its bytes. An `upload`'s request also carries the sha256 of the file's bytes, so another file of the same size is another request.

One function (`earlier_answer` in `lib/payment.py`) gives each such record one of four answers, and `pay` and `retry-payment` both go through it. **RESUME**: a payment is known or may yet appear and its quote is open, or its served answer is saved in the record and not given yet: `pay` takes the record over (no new quote, no new payment) and says "Resuming payment `<record>`". **WAIT**: no payment is known, the quote has ended, and the wallet's `createAction` call ended with no answer (a timeout, a killed run), so the wallet may still be showing you a sheet: for 15 minutes after the quote's end `pay` makes no payment. **STOP**: the record holds a payment, or the wallet listed one (sent or unsent), or its answer may stand beside one, or the wallet cannot be asked, and this helper can no longer deliver it: `pay` says the record's sentence once, and what to do follows why it stopped (give the record to the operator; reject an unsent payment in the wallet; or wait until the wallet can be asked and run `retry-payment`). **IGNORE**: the record does not stand in the way. The table below is that function, row for row (`tests/test_earlier_answer.py` checks every combination of what a record can hold, the clock and what the wallet lists now against it, and checks this table against it). "The wallet lists" means a read of its actions as deep as it allows, matched by the payment's own payee script; a `failed` action counts as nothing listed, any status but sent or failed as unsent.

| The earlier record of this request | Answer | What `pay` does |
|:--|:--|:--|
| Closed as `served-not-kept` (the door served the payment and keeps no copy of the answer), not bought again on purpose | **STOP** | Stops: says the door served that payment, on which day, and keeps no copy of the answer; asks for no quote and makes no payment; only `--pay-again` buys the request again |
| An `upload` paid for and answered with a place for its file, the file not known to be stored, that place not expired, not bought again on purpose | **RESUME** | `upload` sends the file to that same place: no quote, no payment |
| An `upload` whose file is stored and whose result has not been given, the hosting paid for not over, not bought again on purpose | **RESUME** | `upload` gives that result: nothing is sent, no quote, no payment |
| An `upload` paid for whose answer named no place for its file and carried no new refund, not bought again on purpose | **STOP** | Stops: says the door was paid and named no place, with the payment and the record; asks for no quote and makes no payment; only `--pay-again` buys another place |
| Closed (`closed_at`), an `upload` answered with a place that has expired, or already bought again on purpose (`bought_again_at`) | **IGNORE** | Goes on to a new payment |
| Served, its answer saved with a refund and not given yet (`ungiven`), not bought again on purpose | **RESUME** | Gives the saved answer from the record and offers its refund to the wallet once more: asks no door, no quote, no payment, whether or not the quote is open |
| Served, and its answer given: a saved refund (imported or not) | **IGNORE** | Goes on to a new payment |
| A transaction the door answered and did not take (`terminal-unresolved`, `replayed-unconfirmed`, `expired-unclaimed`, `expired-after-send`, `window-closed`) | **STOP** | Stops with the record's sentence (while the quote is open it names the `retry-payment` command, which presents the SAME payment) |
| A transaction in `presenting`, its quote over | **STOP** | Stops: says how many times it was presented (or that it never was), what the wallet lists now, and that if the network has the payment the operator can take it in or refund it from the record; do not pay again, give the record to the door's operator |
| A transaction in `presenting`, its quote open | **RESUME** | Resumes it: presents the SAME payment, as `retry-payment` does |
| No transaction; the wallet's payment was found and could not be delivered (`UNDELIVERED`) | **STOP** | Stops with that sentence, made again from a look at the wallet now (what the wallet listed and when, what it lists now; do not pay again, give the record to the agent's operator) |
| No transaction; the wallet listed the payment as sent, earlier or now; its quote open | **RESUME** | Resumes it: presents the payment the wallet made |
| No transaction; the wallet listed the payment as sent, earlier or now; its quote over | **STOP** | Stops with the undelivered sentence (written into the record as `UNDELIVERED`) |
| No transaction, its quote open, and the wallet call ended with no answer (a timeout, a dropped connection, a killed run, the wallet's own HTTP 5xx) or with an answer that may stand beside a transaction | **RESUME** | Resumes it: waits for the wallet while the quote lives and presents a payment that appears |
| No transaction, its quote open, and the wallet holds an unsent payment for it (or listed one and cannot be asked now) | **RESUME** | Resumes it: waits while the quote lives; never presents a payment the wallet has not sent |
| No transaction, its quote over, and the wallet holds an unsent payment for it | **STOP** | Stops: the wallet listed a payment for it as not yet sent (its status, and when); do not pay again while the wallet shows it unsent: reject it there, and then `pay` makes a new payment (only `--pay-again` does, after an answer that may stand beside a transaction); if the wallet sends it, give the record to the agent's operator |
| No transaction, its quote over, the wallet's answer may stand beside a transaction (an error or a success that gives no usable transaction, but names one, gives its bytes or says how one was sent; the review-actions error; a timeout, HTTP 408), and the wallet lists nothing or cannot be asked | **STOP** | Stops, however old the record: says the txid the wallet named, if any; look in the wallet for the transaction, and reject any request for it still open there; `retry-payment` on the record looks again, and only `--pay-again` makes a new payment |
| No transaction, its quote over, and the wallet listed an unsent payment and cannot be asked now | **STOP** | Stops, saying so: do not pay again until the wallet can be asked; then run `retry-payment` on the record: it looks again |
| No transaction, and the wallet (read as deep as it allows) lists nothing for it, and: the call was refused or never reached the wallet; or the wallet once listed a payment it did not send and lists it no longer; or the quote ended 15 minutes ago or more | **IGNORE** | Closes it as `no-payment-found` and goes on to a new payment |
| No transaction, its quote ended less than 15 minutes ago, the call ended with no answer, and the wallet lists nothing or cannot be asked | **WAIT** | Waits: says what the wallet lists (or that it could not be asked), and that if it asks you to approve a payment for this request you reject it there; `pay` will not pay for it again until 15 minutes after the quote's end |
| No transaction, the call never reached the wallet, and the wallet cannot be asked now | **IGNORE** | Goes on to a new payment (no sheet can exist; the record stays) |
| No transaction, the call was refused, and the wallet cannot be asked now | **STOP** | Stops: the wallet refused, and its list could not be read to confirm that it made nothing; do not pay again until it can be asked; then run `retry-payment` on the record: it looks again |
| No transaction, its quote ended 15 minutes ago or more, the call ended with no answer, and the wallet cannot be asked now | **STOP** | Stops: the wallet could not be asked; do not pay again until it can be; then run `retry-payment` on the record: it looks again |

Buying the same request again is a decision, never the cure for a failure: `pay ... --pay-again` (also on `upload`) says this command will not settle the earlier record. It resumes nothing: it marks every earlier record of the request that would resume, wait or stop `bought_again_at` (each under its own lock, read again first; a record another run is working on is left alone), and goes on to a new quote and a new payment. The RESUME and WAIT lines both say so.

Two locks keep one payment to one request. One per record (`~/.x402/locks/<request id>`, released when the process ends however it ends) keeps two runs, a `pay` and a `retry-payment` or two of either, from presenting one payment at once; the run that finds it held presents and pays nothing and says so, and a run reads the record again under the lock, so a record closed meanwhile is never written back into `pending/`. One per request (named by the wallet identity and the request) is held from the look above until the new record is on disk: a second run of the same request waits for the first's record, then answers it as above. Where `flock` does not exist (Windows), no lock is taken.

`pay` also lists, before it pays, any OTHER request's record `retry-payment` can still act on, each with its command: one holding no transaction (`creating`, `wallet-answer-lost`: the wallet can be asked again, at any age, until it shows the payment; then only while the quote is open), or one in `presenting` whose quote window is still open. A record past its window, closed out, bought again on purpose, or one whose undelivered sentence has been said (`UNDELIVERED`), is not listed again. `retry-payment` presents any record that holds a transaction again while its quote window is open (the same bytes can never pay twice), and refuses after it. It signs a multipart payment in the form you name with `--sign-multipart off|on|auto` (`--sign-multipart-whole` is `on`), else in the form the `X402_SIGN_MULTIPART_BOUNDARY` switch says at retry time (see "Large payments").

### A paid upload that does not finish

`upload` pays `/upload` for a place for the file, then sends the file there. The paid answer names that place: `uploadURL`, a signed address that carries its own signing time and lifetime (`X-Amz-Date` and `X-Amz-Expires`, or the `X-Goog-` pair; about seven days at `bsv-storage`), and `requiredHeaders`, the headers its signature needs. Both join the payment's record before any of the file is sent, with the file's path, size, sha256, content type, server, retention, and when it was paid for. The storage time is counted from the payment, not from the file's arrival: the record keeps when that hosting ends, as the service's answer states it (the protocol's `customTime` header, `x-amz-meta-custom-time` or `x-goog-custom-time`, less its 300 seconds), else the minutes bought counted from the payment.

Whatever then stops the sending (the connection drops, storage does not answer in time or answers an error, the run is interrupted), the command exits 1 and says, in the message, what stopped it, the payment, what the service answered, the record, and what to do; stdout also carries `upload`: the `record`, and the `command` that sends the file again.

- **The one command: `retry-upload <record>`.** It reads the record, checks the file still has the bytes that were paid for, and sends it to the same place. It calls no wallet and cannot pay. The same `upload` of the unchanged file does the same while the place lives: it asks for no quote and makes no payment. Only `--pay-again` buys another place. Every result says when the hosting ends, in `hostedUntil` and in `message`; `retentionMinutes` is what was bought, not what is left.
- **An expired place.** A place is used only until the earlier of its address's end and the end of the hosting paid for. When the address has ended and the hosting has not, the file's public address is looked at once, free: the file is there only when that address answers 200 with the very bytes that were paid for (their size and sha256, as the record holds them; nothing is read past that size), and then it is the result. The whole look takes at most 30 seconds, however slowly the address answers. Any other answer, page or bytes, or a look not finished by then, is not the file: then `retry-upload` says when the place expired, and that a new `upload` is a new purchase; the next `upload` of that file says so too before it pays. When neither end is known, the place is tried and storage decides.
- **A paid answer that names no place.** Nothing can be sent: the message names the payment and the record and says to give the record to the service's operator (`command` is `null`). The next `upload` of that file stops with the same words and makes no payment; only `--pay-again` buys another place. When a refund came beside that answer (all of the payment or part of it), the next `upload` is a new purchase: the refund your wallet took in closed the record with it, or, if your wallet did not take it in, its `import-refund` command is said before the new payment.
- **A record that cannot be closed.** When an upload's record cannot be written to `~/.x402/closed/` (a full disk, a folder another user owns), it stays in `~/.x402/pending/` with everything it holds, and every message names it there; `retry-upload` and the same `upload` go on from it as from a closed one.
- **An upload settled by `retry-payment`** names the `retry-upload` command that sends its file.
- **Once the file is stored** the record drops the signed address and the file's path, and keeps what the result needs. Until the result has been given (written on stdout, with the file's address), the same `upload` gives it, sends nothing and pays nothing, and so does a run after one that was stopped. A run interrupted after the file was stored ends with the result as far as it is known, exits 0, and names the record and the `retry-upload` command that gives the whole of it. Once the result has been given, the record drops what a later run found it by, and the same `upload` is a new purchase, as any served request is; `retry-upload` on the record still gives the result for as long as the record is kept.
- **The signed address** is in the record only: no command prints it for an `upload`, `-v` included, and `retry-payment` returns the service's answer with the address unsigned. Of an error storage answers, the helper says the HTTP status and, when the body is storage's XML or JSON error, its code and its message, each cut at 200 characters, with the address's query as it was sent, and the value of each of its parameters whose name ends in `signature` or `credential` (as sent and percent-decoded), replaced by `...`; never the body itself. While the file is being sent, nothing the HTTP library logs is said, its warnings included.

### What the helper does with each answer

At a door whose manifest names `capabilities.paymentStatus`, every row below that ends without a signed final answer (no answer, a 5xx, a 409, `ERR_QUOTE_EXPIRED` to a payment presented again, the sends or the window running out) first asks the door what happened to the payment ("What happened to my payment", below); the row's stop is said only when that answer settles nothing. A door whose manifest has no such field gets exactly what the rows say.

| The door's answer to a presented payment | What the helper does | The record |
|:--|:--|:--|
| No answer (connection error, timeout), or a 5xx or 2xx without a body or a verified signature | Presents the SAME payment again after 2, 5 and 10 s while the quote window is open; a send that started inside the window and got no answer is presented once more even if the window has since closed | kept |
| A redirect (any 3xx, signed or not) | Stops. A paid send never follows a redirect; names the target | kept; `retry-payment` presents the same payment while the window is open |
| 408 or 429 (signed or not), or a signed 503 with `retryable: true`, `ERR_PAYMENT_UNAVAILABLE` or `ERR_HEADER_SERVICE_UNAVAILABLE` (`retryable` is read on a 503 only) | Presents the SAME payment again after `Retry-After` (seconds or an HTTP date; 5 s without it), up to six sends, while the window is open (a wait that ends after the window: after 5 s if the answer is signed, and no more sends if it is not; "A wait the door asked for", below) | kept |
| 401 | One fresh handshake, then the SAME payment; a 401 after that stops, as the 4xx row below; for a multipart payment the stop names the `X402_SIGN_MULTIPART_BOUNDARY` switch and `retry-payment --sign-multipart`, and under `auto` an unsigned 401 first gets the SAME payment once more, signed in the other form | kept |
| Any other 4xx without a verified signature (a proxy's 413, a 401 the fresh handshake did not cure) | Stops. Never pays again; names the txid and the record | kept; `retry-payment` presents the same payment while the window is open |
| 4xx `ERR_QUOTE_EXPIRED` to the first send of a payment | Stops. Quotes the door's answer and its time; says to keep the record for the door's operator and to import a returned refund | kept as `expired-unclaimed` |
| 4xx `ERR_QUOTE_EXPIRED` to a payment presented again (after a lost answer, or by `retry-payment`) | Stops. Quotes the door's answer and its time and says how many times this helper presented the payment; never pays again; names the door's status or owed route if an earlier answer gave one, else the operator | kept as `expired-after-send` |
| 409, or `ERR_PAYMENT_REPLAYED` (x402agency.com doors: presented twice, or still being processed; reference: its wallet did not newly accept) | Stops. Quotes the door's answer and its time, says how many times this helper presented the payment (and that an answer did not arrive, after a lost one); never pays again; says what to do | kept as `replayed-unconfirmed`; `retry-payment` presents the same payment while the window is open |
| Any 402 (signed or not) | Stops. Never pays again; names the txid and the record | kept; `retry-payment` presents the same payment while the window is open |
| Signed 202 | Presents the SAME payment again after `Retry-After` (at least 1 s), as often as the quote window allows (a wait that ends after the window: after 5 s; "A wait the door asked for", below); keeps any `prediction_id`, `job_id`, `poll_url` or `owed_url` it names | kept, with those fields |
| A signed body carrying `refund` or `excessRefund` | Imports the refund into the wallet (one this wallet identity already took in is not asked again), then as 200 below | closed: as `delivered` beside an answer below 400 (the request was served, and the message says how many of the satoshis paid came back), else as `refunded`; if the wallet does not accept the refund, kept open with an `import-refund` command, and the command exits non-zero unless it returned the answer beside it |
| Signed 200 | Returns the answer | closed as `delivered` once the answer is written on stdout: moved to `~/.x402/closed/` without the request body, headers or payment transaction, kept 30 days |
| Any other signed status: any other 4xx (400 `ERR_PAYMENT_INVALID`, `ERR_INVALID_PAYMENT`, `ERR_INVALID_DERIVATION_PREFIX`, `ERR_MALFORMED_PAYMENT`, `ERR_PAYMENT_FAILED`; 413; 422 for a script the door declined to judge under its work bound), a 507, another 5xx, 201 | Stops. Never pays again; returns the answer and names the txid, the door's status, code and description, and the record, whenever the answer arrives | kept as `terminal-unresolved`; `retry-payment` presents the same payment while the window is open |
| The quote window closes before a final answer (sends used up, or a 202 or 503 still pending) | Stops. Names the door's last answer, or that none arrived, and how many times this helper presented the payment (none, if no send started); names any status or owed route the door gave; says what to do | kept as `window-closed` |

The codes are read under both the x402agency.com doors' names and the reference middleware's (`@bsv/payment-express-middleware`): `ERR_PAYMENT_INVALID` and `ERR_INVALID_PAYMENT` are the same row, and a 409 is a stop under either door, because the x402agency.com doors send it for a payment presented twice or still being processed and the reference sends it when its wallet did not newly accept the payment. A record is never deleted on a 409: if the door did not take the coins, the record is how they are found. When a 409 follows a send whose answer did not arrive, the helper quotes the door's answer, says the answer to a send did not arrive, and says what to do: ask the door's status or owed route if it named one, and give its operator the record (its txid, prefix and suffix). The same holds for `ERR_QUOTE_EXPIRED`: on the first send of a payment it means the door took nothing, but to a payment presented before it means the door may already have taken the earlier send; at a door that answers what happened to a payment the helper asks it (below), and otherwise it quotes the door's answer and says how many times it presented the payment, never pays again, and names the door's status or owed route if an earlier answer gave one (a signed 202's `prediction_id`, `poll_url`, `owed_url` are kept in the record), else the operator. A stopped record names its txid; `import-refund` imports a refund saved from a failed import.

### What happened to my payment

A door may answer one question, to the identity that paid it and to no one else: `GET /payments/{txid}`, what happened to this payment. It advertises it in its manifest as `capabilities.paymentStatus: "/payments/{txid}"`, and every answer is signed. After any paid call that did not end in a signed final answer (no answer, a client timeout, a 5xx, a 409, `ERR_QUOTE_EXPIRED` to a payment presented again), and only at a door whose manifest names that field, the helper asks it, with the same wallet identity that paid, and acts on the answer. So the buyer gets the answer, the job's link or the refund by itself, and never pays twice for a request the door served or refunded. A door whose manifest has no such field is never asked, and the helper does exactly what 1.1.8 does; the manifest is read at the stop, so a door that gains the field is asked from then on, and one that loses it is not. `retry-payment` on a record whose quote has ended asks the door too, instead of refusing, when the door names the field. The table is `STATUS_ANSWERS` in `lib/payment_status.py`, row for row (`tests/test_payment_status.py` checks it, and runs every row through the helper against a faked door that answers in the route's own shapes).

| The door's answer to `GET /payments/{txid}` | What the helper does | The record |
|:--|:--|:--|
| `served` with `answer` | Returns the kept answer as the paid answer, with the status the door kept (any below 400; the same output a paid call prints); imports a `refund` beside it; redeems a `refund_owed` at its `owed_url` (paid there, now or before, the link is not kept), and one not paid when asked is kept in the record (`door_routes`) and in the `refund` result (`processed: false`, `owed_url`) | closed as `delivered`, with or without a refund (the message says how many of the satoshis paid came back), once the answer is written on stdout |
| `served`, `answer_kept: false` | Says the door served this payment and keeps no copy of the answer, with its `detail`. For a job the door delivered (a `poll_url`), reads that link once: a signed 200 is the paid answer; anything else is this row, with the link. Imports a `refund` beside it (what came back of a payment charged on usage) and says how many satoshis. Pays again only on `--pay-again`: a plain `pay` for the same request stops, saying so, and asks for no quote; that stop lasts as long as the closed record is kept (30 days, then pruned) | closed as `served-not-kept` (`delivered` on the link's answer); if the wallet does not take a refund beside it in, kept open as `served-not-kept` with an `import-refund` command, and a plain `pay` stops on it the same way, with no time limit, until that refund is imported or `--pay-again` buys the request again |
| `job` | Returns what the lost answer was, the job's acceptance (`state`, `job_id`, `poll_url`), as the paid answer, and says the one command that reads the job: `auth GET` on its `poll_url`. Needs a non-empty `job_id`. Never reads the poll link itself. Imports a `refund` beside it; redeems a `refund_owed` at its `owed_url` as `served` does | closed as a paid job acceptance closes (`delivered`); if the wallet does not take a refund in, kept open with an `import-refund` command |
| `unconfirmed` | Presents the SAME payment again while the quote is open and after any wait the door asked for (below), then asks again. After the quote, with an `owed_url`: asks that link once (not the route again); a refund paid there is imported | closed if that send is answered, or as `refunded` when the owed link's refund is imported; kept open otherwise, the stop naming the link |
| `refunded` | Imports `refund` (the receipt; one this wallet identity already took in is not asked again); with `refund_share: "not_known"` beside it, says how many satoshis came back, that the door could not say it was the whole payment, and which it is by what the record says was paid; with `receipt_kept: false`, says the door refunded this payment and no longer keeps the receipt | closed as `refunded`; if the wallet does not take the refund in, kept open with an `import-refund` command |
| `owed` (503), `refund_pending: true`, or `unavailable` (503) | Asks again after `Retry-After` (at least 1 s), saying before each wait how many times it has asked and when it asks again | kept |
| `not_credited` | Says the door did not credit this payment and took nothing; `pay` makes a new payment | closed as `not-credited` |
| 404 whose signed body says `state: "not_known"` | Presents the SAME payment again first, once in a run, while the quote is open and after any wait the door asked for (below); then asks again each minute within the bounds. If the door still does not know it, the stop names the operator and the `retry-payment` command that asks again later. Never leads to a new payment | kept |
| Any other signed 404 (no `state`) | The route is absent on that build: reads the manifest again and does what 1.1.8 does | as 1.1.8 |
| No signed answer (none, unsigned, or signed by a key other than the door's that was paid) | Says nothing of it and asks again after 5 s | kept |
| A state this helper does not know, a field in a form it does not read, an answer that does not name this txid, a link to another host or not printable ASCII | Stops at once and quotes the door; never pays, never closes | kept |
| The bounds run out (20 questions or 600 seconds in one run; a `Retry-After` longer than 60 s waits 60 s) | Stops with the last answer, the `retry-payment` command that asks again later, and any route or refund link the door named | kept |

- **Bounds.** Every "ask again" (the route, and the one read of a delivered job's poll link) is bounded in one place, `BOUNDS` in `lib/payment_status.py`: 20 questions and 600 seconds in one run, a `Retry-After` longer than 60 seconds waited as 60, the wait before each question after `not_known` 60 seconds (so about ten minutes of them), and 5 seconds when the door names none. When they run out the record stays open, and the stop names the last answer and the `retry-payment` command that asks again later. No path loops for ever.
- **A wait the door asked for.** A wait that a signed answer to a presentation asked for is kept while the payment can still be presented at the end of it; when it cannot, the helper goes on as if no wait had been asked: it presents the payment at its own pace (as the table above gives it for an answer that names no wait), and at once after a fresh handshake or the payment route's answer. The first half holds in the sends of a paid call, after a fresh handshake, and after the payment route's `not_known` or `unconfirmed`, where a wait is at most 60 seconds; the helper never sleeps toward a time at which it could not present the payment. An unsigned 408 or 429 is waited for as the table says; when that wait ends after the window, the sends end there, and what happened to the payment is asked at once. Any other unsigned answer's `Retry-After` is not read, and a `Retry-After` of the payment route itself times the next question, not a presentation. One rule, `_keep_wait` in `lib/payment.py`, held by `test_the_same_payment_is_not_presented_before_the_time_a_signed_answer_asked_for`.
- **What closes a record.** Only a final word: `served` (with its answer, or not kept), `refunded`, `not_credited`, or `job`: the job's acceptance is what the lost answer was, and it closes the record as a paid job acceptance does. The helper does not read the job here, because each door's poll wraps another upstream and their words for "still running" differ: it gives back the acceptance and the command that reads the job (`auth GET` on its `poll_url`, which imports a refund the poll carries).
- **A record left open is asked about again.** When the bounds ran out, or the first run stopped, a later `pay` for the same request and `retry-payment` on its record ask the door again first, under the same bounds, when its manifest names the field. Only when the door has answered `not_known` each minute to the end of the bounds, or at a door with no route, do they name the operator; the first of the two also names the `retry-payment` command, and leaves the record open. A record that holds a saved refund is never asked about: its answer, if not given yet, is given from it. Neither makes a new payment; `pay --pay-again` asks nothing and buys the request again on purpose. A record is closed in `~/.x402/closed/` as `delivered` (served, whatever part of the payment came back), `refunded` (not served, and the payment came back), `served-not-kept` or `not-credited`, and keeps `door_status`: the door's last answer's state, status and time.
- **The door's words are outside words.** A `detail`, an id, a `poll_url` or an `owed_url` is quoted when it is said. A link the door names (the route, a job's `poll_url`, an `owed_url`) is followed only as a path on the door that was paid: one check, `door_link`, refuses another scheme, host or port, a scheme-relative or backslash form, a dot segment, a fragment and any control or space character. An answer counts only when it is signed by the key of the door that was paid and is about this txid.
- **`refund` has one shape**: the receipt of a paid refund (`transaction`, `derivationPrefix`, `derivationSuffix`, `senderIdentityKey`, `satoshis`, `txid`). Anything else under `refund` is never imported, and the record stays open. A receipt beside `served` or `job`, or in `refunded`, is offered to your wallet and imported once; when the kept answer's own body carries the same refund (the same refund txid), it is imported from that body alone. When the answer's own body carries a different one, the receipt beside the answer is offered first and the answer's own after it, in the same run, whether or not your wallet took in the first. Each one your wallet does not take in is saved with its own `import-refund` command: the one beside the answer in the record, the answer's own in `~/.x402/pending/refund-<txid>.json`; and the answer is handed over whole. A receipt this wallet identity already took in is not asked of the wallet again ("Refunds", below).
- **Every ending: the refund links and the exit code.** Two rules hold at every ending of every command that can reach a payment (`pay`, `retry-payment` and `upload`; the other commands of both scripts pay nothing, `retry-upload` among them, and `execute-action` is a wallet action with no door and no payment's record) that has a record (an answer returned, a record closed, a stop with the record open, the guard's stop on a later `pay`), in one place (`_ending` in `lib/payment.py`, over `paid_request` and `retry_payment`; no ending adds them for itself). First: every ending carries the refund links that are still owed, the ones the record keeps (`claim_id`, `owed_url` in its `door_routes`): an open record keeps the links of the signed answer to each send of the payment (any status but a redirect), the same payment presented again on `not_known` or `unconfirmed` included, and of the route's answer a run stops on, a `refund_owed` beside it among them; under each name, the latest; when the door's final word arrives (a paid answer returned, or the route's `served`, `job`, `refunded` or `not_credited`), the record keeps only the links that word names, a `refund_owed` beside it among them, and drops those of earlier answers that were not final (a 503's `owed_url` for a payment the door then served answers "nothing is owed"). The ending carries them in both places a caller reads: on stdout as `refund_links` (on the JSON result, on `brc31_helpers.py`'s error object, and in its own JSON object from `cli.py`), and in the message as 1.1.8's line "The door named this request: ...". A link the record kept cut at 300 characters is marked `(cut at 300 characters)`; every link is asked whole, from the door's own answer, never from the kept copy. Second: the exit code never invites a second purchase of an answer the buyer holds. An ending that returned the answer, or a job's acceptance, exits 0 whatever is owed or waits beside it (an owed refund is the `refund` result `processed: false` with its `owed_url`, said in its own words; a refund the wallet refused is named with its `import-refund` command). A non-zero exit happens only where the next plain `pay` for that request stops (an open record; `served-not-kept`), or where nothing was taken or it was refunded (`not-credited`, `refunded`: a new purchase there is the buyer's own). `upload` pays through the same code and ends the same way: its result carries `refund_links` and `refund` when present (with the payment's message when it names a link), and its stop carries `refund_links` and prints as `pay`'s stop prints; a paid `/upload` answer that holds no link to put the file to (a job's acceptance) is no upload's answer, so it stops, naming the record. A paid upload whose file did not reach storage is an ending of its own, told on both channels ("A paid upload that does not finish"): one whose next plain `upload` would pay never ends silent about the payment already made. The routes line starts as its own sentence. `tests/test_every_ending.py` holds both rules over every row of the table above and the guard's stops, each with no `refund_owed`, one paid when asked and one not, through both entry points, for each of `pay`, `upload` and `retry-payment` (the guard's rows are `pay`'s and `upload`'s); it fails on a row of `STATUS_ANSWERS` it has no row for, and on a command of either script that can reach a payment and is not in the table.
- **A given answer can be asked for again.** `retry-payment` with a request whose record is closed as `delivered` (or on that record's path, in `closed/` or as `pay` printed it) asks the service that was paid, once, at the same route, when its manifest offers it. `served` with the kept answer: it is given with `recovered: door_kept_copy`. Its `body` is the text the service's signed answer holds for it, cut from that answer as it came and never written again: a string keeps its quotes and a number its digits. The first time, `body` is the agent's own text. So the two are the same JSON, and the same text where the service keeps the text as the agent wrote it (`cli.py` prints a JSON body spread over lines both times). Held by `tests/test_answer_as_it_came.py`. A job, or a delivered job's `poll_url`: the link is given, with the command that reads it, and is not read. No copy kept, no route, or a payment the service no longer knows (x402agency.com services keep an answer 24 hours): one line says so, and that the request was served and is settled, so buying it again is a new purchase and your decision. No usable answer now: the line names the same command, to run later. It never pays, never presents the payment, and never writes the record; what `pay` does for that request is unchanged. A refund in the service's answer that this wallet identity has not taken in is taken in. An `upload`'s closed record has `retry-upload`, and `retry-payment` on it names that command.
- **A recovered answer says so.** When the first answer did not arrive and the helper got the paid answer by presenting the same payment again, or by asking the door (the route's `served` with its kept copy; a `job` given back, or a delivered job's one read), it says so in one line on stderr (that the first answer did not arrive, or, when it did arrive in an earlier run, that it was not written out; how the answer was got: the door's kept copy for a kept answer, by asking the door for a job; and that no second payment was made), and the payment's outcome object on stdout carries `recovered`: `presented_again` or `door_kept_copy`. An ordinary paid call prints neither.
- **What goes away** at a door that answers the question: the `expired-after-send` stop's operator ending (it named the door's status or owed route if an earlier answer gave one, else the operator), the `replayed-unconfirmed` stop's operator ending, and "most doors check the quote before they look at the payment" as a reason to stop. The helper asks instead.
- **What stays.** Every rule against calling `createAction` twice: nothing in this question can make a payment, and the only payment it presents is the record's own, while its quote is open (`unconfirmed`, and once in a run on `not_known`). The save before every send. Once per request (`earlier_answer`, below). `UNDELIVERED` and `no-payment-found` as they are: the door never saw that payment, so there is nothing to ask. `not_known` never leads to a new payment by any path: the helper presents the same payment again while the quote is open, asks each minute, and then names the operator, with the txid and the command that asks again later. And everything 1.1.8 does at a door whose manifest has no `paymentStatus`: no field, no question.

**What your disk keeps, and for how long.** Everything lives under `~/.x402/` (folders 0700, files 0600; session files in `~/.local/share/brc31-sessions/` are 0600 too). An open record in `~/.x402/pending/` holds what is needed to present the payment again: the request's URL, method, headers and body, the payment (its transaction, prefix and suffix), both identity keys, the satoshis, the payee script and the times. When a paid answer came with a refund your wallet did not take in, the open record also holds that answer's body: until the answer has been given, and with the saved refund for as long as the record is open. A closed record holds no answer's body. It stays until it is closed: no time limit, because it may be the only way to recover the coins. A refund the wallet did not accept is saved as `~/.x402/pending/refund-<txid>.json` with its `import-refund` command, until imported. A signed 200, an imported refund, or a wallet refusal closes the record: it moves to `~/.x402/closed/<txid>.json` keeping only the request id, txid, derivation prefix and suffix, satoshis, URL, method, server and its public identity key, state, two sha256 digests (`wallet_tie`, of your wallet's public identity key and the record's id; `request_tie`, of those two and the request's method, address and body digest, so that the same request from the same wallet finds the record; they name a record's wallet and request only to someone who already holds that wallet's public key), the door's status and code, the txid and satoshis of a refund that came back beside a served answer, and the times; the request body, the caller's headers and the payment transaction are removed. Two kinds of closed record hold your wallet's public identity key and the request's digest, as they always have, so that every version of this helper from 1.1.9 on reads them rightly: a record closed as `served-not-kept`, and an `upload`'s, however it closed, until its result is given. Every other one (delivered, refunded, not credited, refused by the wallet, no payment found, an action's) holds no wallet key and no digest of the body alone. An `upload`'s record also keeps the file's path and sha256 and the signed place its payment bought, until the file is stored, and then the object's unsigned address and what its result needs. A closed record is kept 30 days for your own audit (to match a wallet history line or a door's receipt to a request), then pruned by the next run of `pay` (before it reads any earlier record), whatever it buys. Each refund txid a wallet took in is an empty file in `~/.x402/refunds/<identity>/`, a folder per wallet identity (named by a digest of its identity key, as sessions are), kept so a replayed receipt is not imported twice by that wallet; another wallet identity on the same machine is not stopped by it. An action's record (`action-<sha256>.json`, in the same two folders) keeps its description, whether it was `noSend`, its state, every txid the wallet named for it and the times, not the template; once closed it is kept 30 days too, and an open one is never removed. No wallet's private key and no session secret is ever written to a record.

**One action, one request to the wallet.** `execute-action` writes the action's record before your wallet is asked. The action is what the wallet is asked: its outputs in their order, description, options and labels. Two spellings of it are one action: keys or labels in another order, `1` or `1.0`, a script in capitals or with a space round it, an option left out or given at its default. It waits five minutes for you to approve, as `pay` does, and ends in one of these ways:

| How it ended | What it says, and its exit code | The record | The same action run again |
|:--|:--|:--|:--|
| The wallet sent it and gave its txid | The txid and inscription id; 0 | closed as `action-sent` | Asks nothing for the 30 days the record is kept: says it was sent, with the txid; 1 |
| Under `noSend`: the wallet made it | The txid, if the wallet gave one; 0 | closed as `action-made` | Asks nothing for the 30 days the record is kept: says it was made and not sent; 1 |
| The wallet was never reached; or it answered an error that names no transaction, and its own list of actions, read deep then, shows none that is this action | That the transaction was not sent (or not made), and why; 1 | closed as `action-not-sent` | Asks the wallet |
| Any other error: one that names a transaction or how one was sent, the review-actions error, a timeout (HTTP 408), a failure of the wallet itself (HTTP 5xx), one that is no JSON object, or one after which the list shows this action or cannot be read | That it may still be sent (or made), the wallet's error, and any txid the wallet named: reject any request still open there, and look there for the transaction; where the list shows this action or cannot be read, also that `--again` asks anew; 1 | open, `action-asked`, with that txid | Asks nothing, however old the record: says it may still be sent, with that txid; 1 |
| No answer in five minutes, a lost connection, an answer that names no txid, or the run was stopped | That it may still be sent (or made): the same words; 1 | open, `action-asked` | Asks nothing, however old the record: says the same; 1 |

Only `--again` asks the wallet anew, and it says first that this makes a second transaction if the first was sent. If that second request is not sent, the record goes on saying what it knew of the first; if it is sent, the record keeps every txid, in order, and a later run names them all. An action in the wallet's list is this one when it has the same description and holds every output asked for (satoshis and locking script, with no space round it), unless its txid is one the wallet already named for an action asked before; where the list tells no outputs, it is taken to be this one. The list is read as `pay` reads it after a refusal (5,000 actions from each end, for at most 30 seconds in all; one not read whole in that time is one that cannot be read). Two runs of one action never ask at once. `retry-payment` with the same JSON says what the record knows, and when your wallet was asked, and never asks. `lib/action.py`, held by `tests/test_action_and_kept_copy.py`.

## Refunds

A refund in any signed body is imported into the wallet: on the paid answer itself, and on a later poll of a job's `/status/{id}` with either `auth` or `pay`. A door marks a deferred refund delivered once it has served it, so poll with the helper, not with plain `curl`. A receipt reaches the wallet once per wallet identity, whichever way it came (a paid answer's refund, a poll's, an owed link's, the payment status route's `refund` in any state, with or without `already_refunded: true`): a door may replay a paid refund's whole receipt, and a buyer whose first paying poll answer was lost still gets the refund, once. A receipt this wallet already took in is not offered to it again, nothing is printed as newly received, and the command exits as for an answer with no refund. To know, the helper notes each refund its wallet takes in as an empty file in `~/.x402/refunds/<identity>/`, under the identity that took it in (a refund record that identity imported by hand counts too, when the refund it holds is that same transaction); a note is written only after the wallet accepted. The note is named by the transaction the receipt carries (the Atomic BEEF subject, present in the bundle and hashed from its own bytes), never by the receipt's `txid` field alone: a receipt whose transaction cannot be read, or whose transaction's id is not its `txid`, is offered to the wallet every time and never noted. When the wallet's identity cannot be read, no refund is skipped. `already_refunded: true` with the txid only imports nothing and says nothing, as before. `import-refund` always asks the wallet, noted or not, and a saved file marked imported too (its answer then carries `already_imported: true`), so a buyer who restored a wallet from a backup can take a refund in again. A saved answer can hold a second receipt inside it: `import-refund` offers that one too, unless the record says it was taken in, and names both (`txid`, `also_taken_in`); when your wallet takes one and not the other, the message says which, the record notes the one taken, and the exit code is 1. A refund the wallet does not accept is saved to a record, with an `import-refund` command, and the command exits non-zero, unless it returned the paid answer beside it (below); a free read through `pay` (no payment made) exits as 1.1.8 does. `pay` and `retry-payment` print the payment's state (`payment`: txid, state, record, message) and any refund (`refund`).

**How to read the outcome.** `payment.state` says what became of the request, and `payment.message` says it in words, after one sentence that says when it was paid for if an earlier run paid ("An earlier payment's answer says when"):

| `payment.state` | What it means | `payment.message` begins |
|:--|:--|:--|
| `delivered` | The request was served: the answer beside it is what was paid for | "The request was served; record closed" |
| `delivered`, with a `refund` | The request was served and cost less than was paid, as a call priced on usage does | "The request was served, and 794 of the 889 sats paid came back as a refund; record closed" |
| `presenting`, with a `refund` whose `accepted` is `false` | The request was served, and your wallet did not take in the refund: import it with the `command` under `refund` | "The request was served; this helper could not import the refund" or "The request was served; your wallet did not take in the refund" |
| `refunded` | The request was not served, and the payment came back | "payment refunded; record closed" |

A served request and a refunded one are both settled: `pay` run again for either is a new purchase. A record closed by 1.1.9 or older as `refunded` beside a served answer is read as `delivered`; it does not say how much came back, so neither does the helper.

## Large payments

**When the payment goes in the body.** A payment normally rides in the `x-bsv-payment` header. When the payment JSON is over 8,192 bytes and the door's 402 says `x-bsv-payment-transports: header,multipart`, the helper sends it in the request body instead, as a `multipart/form-data` body (the BRC-105 multipart amendment): part `x-bsv-payment` (`application/json`) first, then your request's own body as part `body` with its content type. The parts, their order and their headers are the reference's, byte for byte (ts-stack's `buildMultipartPayment`), and so is the boundary: `----BsvPayment` and 32 random hex characters, drawn again if it occurs in either part. A wallet holding coins descended from large transactions can make a payment of megabytes, and a CDN caps request headers; every x402agency.com agent advertises and reads multipart. A GET or HEAD has no body, so its payment always goes in the header.

**What the signature covers.** A request's signature covers its content type. For a multipart body there are two ways to sign it: the media type alone (`multipart/form-data`), or the whole value, boundary included, which is how the reference signs it (ts-stack's `AuthFetch` and auth middleware, bsv-rs 0.9's `AuthFetch`). The bytes on the wire are the same either way; only what the signature covers differs. Every other content type is signed as its media type, always.

**The switch, `X402_SIGN_MULTIPART_BOUNDARY`, has three states:**

| State | Set it with | What the helper signs |
|:--|:--|:--|
| off (the default) | unset, or `X402_SIGN_MULTIPART_BOUNDARY=off` (also `0`) | The media type alone, the form x402agency.com doors read today. |
| on | `X402_SIGN_MULTIPART_BOUNDARY=on` (also `1`, as in 1.1.5) | The whole content type, boundary included, the form the reference's middleware reads. |
| auto | `X402_SIGN_MULTIPART_BOUNDARY=auto` | The media type alone first. If the door answers that multipart request with an unsigned 401 (it did not accept the request's signature, even after a fresh sign-in), the helper presents the SAME payment once more, signed whole, and then stops. |

Under `auto` the second try carries the same payment, the same body bytes and the same derivation prefix and suffix, with a new signature; the wallet is never asked for a second payment. A signed 401, and any 401 to a payment sent in the header, does not trigger it. Under `off` and `on` there is no second try: any 401 to a multipart payment ends with a line naming the switch and the command that presents the same payment in the other form, `retry-payment --sign-multipart on` (or `off`, or `auto`) on its record, inside the quote window.

**`retry-payment` and the form.** The form is read at retry time, in this order: `--sign-multipart off|on|auto` (or, from Python, `retry_payment(..., signing=...)`); then `--sign-multipart-whole` (from Python, `sign_whole=True` for `on` or `sign_whole=False` for `off`, each of which wins over the switch); then the `X402_SIGN_MULTIPART_BOUNDARY` switch; then `off`. Under `auto` a multipart record starts in the form other than the one it was last presented in. The record keeps only that last form and whether the automatic fallback has been used, so after presentations by hand in one form and then the other, `auto` starts in the form tried first, which the door may already have refused. An unsigned 401 to that start gets the SAME payment once more in the last form tried, unless the door's last answer to the record was itself an unsigned 401. Once the record shows the automatic fallback has tried both forms (under `auto` in `pay`, or an earlier `retry-payment` under `auto`), `auto` refuses it with nothing presented and a line naming `--sign-multipart off|on`, which still present it in the form you name.

**The record says how it paid.** Every record, open or closed, and the `payment` member of the `pay` command's output, carry: `transport` (`header` or `multipart`), `payment_json_bytes`, `transaction_bytes`, `request_body_bytes` (your request's own body, without the payment), `multipart_body_bytes` (the whole multipart body sent, payment and your body together; `null` for a header payment), `signing_form` (`media-type` or `whole`, for a multipart payment; `null` for a header payment) and `signing_fallback_used`.

No default changed in 1.1.6. On the wire, a payment sent in the header is exactly as in 1.1.5. A payment sent in a multipart body differs from 1.1.5 in two ways: the boundary is now 46 characters (`----BsvPayment` and 32 hex) where it was 30 (16 hex), and a request sent with an empty-string body now carries an empty `body` part where 1.1.5 sent none. A future release will sign whole by default once the public x402agency.com agents read both forms.

## Wallet selection and sessions

Every wallet call goes to `X402_WALLET_URL` (default `http://localhost:3321`). Set it to use a second wallet daemon, e.g. `X402_WALLET_URL=http://localhost:3322`.

BRC-31 sessions are cached in `~/.local/share/brc31-sessions/` as `SHA256(server_url + "\n" + client_identity_key)[:16].json`, and each file records the identity that opened it. A session is only reused by the wallet that opened it: when the wallet reports a different identity key, the helper handshakes afresh. Session files from versions before 1.1.1 (keyed by server URL only) are deleted on first use.

Authenticated responses include a verdict column beside the HTTP status: `signed`, `UNSIGNED`, `BAD SIGNATURE`, or `NOT VERIFIED`. `NOT VERIFIED` is an answer the wallet did not take to check, for its size (it answered HTTP 413): the helper says so, with the size of the answer as signed, and does not call it a bad signature; a request the wallet cannot take to sign is said the same way, and is not sent (`tests/test_exact_statements.py`). Both `auth` and `pay` verify BRC-104 response signatures with the session's server identity, request ID, status, signed headers, and raw body, including 400/402/500 refusals. Missing or invalid signatures print a warning and make the command exit nonzero. An unverified 402 never triggers payment.

Both session entries report a clear error when no URL is supplied. To preview all cached session filenames without deleting anything or prompting:

```sh
python3 skills/x402/scripts/brc31_helpers.py session --clear-all --dry-run
```

Then `session --clear-all` lists the filenames and deletes all wallets' sessions without confirmation. The registry cache is preserved. These flags also work with `skills/x402/cli.py`.

## Development

Run checks with `python3 -m pytest -q`. `tests/test_one_payment.py` is the permanent count: for every answer in the table above, in header and multipart mode, exactly one `createAction` per request. `scripts/reference-check/` runs the helper against the reference's own auth and payment middleware (`@bsv/auth-express-middleware` 2.4.0, `@bsv/payment-express-middleware` 2.2.0, `@bsv/sdk` 4.2.0, the versions at ts-stack `57c5f130`): a sign-in, a 402, a paid 200, a lost answer re-presented and answered 409, and a payment over the multipart threshold under each state of the signing switch, plus the reference's own multipart body compared byte for byte with the helper's. CI runs it as the `reference` job; locally, `scripts/reference-check/run.sh`. Regenerate the Available Services table from the live registry with `python3 scripts/gen_services.py`; do not edit the generated table by hand.

## Changelog

See [CHANGELOG.md](CHANGELOG.md). Update; a copy older than 1.1.3 (1.1.2 included) should be updated before it is used for a payment.

- **1.1.15** - `pay` and `upload` take `--max-sats <N>` (or `X402_MAX_SATS`): a price quoted above the cap stops the run before the wallet is asked to pay, with the price and the cap in one line and as numbers. A wallet that cannot take a request for its size is said as that, a stop names its own record's links, and an action's earlier requests are said as earlier.
- **1.1.14** - An answer to an earlier payment, and what is known of an earlier action, say when it was paid for or asked, in UTC and as how long ago; `retry-payment` given a request says so when another run of it is still working, and gives no answer meanwhile.
- **1.1.13** - `retry-payment` takes the request as `pay` takes it, or the action as `execute-action` takes it, and finds its record itself; it still never pays and never asks the wallet for a transaction. A record's path is followed when the record has closed, a kept answer is given as the text the service signed, and a closed record holds two digests by which the same request from the same wallet finds it.
- **1.1.12** - `execute-action` writes the action's record before it asks the wallet, waits five minutes for an approval, says each ending as it is known, and does not ask again for the same action unless `--again` says so; `retry-payment` on the record of a served request gives the answer the service kept, or one line saying there is none, and never pays.
- **1.1.11** - A wait that a signed answer to a presentation asked for is kept while the payment can still be presented at the end of it; when it cannot, the helper goes on as if no wait had been asked. The place an upload's paid answer names is on disk before any wallet call or request that follows; of two different receipts given with one answer, each is offered to the wallet in that run; `execute-action` whose result cannot be written names the sent transaction on stderr; a refund link in a stop's message is said whole.

- **1.1.10** - A served call says it was served, and says a refund beside it as how many of the satoshis paid came back; `refunded` is said only of a request that was not served. `pay` and `retry-payment` close a payment's record after its answer is written on stdout, so a run stopped before that is gone on with, from the same payment, by the next `pay` or `retry-payment`.

- **1.1.9** - After a paid call with no signed final answer, at a door whose manifest names `capabilities.paymentStatus`, the helper asks the door what happened to the payment (`GET /payments/{txid}`) and acts on it: the kept answer returned as the paid answer, a job's acceptance returned with the command that reads the job, the same payment presented again while the quote is open, a refund imported, a record closed only on a final word; every "ask again" bounded in one place; a door without the field gets 1.1.8 exactly.

- **1.1.8** - `pay` never pays twice for an unsettled request (a request already served or refunded is a new purchase): one function answers each earlier record of the request (resume it, wait while a wallet sheet may be open, stop when its payment cannot be delivered, or go on), tested over every state (`--pay-again` buys again on purpose); the record and its `retry-payment` command are printed before the wallet is asked; a payment the wallet made after its answer was lost is found and presented, once, while the quote is open, with its transaction from a public source checked against the wallet's txid and the record; the wallet is waited on for as long as the quote lives; a payment that cannot be delivered is named in one plain sentence; the lost answer's message names the record instead of the derivation; `retryable` is read on a 503 only.

- **1.1.7** - Runs on Python 3.9, the Python a Mac ships with (1.1.6 stopped at import there with a `TypeError`); a plain sentence and exit code 2 for a Python older than 3.9 or a missing `requests`; CI tests 3.9, 3.10, 3.12 and 3.14. Nothing about paying changed.

- **1.1.6** - The multipart signing switch has three states, `off` (still the default), `on` and `auto` (one second try in the other form after an unsigned 401, never a second payment); `retry-payment --sign-multipart off|on|auto`; every record and `pay`'s output say how the payment travelled; the multipart boundary and parts as the reference builds them.

- **1.1.5** - One payment per request, recorded before the wallet is called; a lost wallet answer is asked of the wallet (matched by the payee script) and never paid again; a 409 keeps the record; signed `ERR_HEADER_SERVICE_UNAVAILABLE` re-presents the same payment; a 200 closes the record for 30 days; paid sends wait 900 s; `auth` imports served refunds; the reference's multipart signing form behind `X402_SIGN_MULTIPART_BOUNDARY` (off).

- **1.1.4** - Honour Retry-After on signed 503 payment-unavailable or retryable responses, reusing the identical payment and retaining expired recovery records. Both signed 202 and retryable 503 waits are capped at the remaining quote window and retain an expired-unclaimed record at expiry. Signed retryable 503s have a separate six-attempt bound, independent of the ordinary retry budget; exhaustion keeps the record for `retry-payment`.

- **1.1.3** - Retry identical payments after lost responses without paying twice. Save pending requests by txid and provide a `retry-payment` recovery command. Stop on signed replay or expired-quote codes; retain expired payments as `expired-unclaimed` with recovery instructions, time and server details, and remove records only for signed HTTP 200, claimed replay, or imported refunds. Report unsigned or signed paid 402 refusals with the txid. Bound send starts by the quote window while retaining the 300-second response timeout and one session refresh. Preserve delivered responses and refund bytes on import failure, with an `import-refund` command. Normalize the body once before quoting, tolerate stale server clocks beyond 60 seconds, suppress expired retry commands, and print payment JSON if the initial recovery-file write fails.

- **1.1.2** - Document the MetaNet Client and headless wallet paths, including gaps in the wallet README. Generate all service rows, exact registry tier ranges, and sync/async delivery from the public registry.

- **1.1.1** - Sessions keyed by (server URL, client identity key); a session opened by one wallet is never reused by another (a wallet switch on the same server previously made the server derive the BRC-29 payee key from the wrong identity). Wallet URL configurable via `X402_WALLET_URL`. `createAction` accepts `tx` returned as an index-keyed object. Added `tests/` (`python3 -m pytest -q`).

## Agent Directory

The skill resolves short names (like `banana` or `bsv-storage`) to full URLs via the [x402agency.com](https://x402agency.com) registry. Any BRC-31/BRC-29 service can be listed, including third-party services that don't serve their own discovery manifest.

The registry is cached locally for 5 minutes. Full URLs (`https://...`) bypass the registry entirely.

## Protocol

- **[BRC-31](https://brc.dev/31)**: Mutual HTTP authentication with identity keys and signed requests
- **[BRC-29](https://brc.dev/29)**: HTTP micropayments via 402 Payment Required flow
- **[BRC-100](https://brc.dev/100)**: MetaNet Client wallet interface (key derivation, signing, transaction creation)

## License

MIT
