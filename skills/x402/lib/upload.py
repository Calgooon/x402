"""End-to-end UHRP file upload over BRC-31 auth + BRC-29 payment.

The default server is ``bsv-storage``, resolved through the x402agency registry.
POST /upload pays for a presigned R2 PUT URL; PUT sends the file bytes with
all required headers. The registry-hosted manifest supplies the public files
URL, separate from the R2 S3 endpoint. Protocol-compatible servers may use
an explicit ``public_base`` override instead.

A PAID UPLOAD WHOSE FILE DID NOT ARRIVE leads back to its payment: the place the
paid answer named is in the payment's record before any of the file is sent, and
whatever stops the sending, the stop names the payment, the record and the one
command that sends the file there again (``retry_upload``: it cannot pay).
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import time
import urllib.parse

import requests

from lib import registry
from lib.channels import fmt, own
from pathlib import Path

from lib import payment
from lib.payment import paid_request, PaymentError

# A year, in minutes (UHRP retention is expressed in minutes; 525600 = 365d).
DEFAULT_RETENTION_MINUTES = 525_600
DEFAULT_STORAGE_SERVER = "bsv-storage"


class UploadError(Exception):
    """Raised when any step of the UHRP upload fails.  ``refund_links``: the links the
    paid /upload's record keeps (claim_id, owed_url), as on `pay`'s stop.  ``upload``:
    a paid upload's record and the command that sends its file again (None: none can)."""
    refund_links = None
    upload = None


def stop_fields(exc) -> dict:
    """What a stop carries on the data channel beside its message."""
    return {key: getattr(exc, key) for key in ("refund_links", "upload")
            if getattr(exc, key, None)}


def _carried(error: UploadError, ending) -> UploadError:
    """``error`` ends as `pay` ends (README, "Every ending"): the refund links the paid
    /upload's ending carries (a stop's or an answer's) on the data channel, and in the
    message."""
    links = getattr(ending, "refund_links", None)
    if links:
        error.refund_links = links
        said = str(error)
        line = payment._door_routes_line({"door_routes": links})
        if str(line) not in said:
            said = said.rstrip()
            error.args = (fmt("{}{} {}", own(said), own(payment._stop_mark(said)), line),)
    return error


def _guess_content_type(path: str) -> str:
    ct, _ = mimetypes.guess_type(path)
    return ct or "application/octet-stream"


def _fetch_manifest(server: str) -> dict | None:
    """Best-effort fetch of the server's x402 discovery manifest.

    Used only to read ``publicUrlFormat`` for public-URL derivation. Servers
    that gate or omit discovery (e.g. an R2 worker that 401s ``/.well-known``)
    simply yield ``None`` and we fall back to other derivation rules.
    """
    try:
        info_url = registry.resolve_x402_info(server)
        resp = requests.get(info_url, timeout=15)
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        pass
    return None


def _object_key(upload_url: str) -> str:
    """Extract the storage object key (``cdn/<id>``) from a presigned URL.

    The presigned path is ``/<bucket>/<key...>``; the key is everything after
    the first (bucket) segment. Matches both GCS (``/prod-uhrp/cdn/<id>``) and
    R2 (``/uhrp-prod/cdn/<id>``).
    """
    path = urllib.parse.urlparse(upload_url).path.lstrip("/")
    parts = path.split("/", 1)
    return parts[1] if len(parts) > 1 else path


def _derive_public_url(
    upload_url: str, object_key: str, public_base: str | None, manifest: dict | None
) -> str | None:
    # 1. Explicit override always wins.
    if public_base:
        return public_base.rstrip("/") + "/" + object_key
    # 2. Discovery manifest's publicUrlFormat (the registry advertises this).
    if isinstance(manifest, dict):
        url_format = manifest.get("publicUrlFormat")
        pattern = url_format.get("pattern") if isinstance(url_format, dict) else url_format
        if isinstance(pattern, str):
            for placeholder in ("{id}", "{base58id}"):
                if placeholder in pattern:
                    return pattern.replace(placeholder, object_key.rsplit("/", 1)[-1])
    # 3. Strip the query off the presigned URL. Correct when the storage
    #    endpoint IS the public domain (public storage buckets).
    parsed = urllib.parse.urlparse(upload_url)
    if "r2.cloudflarestorage.com" in parsed.netloc:
        # R2's S3 API host is never public — caller must supply public_base.
        return None
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


def _stop(lead: str, record_path: Path | None, txid=None) -> UploadError:
    """``lead`` as the stop; after a payment, with the record's money sentence
    (payment._money, the same function every stop uses, so what to do follows the
    record), its path, and, while the place it paid for takes the file, the command."""
    if record_path is None:
        return UploadError(lead)
    try:
        record = json.loads(record_path.read_text())
        slot = payment.slot_of(record, time.time())
        money = payment._money(record)
    except (OSError, ValueError, AttributeError, TypeError, KeyError):
        slot, record = None, None
        money = fmt("{}. {}.", payment.words(payment.HELPER, "unread", txid),
                    payment.words(payment.NEXT, "read_record", own(record_path)))
    error = UploadError(fmt("{}. {} Record: {}.", lead, money, own(record_path)))
    if slot == "slot":
        command = payment._recovery_command(record_path, "retry-upload")
        error = UploadError(fmt("{} {}", error, payment.words(payment.NEXT, "send_file", command)))
        error.upload = {"record": str(record_path), "command": str(command)}
    elif slot is not None or record is None:
        error.upload = {"record": str(record_path), "command": None}
    return error


def do_upload(
    file_path: str,
    server: str = DEFAULT_STORAGE_SERVER,
    retention_minutes: int = DEFAULT_RETENTION_MINUTES,
    public_base: str | None = None,
    verify: bool = True,
    pay_again: bool = False,
) -> dict:
    """Upload ``file_path`` to a UHRP storage ``server`` and return its URL.

    ``server`` may be a registry name (e.g. ``bsv-storage``) or a full URL.
    Returns a dict with ``publicURL`` (or ``None`` + a ``note`` when it can't
    be derived), the ``objectKey``, sats paid, and a verify result.
    """
    if not os.path.isfile(file_path):
        raise UploadError(fmt("file not found: {}", file_path))

    with open(file_path, "rb") as stream:
        data = stream.read()
    base = registry.resolve(server).rstrip("/")
    # What sending the file again needs, kept in the payment's record.
    facts = {"file": os.path.abspath(file_path), "sha256": hashlib.sha256(data).hexdigest(),
             "content_type": _guess_content_type(file_path), "server": server,
             "retention_minutes": int(retention_minutes), "public_base": public_base}

    # ── Step 1: paid POST /upload (compact JSON for BRC-103/104 signing) ──────
    body = json.dumps(
        {"fileSize": len(data), "retentionPeriod": int(retention_minutes)},
        separators=(",", ":"),
    )
    try:
        # Another file of the same size is another request: the key carries its sha256.
        resp = paid_request("POST", f"{base}/upload", body=body, pay_again=pay_again,
                            request_tag="file-sha256:" + facts["sha256"], upload=facts)
    except PaymentError as exc:
        raise _carried(UploadError(fmt("/upload stopped: {}", exc)), exc) from exc
    try:
        return _after_paid(resp, data, facts, base, verify)
    except UploadError as exc:
        raise _carried(exc, resp)


def _after_paid(resp, data: bytes, facts: dict, base: str, verify: bool) -> dict:
    """What follows /upload's answer: every ending carries its refund links (_carried)."""
    state = getattr(resp, "payment_state", None) or {}
    record = Path(state["record"]) if state.get("record") else None
    txid = state.get("txid")
    if resp.status_code != 200 and record:
        # A payment was made and presented: what to do follows the record's state.
        raise _stop(payment.words(payment.DOOR, "upload", (
            payment.named_host(urllib.parse.urlparse(base).netloc), resp.status_code, resp.text,
            time.time())), record, txid)
    if resp.status_code == 413:
        raise UploadError(
            "/upload answered HTTP 413 to the request before the 402: the request exceeds "
            "this server's request/header size limit."
        )
    if resp.status_code != 200:
        raise UploadError(fmt("/upload failed: HTTP {}: {}", resp.status_code,
                              payment._quoted(resp.text)))

    try:
        answer = resp.json()
    except ValueError:
        raise _stop(fmt("/upload returned non-JSON: {}", resp.text), record, txid) from None
    slot = payment.upload_slot(answer)
    if slot is None:
        raise _stop(fmt("/upload response missing uploadURL: {}", json.dumps(answer)), record,
                    txid)
    result = _send_file(slot, facts, data, record, verify, txid)

    # As `pay`'s answer: a refund taken in or saved beside it, and the links its record keeps.
    if getattr(resp, "refund_result", None):
        result["refund"] = resp.refund_result
    if getattr(resp, "refund_links", None):
        result["refund_links"] = resp.refund_links
        result["message"] = state.get("message")
    return result


def retry_upload(path: str | Path, verify: bool = True) -> dict:
    """Send a paid upload's file again to the place its payment bought, from its record.

    Never pays: it reads the record and PUTs the file.  It stops, with what to do,
    when the place has expired, when the paid answer named none, or when the file is
    not the one that was paid for.  Returns what ``do_upload`` returns.
    """
    path = Path(path).expanduser()
    if not path.is_file() and payment.valid_txid(path.stem):    # closed since it was named
        path = payment._closed_dir() / path.name
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise UploadError(fmt("Could not read the record {} ({}).", own(path),
                              own(type(exc).__name__))) from exc
    facts = record.get("upload") if isinstance(record, dict) else None
    if not isinstance(facts, dict):
        raise UploadError(fmt("Record {} is not an upload's: it names no file.", own(path)))
    if "stored_at" in facts:
        raise UploadError(fmt("The file of record {} is already stored ({}).", own(path),
                              payment._at(facts["stored_at"])))
    if payment.slot_of(record, time.time()) != "slot":
        raise _carried(_stop(fmt("Nothing was uploaded"), path, record.get("txid")),
                       _links_of(record))
    try:
        data = Path(facts["file"]).read_bytes()
    except (OSError, KeyError, TypeError) as exc:
        raise _carried(_stop(fmt("Could not read the file {} ({})", str(facts.get("file")),
                                 own(type(exc).__name__)), path, record.get("txid")),
                       _links_of(record)) from exc
    if hashlib.sha256(data).hexdigest() != facts.get("sha256"):
        raise _carried(_stop(fmt("{} is not the file this record is for: its bytes have changed",
                                 facts["file"]), path, record.get("txid")), _links_of(record))
    try:
        return _send_file(facts, facts, data, path, verify, record.get("txid"))
    except UploadError as exc:
        raise _carried(exc, _links_of(record))


def _links_of(record: dict) -> UploadError:
    """A record's refund links, as ``_carried`` reads an ending's."""
    holder = UploadError()
    holder.refund_links = payment.refund_links(record)
    return holder


def _send_file(slot: dict, facts: dict, data: bytes, record: Path | None, verify: bool,
               txid=None) -> dict:
    """PUT the bytes to ``slot`` (payment.upload_slot) and say where they are served.
    Whatever stops the sending is a stop that leads back to the payment (_stop)."""
    upload_url = slot["uploadURL"]
    storage_host = urllib.parse.urlparse(upload_url).netloc
    # requiredHeaders are part of the storage signature and MUST be sent
    # verbatim. Content-Type is unsigned but sets the served MIME type.
    headers = {**slot["requiredHeaders"], "Content-Type": facts["content_type"]}
    try:
        put = requests.put(upload_url, data=data, headers=headers, timeout=180)
    except (Exception, KeyboardInterrupt) as exc:
        # The error's own words can hold the signed address: its kind only.
        raise _stop(fmt("PUT to storage at {} stopped before storage answered ({})",
                        payment.named_host(storage_host), own(type(exc).__name__)),
                    record, txid) from exc
    if put.status_code not in (200, 201):
        raise _stop(fmt("PUT to storage failed: HTTP {}: {}", put.status_code, put.text),
                    record, txid)
    if record:
        payment.slot_stored(record)

    object_key = _object_key(upload_url)
    public_url = _derive_public_url(upload_url, object_key, facts["public_base"],
                                    _fetch_manifest(facts["server"]))
    result: dict = {
        "status": "success",
        "publicURL": public_url,
        "objectKey": object_key,
        "amountSats": slot["amount"],
        "fileSize": len(data),
        "contentType": facts["content_type"],
        "retentionMinutes": facts["retention_minutes"],
        "storageHost": storage_host,
    }

    if public_url is None:
        result["note"] = (
            "Uploaded, but the public URL can't be auto-derived: this server "
            "stores to an R2 S3 endpoint whose public domain is separate. "
            "Re-run with --public-base <https://your-r2.dev-or-custom-domain> "
            f"to print the browsable URL. Object key: {object_key}"
        )
    elif verify:
        try:
            g = requests.get(public_url, timeout=25)
            result["verified"] = g.status_code == 200
            result["verifyStatus"] = g.status_code
        except (Exception, KeyboardInterrupt) as exc:  # the file is stored: report it
            result["verified"] = False
            result["verifyError"] = str(exc)
    return result
