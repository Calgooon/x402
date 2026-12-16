"""Refund handling: parse and internalize server-to-client refund payments."""
from __future__ import annotations

import base64
import logging
import sys
import time
from lib.channels import raw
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
    if refund.get("already_refunded"):
        log.info("Refund already issued: txid=%s", refund.get("txid"))
        return None
    required = ["transaction", "derivationPrefix", "derivationSuffix",
                "senderIdentityKey", "satoshis", "txid"]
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


def process_refund(refund):
    """Internalize a refund transaction into the client's wallet."""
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
    return result


def import_served_refund(response):
    """Import a refund carried in any SIGNED served body (issue #8).

    A door marks a deferred refund delivered once it has served it (for
    example on a ``/status`` poll), so whichever command read that body must
    import it, ``auth`` as well as ``pay``.  Returns ``None`` when the body
    carries no importable refund, else a summary dict.  An unsigned body is
    never trusted with a refund.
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
        if result.get("accepted", False):
            return {"processed": True, "accepted": True,
                    "satoshis": refund.satoshis, "txid": refund.txid}
        failure = payment_words("WALLET", "refund_refused", time.time())
    except Exception as exc:
        log.error("Refund %s could not be imported: %s", refund.txid, exc)
        failure = payment_words("HELPER", "refund_failed", type(exc).__name__)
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
    summary = {"processed": False, "accepted": False, "error": failure,
               "satoshis": refund.satoshis, "txid": refund.txid}
    if not payment.valid_txid(refund.txid):
        summary["error"] += "; " + payment_words("HELPER", "refund_txid_bad")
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
    path = folder / f"refund-{raw(refund.txid)}.json"     # a checked 64-hex txid: data
    try:
        payment._ensure_dirs()
        payment._save_pending(record, path)
    except OSError as exc:
        payment.tell(payment_words("HELPER", "refund_unsaved", (path, exc, json.dumps({
                  "transaction": refund.transaction,
                  "derivationPrefix": refund.derivation_prefix,
                  "derivationSuffix": refund.derivation_suffix,
                  "senderIdentityKey": refund.sender_identity_key,
                  "satoshis": refund.satoshis, "txid": refund.txid})), cap=True))
        summary["error"] += (f"; the record could not be written to {path}; "
                             + payment_words("HELPER", "refund_printed"))
        return summary
    summary.update(path=str(path), command=payment._recovery_command(path, "import-refund"))
    log.error("Refund %s: %s. Saved: %s. Import by hand: %s",
              refund.txid, failure, path, summary["command"])
    return summary
