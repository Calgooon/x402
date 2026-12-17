"""Refund handling: parse and internalize server-to-client refund payments."""
from __future__ import annotations

import base64
import logging
import os
import sys
import time
from lib.channels import fmt, own, say
from lib.metanet import internalize_action

log = logging.getLogger(__name__)


class RefundInfo:
    """Parsed refund data from a server error response."""
    def __init__(self, transaction, derivation_prefix, derivation_suffix,
                 sender_identity_key, satoshis, txid):
        self.transaction = transaction
        self.derivation_prefix = derivation_prefix
        self.derivation_suffix = derivation_suffix
        self.sender_identity_key = sender_identity_key
        self.satoshis = satoshis
        self.txid = txid

    def __repr__(self):
        return f"RefundInfo(sats={self.satoshis}, txid={self.txid[:16]}...)"


def parse_refund(response_body):
    """Extract refund info from a server response body. Returns None if absent."""
    # Check both "refund" (error refunds) and "excessRefund" (partial token refunds)
    refund = response_body.get("refund") or response_body.get("excessRefund")
    if not refund or not isinstance(refund, dict):
        return None
    required = ["transaction", "derivationPrefix", "derivationSuffix",
                "senderIdentityKey", "satoshis", "txid"]
    if refund.get("already_refunded") and any(k not in refund for k in required):
        # The txid alone (1.1.8's shape) imports nothing.  A whole receipt, replayed or
        # not, goes to process_refund, which asks the wallet once for it.
        log.info("Refund already issued: txid=%s", refund.get("txid"))
        return None
    missing = [k for k in required if k not in refund]
    if missing:
        log.warning("Incomplete refund data, missing: %s", missing)
        return None
    return RefundInfo(
        transaction=refund["transaction"],
        derivation_prefix=refund["derivationPrefix"],
        derivation_suffix=refund["derivationSuffix"],
        sender_identity_key=refund["senderIdentityKey"],
        satoshis=refund["satoshis"],
        txid=refund["txid"],
    )


# What process_refund answers for a receipt this wallet identity already took in: the
# wallet is not asked; every caller reads it as a body that carried no refund.
TAKEN_BEFORE = {"accepted": True, "taken_before": True}


def process_refund(refund, *, ask_always: bool = False):
    """Internalize a refund transaction into the client's wallet.

    THE one way a receipt reaches the wallet, by every path (a paid answer's refund,
    a poll's, an owed link's, the status route's).  A refund this wallet identity
    already took in (``refund_taken``, under the name ``receipt_name`` reads from the
    transaction itself) is not asked again: ``TAKEN_BEFORE``.  A receipt with no such
    name is always asked, and noted never.  Only ``import-refund`` passes
    ``ask_always``: a wallet restored from a backup can take a refund in again."""
    name = receipt_name(refund)
    if not ask_always and name is not None and refund_taken(name):
        log.info("Refund txid=%s was taken in before: the wallet is not asked again", name[:16])
        return dict(TAKEN_BEFORE)
    tx_bytes = base64.b64decode(refund.transaction)
    log.info("Internalizing refund: %d sats, txid=%s", refund.satoshis, refund.txid[:16])
    result = internalize_action(
        tx_bytes=tx_bytes,
        outputs=[{
            "outputIndex": 0,
            "protocol": "wallet payment",
            "paymentRemittance": {
                "derivationPrefix": refund.derivation_prefix,
                "derivationSuffix": refund.derivation_suffix,
                "senderIdentityKey": refund.sender_identity_key,
            },
        }],
        description=f"Refund: {refund.satoshis} sats (txid: {refund.txid[:16]}...)",
    )
    log.info("Refund result: accepted=%s", result.get("accepted"))
    if result.get("accepted", False) and name is not None:
        _mark_taken(name)
    return result


def receipt_name(refund) -> str | None:
    """The name a receipt's note is kept under: the id of the transaction it carries, read
    from the bytes (the Atomic BEEF subject, present in the bundle and hashed from its
    own bytes), never the door's ``txid`` field alone.  None, and the wallet is always
    asked, when the transaction cannot be read or its id is not the receipt's ``txid``
    (so an honest receipt's name is its ``txid``, as notes written before were named)."""
    from lib.beef import BeefError, parse_beef
    try:
        bundle = parse_beef(base64.b64decode(refund.transaction, validate=True))
    except (BeefError, ValueError, TypeError):
        return None
    subject = bundle["atomic"]
    if subject is None or not any(tx["txid"] == subject and tx["raw"] is not None
                                  for tx in bundle["txs"]):
        return None
    return subject if str(refund.txid).lower() == subject else None


def _identity() -> str | None:
    """The identity key of the wallet this process talks to, or None when it cannot be read."""
    try:
        from lib.metanet import get_identity_key
        key = get_identity_key()
    except Exception:
        return None
    return key if isinstance(key, str) and key else None


def _taken_dir(identity: str):
    """Where this helper notes each refund txid the wallet of ``identity`` took in: one
    empty file each, in a folder of that identity's own (named as its sessions are, by a
    digest), so a receipt a door replays later is not imported again by that wallet."""
    import hashlib
    from lib import payment
    tag = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    return payment.PENDING_DIR.parent / "refunds" / tag


def refund_taken(txid) -> bool:
    """This wallet identity already took in refund ``txid`` (noted when it did, or a
    saved refund record of this identity imported by hand).  ``txid`` is a receipt's
    ``receipt_name``: the id its transaction's own bytes give.  An identity that cannot
    be read has taken nothing in: no refund is skipped on a guess."""
    from lib import payment
    identity = _identity()
    if identity is None or not payment.valid_txid(txid):
        return False
    try:
        if (_taken_dir(identity) / txid.lower()).exists():
            return True
        import json
        saved = payment.PENDING_DIR / f"refund-{txid}.json"
        if not saved.is_file():
            return False
        record = json.loads(saved.read_text())
        if not (isinstance(record, dict) and record.get("identity_key") == identity
                and record.get("refund_imported")):
            return False
        # The file is named by a door's txid: it counts only when the refund it holds
        # is that same transaction.
        body = json.loads(base64.b64decode(record["response"]["body"]))
        held = parse_refund(body) if isinstance(body, dict) else None
        return held is not None and receipt_name(held) == txid.lower()
    except (OSError, ValueError, TypeError, KeyError):
        return False


def _mark_taken(txid) -> None:
    from lib import payment
    identity = _identity()
    if identity is None or not payment.valid_txid(txid):
        return              # unnoted: a later replay is offered to the wallet again
    folder = _taken_dir(identity)
    try:
        folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        folder.mkdir(exist_ok=True, mode=0o700)
        os.close(os.open(folder / txid.lower(), os.O_CREAT | os.O_WRONLY, 0o600))
    except OSError:
        pass        # unnoted: a later replay is offered to the wallet again, which merges it


def import_served_refund(response, *, taken: bool = False):
    """Import a refund carried in any SIGNED served body (issue #8).

    A door marks a deferred refund delivered once it has served it (for
    example on a ``/status`` poll), so whichever command read that body must
    import it, ``auth`` as well as ``pay``.  Returns ``None`` when the body
    carries no importable refund, else a summary dict.  An unsigned body is
    never trusted with a refund.  ``taken``: a refund this wallet identity took in
    before answers ``TAKEN_BEFORE`` (not None), so the caller can tell it from no refund.
    """
    if getattr(response, "signature_verdict", None) != "signed":
        return None
    try:
        body = response.json()
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    refund = parse_refund(body)
    if refund is None:
        return None
    try:
        result = process_refund(refund)
        if result.get("taken_before"):
            return dict(TAKEN_BEFORE) if taken else None
        if result.get("accepted", False):
            return {"processed": True, "accepted": True,
                    "satoshis": refund.satoshis, "txid": refund.txid}
        failure = payment_words("WALLET", "refund_refused", time.time())
    except Exception as exc:
        log.error("Refund %s could not be imported: %s", refund.txid, exc)
        failure = payment_words("HELPER", "refund_failed", own(type(exc).__name__))
    # A door serves a deferred refund once: save it, so it can be imported later.
    return save_served_refund(response, refund, failure)


def payment_words(tag: str, form: str, x=None, cap: bool = False) -> str:
    """A clause of the helper's one registry (lib.payment.MONEY_CLAUSES)."""
    from lib import payment
    return payment.words(getattr(payment, tag), form, x, cap=cap)


def save_served_refund(response, refund, failure: str) -> dict:
    """Save a served refund the wallet did not take, with its import-refund command."""
    import json
    from lib import payment
    summary = {"processed": False, "accepted": False, "error": str(failure),
               "satoshis": refund.satoshis, "txid": refund.txid}
    if not payment.valid_txid(refund.txid):
        summary["error"] = str(fmt("{}; {}", failure, payment_words("HELPER", "refund_txid_bad")))
        return summary
    try:
        from lib.metanet import get_identity_key
        identity = get_identity_key()
    except Exception:
        identity = None
    record = {
        "state": "refund-not-imported", "refund_txid": refund.txid,
        "satoshis": refund.satoshis, "identity_key": identity,
        "url": getattr(response, "url", None),
        "response": {"status": response.status_code,
                     "body": base64.b64encode(response.content).decode("ascii")},
    }
    folder = payment.PENDING_DIR
    path = folder / f"refund-{refund.txid}.json"
    try:
        payment._ensure_dirs()
        payment._save_pending(record, path)
    except OSError as exc:
        # JSON-escaped (every control and non-ASCII character an escape, every string
        # in JSON's quotes): shown whole, so it can be imported by hand.
        say("{}", payment_words("HELPER", "refund_unsaved", (own(path), exc, own(json.dumps({
                  "transaction": refund.transaction,
                  "derivationPrefix": refund.derivation_prefix,
                  "derivationSuffix": refund.derivation_suffix,
                  "senderIdentityKey": refund.sender_identity_key,
                  "satoshis": refund.satoshis, "txid": refund.txid}))), cap=True))
        summary["error"] = str(fmt("{}; the record could not be written to {}; {}", failure,
                                   own(path), payment_words("HELPER", "refund_printed")))
        return summary
    command = payment._recovery_command(path, "import-refund")
    summary.update(path=str(path), command=str(command))
    log.error("Refund %s: %s. Saved: %s. Import by hand: %s",
              own(refund.txid), failure, own(path), command)   # a checked txid
    return summary
