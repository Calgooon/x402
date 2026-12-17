"""End-to-end UHRP file upload over BRC-31 auth + BRC-29 payment.

The default server is ``bsv-storage``, resolved through the x402agency registry.
POST /upload pays for a presigned R2 PUT URL; PUT sends the file bytes with
all required headers. The registry-hosted manifest supplies the public files
URL, separate from the R2 S3 endpoint. Protocol-compatible servers may use
an explicit ``public_base`` override instead.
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
    paid /upload's record keeps (claim_id, owed_url), as on `pay`'s stop."""
    refund_links = None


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
    if manifest:
        url_format = manifest.get("publicUrlFormat") or {}
        pattern = url_format if isinstance(url_format, str) else url_format.get("pattern")
        if pattern:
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


def _after_upload(resp, record_path: Path, host: str) -> str:
    """A non-200 /upload after a payment was presented: the door's words, then the
    record's money sentence (payment._money, the same function every stop uses),
    so the instruction follows the record's state (a refund, a stop, a resume)."""
    lead = payment.words(payment.DOOR, "upload", (host, resp.status_code, resp.text, time.time()))
    return _after_payment(lead, record_path)


def _after_payment(lead: str, record_path: Path) -> str:
    """``lead``, then the record's money sentence and the record's path."""
    try:
        record = json.loads(record_path.read_text())
    except (OSError, ValueError):
        return fmt("{}. {}.", lead, payment.words(payment.NEXT, 'read_record', own(record_path)))
    return fmt("{}. {} Record: {}.", lead, payment._money(record), own(record_path))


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

    data = open(file_path, "rb").read()
    file_size = len(data)
    base = registry.resolve(server).rstrip("/")
    content_type = _guess_content_type(file_path)

    # ── Step 1: paid POST /upload (compact JSON for BRC-103/104 signing) ──────
    body = json.dumps(
        {"fileSize": file_size, "retentionPeriod": int(retention_minutes)},
        separators=(",", ":"),
    )
    try:
        # Another file of the same size is another request: the key carries its sha256.
        resp = paid_request("POST", f"{base}/upload", body=body, pay_again=pay_again,
                            request_tag="file-sha256:" + hashlib.sha256(data).hexdigest())
    except PaymentError as exc:
        raise _carried(UploadError(fmt("/upload stopped: {}", exc)), exc) from exc
    try:
        return _after_paid(resp, data, file_size, content_type, base, server, retention_minutes,
                           public_base, verify)
    except UploadError as exc:
        raise _carried(exc, resp)


def _after_paid(resp, data: bytes, file_size: int, content_type: str, base: str, server: str,
                retention_minutes: int, public_base: str | None, verify: bool) -> dict:
    """What follows /upload's answer: every ending carries its refund links (_carried)."""
    state = getattr(resp, "payment_state", None) or {}
    record = state.get("record")
    if resp.status_code != 200 and record:
        # A payment was made and presented: what to do follows the record's state.
        raise UploadError(_after_upload(resp, Path(record),
                                        payment.named_host(urllib.parse.urlparse(base).netloc)))
    if resp.status_code == 413:
        raise UploadError(
            "/upload answered HTTP 413 to the request before the 402: the request exceeds "
            "this server's request/header size limit."
        )
    if resp.status_code != 200:
        raise UploadError(fmt("/upload failed: HTTP {}: {}", resp.status_code,
                              payment._quoted(resp.text)))

    try:
        j = resp.json()
    except Exception as exc:
        raise UploadError(fmt("/upload returned non-JSON: {}", payment._quoted(resp.text))) from exc

    upload_url = j.get("uploadURL") if isinstance(j, dict) else None
    if not upload_url:
        missing = fmt("/upload response missing uploadURL: {}", payment._quoted(json.dumps(j)))
        if record:              # the payment was presented and answered: what to do follows it
            raise UploadError(_after_payment(missing, Path(record)))
        raise UploadError(missing)
    required_headers = j.get("requiredHeaders") or {}
    amount = j.get("amount")
    object_key = _object_key(upload_url)

    # ── Step 2: PUT the bytes straight to the presigned storage URL ───────────
    # requiredHeaders are part of the storage signature and MUST be sent
    # verbatim. Content-Type is unsigned but sets the served MIME type.
    put_headers = dict(required_headers)
    put_headers["Content-Type"] = content_type
    put = requests.put(upload_url, data=data, headers=put_headers, timeout=180)
    if put.status_code not in (200, 201):
        failed = fmt("PUT to storage failed: HTTP {}: {}", put.status_code, put.text)
        if record:              # the payment was presented and answered: what to do follows it
            raise UploadError(_after_payment(failed, Path(record)))
        raise UploadError(failed)

    # ── Step 3: derive (and optionally verify) the public URL ─────────────────
    manifest = _fetch_manifest(server)
    public_url = _derive_public_url(upload_url, object_key, public_base, manifest)

    result: dict = {
        "status": "success",
        "publicURL": public_url,
        "objectKey": object_key,
        "amountSats": amount,
        "fileSize": file_size,
        "contentType": content_type,
        "retentionMinutes": int(retention_minutes),
        "storageHost": urllib.parse.urlparse(upload_url).netloc,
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
        except Exception as exc:  # noqa: BLE001 - report, don't crash
            result["verified"] = False
            result["verifyError"] = str(exc)

    # As `pay`'s answer: a refund taken in or saved beside it, and the links its record keeps.
    if getattr(resp, "refund_result", None):
        result["refund"] = resp.refund_result
    if getattr(resp, "refund_links", None):
        result["refund_links"] = resp.refund_links
        result["message"] = state.get("message")
    return result
