# NORTH STAR: x402

## The sentence
For someone who asks Claude Code for work that an online agent sells: one plain request finds the agent, pays it from their own wallet and brings the work back, and while a request is unsettled, a lost answer, a retry or a crash leads back to the payment already under way, not to a second one.
This is the goal every change is measured against.

## Who it must never fail
- The payer: while a request is unsettled, `pay` run again for it from the same wallet never pays again as long as the record or the wallet shows a payment for it, unless the payer chose to, in words (`--pay-again`). A price whose signature did not check is never paid. A price above a cap the payer gave (`--max-sats`, `X402_MAX_SATS`: of the two the lower holds) is never paid: the run stops before the wallet is asked to pay, and says the price and which cap held. A word that begins with a dash is a flag the command knows or the run stops before any request: `pay` sends one as a body only after `--`; a word past the last place of `pay`, `upload` or `execute-action` stops the run the same way: `tests/test_max_sats.py`.
- The payer whose answer was lost: at an agent whose manifest offers it (`capabilities.paymentStatus`), `pay` asks what happened to the payment and brings back the answer the agent kept, the job it started or the refund, with no second payment: `tests/test_payment_status.py`. An answer already given can be asked for again: `retry-payment` with the same request brings the copy the agent kept, its text as the agent signed it, and never pays: `tests/test_found_by_its_request.py`, `tests/test_answer_as_it_came.py`. It says when it was paid for, so an earlier purchase's answer is known as one: `tests/test_says_when_paid.py`.
- The payer whose run is cut off: `pay` counts an answer as given only once it is written out. Until then the record stays open, and the same `pay`, or `retry-payment`, goes on from that payment or says what to do, and makes no new one: `tests/test_served_and_given.py`. Nobody has to choose a record: `retry-payment` given the same request, or the same action, finds that one's own record, and never another's: `tests/test_found_by_its_request.py`. While another run of that request is still working, it says so and gives no answer: `tests/test_says_when_paid.py`.
- The payer when it goes wrong: before the wallet is asked, `pay` writes the payment's record to disk and prints its path and the command that takes it up. When `pay` stops after that, it says what is known and what to do next.
- The payer owed a refund: a complete refund in a signed answer the helper reads is imported once, or saved with the command that imports it, or printed if the disk refuses. Two different ones given with one answer are each offered to the wallet: `tests/test_waits_receipts_and_sent.py`. A stop carries the refund links of its own record, whatever other record of the request there is: `tests/test_exact_statements.py`.
- The payer uploading a file: when the file does not reach storage after the payment, told the payment and what to do. While the place it bought can take the file, that is one command, `retry-upload`, which never pays: `tests/test_paid_upload_unfinished.py`. The place is in the payment's record before any wallet call or request that follows the paid answer, so an `upload` stopped after that goes on from its payment: `tests/test_answer_on_disk.py`.
- The payer publishing a prepared transaction (`execute-action`): its record is on disk before the wallet is asked, and while that record is open or says the transaction was sent, the same action run again does not ask the wallet, unless the payer chose to, in words (`--again`): `tests/test_action_and_kept_copy.py`. When the wallet sent it and gave its txid, and the result cannot be written out, stderr says that it was sent, and names that txid: `tests/test_waits_receipts_and_sent.py`.
- The wallet's owner: never asked for their keys. The wallet signs, and its approval sheet is waited for while the price is open.
- The person choosing or changing a wallet: never has one wallet's sign-in used for another.
- The one paid (the agent) and its operator: a payment in the header follows the standard, and one run asks what happened to a payment a bounded number of times (`BOUNDS` in `skills/x402/lib/payment_status.py`). Within those bounds, a wait that a signed answer to a presentation asked for is kept while the payment can still be presented at the end of it: `test_the_same_payment_is_not_presented_before_the_time_a_signed_answer_asked_for` in `tests/test_waits_receipts_and_sent.py`. When the operator is the one who can settle it, the payer is told which record to hand over.

## What it is held to
- BRC-103/104 sign-in (each side proves who it is; this repository's pages call it BRC-31), BRC-29 payments, the HTTP 402 exchange of BRC-105, and BRC-100, the interface that lets any standard wallet pay.
- The reference: the auth and payment middleware and the `AuthFetch` client in `bsv-blockchain/ts-stack`. The shared vectors for a large payment's body are `tests/multipart_vectors.json`.
- What a payment's scripts may do is for the wallet and the agent to judge, by the node's rules, written out in `Calhooon/bsv-script-lean`.
- How a large payment's request is signed, and the switch that chooses the form, is told in the README under "Large payments".

## The tests
The hosted checks run all five on every pull request to main (`.github/workflows/ci.yml`).
1. For every kind of answer in the README's table "What the helper does with each answer", the wallet is asked to pay exactly once per request: `tests/test_one_payment.py`.
2. Every state an earlier record can be in has one tested answer, resume, wait, stop or go on: `tests/test_earlier_answer.py`.
3. A returned refund is imported once, or saved with its command: `tests/test_payment_retry.py`. A change of wallet gets its own sign-in: `tests/test_session_identity.py`.
4. The reference's middleware signs it in, takes a header payment and serves it; a large payment is served when signed whole: `scripts/reference-check/run.sh`.
5. The whole suite passes on the oldest Python it promises, 3.9, the one a Mac ships: `python3 -m pytest -q`, in the checks' leg for that Python.

## What winning looks like, read from outside
- The marketplace hands out what the main branch holds, under the version named there: `.claude-plugin/marketplace.json`.
- The large payment's body is the reference's, byte for byte: `tests/test_multipart_forms.py`.
- A small change lands in minutes, read from its pull request.
- Felt by the payer: less time from the request to the work, beyond the agent's own work.
- Felt by the payer: fewer steps from nothing installed to a paid answer, counted by following the README on a clean Mac.

## What it never does
- It never says where the money is when it does not know. It says what the wallet and the agent told it, and what to do next: `tests/test_money_words.py`. An answer the wallet could not take to check, for its size, is said as that and not as a bad signature; a txid the wallet named for an earlier request of an action is said as that: `tests/test_exact_statements.py`.
- A run that fails never makes a second payment to cure it. A request already served or refunded is settled: buying it again is a new purchase.
- It sets no price limit of its own: what may be spent is for the user's wallet to allow, and what one call may cost for the cap the payer gives. A budget over several calls is held by the skill's words, not by the helper, whose cap bounds one call: Claude makes the calls one at a time, each begun after the last has ended, and passes on each what is left of it (`skills/x402/SKILL.md`).
- The skill tells Claude never to publish a prepared transaction on its own: it shows the cost and asks the user first (`skills/x402/SKILL.md`).
