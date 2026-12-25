"""End-to-end UHRP file upload over BRC-31 auth + BRC-29 payment.

The default server is ``bsv-storage``, resolved through the x402agency registry.
POST /upload pays for a presigned R2 PUT URL; PUT sends the file bytes with
all required headers. The registry-hosted manifest supplies the public files
URL, separate from the R2 S3 endpoint. Protocol-compatible servers may use
an explicit ``public_base`` override instead.

A PAID UPLOAD WHOSE FILE DID NOT ARRIVE leads back to its payment: the place the
paid answer named is in the payment's record before any of the file is sent, and
whatever stops the sending, the stop names the payment, the record and the one
command that sends the file there again (``retry_upload``: it cannot pay).  Once the
file is stored the record keeps what its result needs (``_result``), and a plain
`upload` of the file gives that result until the caller has it (``given``).
"""

from __future__ import annotations

import hashlib
import html
import json
import mimetypes
import os
import re
import threading
import time
import urllib.parse

import requests

from lib import registry
from lib.channels import fmt, joined, library_unsaid, own, say
from pathlib import Path

from lib import payment, payment_status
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


def given(result: dict) -> None:
    """The caller has ``result`` (an entry point has written it): the same `upload` is a
    new purchase from here on.  A result the run did not finish, or with no address, is
    not whole: the record goes on giving it."""
    if result.get("record") and result.get("publicURL") and "upload" not in result:
        payment.result_given(Path(result["record"]))


# What a stop carries on the data channel beside its message: the last two are the price a
# door quoted and the cap it was above (payment._over_cap).
STOP_FIELDS = ("refund_links", "upload", "action", "quoted_sats", "max_sats")


def stop_fields(exc) -> dict:
    """What a stop carries on the data channel beside its message."""
    return {key: getattr(exc, key) for key in STOP_FIELDS if getattr(exc, key, None)}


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
    max_sats: int | None = None,
) -> dict:
    """Upload ``file_path`` to a UHRP storage ``server`` and return its URL.

    ``server`` may be a registry name (e.g. ``bsv-storage``) or a full URL.
    Returns a dict with ``publicURL`` (or ``None`` + a ``note`` when it can't
    be derived), the ``objectKey``, sats paid, when the hosting ends, the payment's
    ``record`` and a verify result.  Until ``given(result)`` is called, the same upload
    gives this result again and pays nothing.  ``max_sats``: a cap on the price of the
    upload's own payment, as ``paid_request`` takes it.
    """
    if not os.path.isfile(file_path):
        raise UploadError(fmt("file not found: {}", file_path))

    with open(file_path, "rb") as stream:
        data = stream.read()
    base = registry.resolve(server).rstrip("/")
    # What sending the file again needs, kept in the payment's record.
    facts = {"file": os.path.abspath(file_path), "sha256": hashlib.sha256(data).hexdigest(),
             "size": len(data),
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
                            request_tag="file-sha256:" + facts["sha256"], upload=facts,
                            max_sats=max_sats)
    except PaymentError as exc:
        stop = UploadError(fmt("/upload stopped: {}", exc))
        for key in ("upload", "quoted_sats", "max_sats"):
            setattr(stop, key, getattr(exc, key, None))
        raise _carried(stop, exc) from exc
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

    kept = _kept(record)
    if "stored_at" in kept:
        # Stored by an earlier run that did not give its result.
        result = _result({**kept, "public_base": facts["public_base"] or kept["public_base"]},
                         record, verify)
    else:
        try:
            answer = resp.json()
        except ValueError:
            raise _stop(fmt("/upload returned non-JSON: {}", resp.text), record, txid) from None
        # This run's names for the file, with the time the record says it was paid for.
        slot = payment.upload_slot(answer, {
            **facts, "paid_at": kept.get("paid_at", time.time()),
            "public_base": facts["public_base"] or kept.get("public_base")})
        if slot is None:
            raise _stop(fmt("/upload response missing uploadURL: {}", json.dumps(answer)),
                        record, txid)
        result = _send_file(slot, data, record, verify, txid)

    # As `pay`'s answer: a refund taken in or saved beside it, and the links its record keeps.
    if getattr(resp, "refund_result", None):
        result["refund"] = resp.refund_result
    if getattr(resp, "refund_links", None):
        result["refund_links"] = resp.refund_links
        result["message"] = str(fmt("{}{} {}", own(state.get("message") or ""),
                                    own(payment._stop_mark(state.get("message") or "")),
                                    own(result["message"]))).strip()
    return _dated(result, resp.paid_when) if hasattr(resp, "paid_when") else result


def _dated(result: dict, when: tuple) -> dict:
    """A result of an earlier payment says when it was made (``when``: payment.paid_when), as
    `pay`'s answer does (payment._dated)."""
    fields, at = when
    said = payment.words(payment.HELPER, "earlier_payment", at)
    result.update(fields)
    if said not in result["message"]:           # it can hold the paid answer's own message
        result["message"] = str(fmt("{}. {}", said, own(result["message"])))
    return result


def _given_later(result: dict, record: dict) -> dict:
    """What `retry-upload` gives: always an earlier payment's, said on stderr as for `pay`."""
    when = payment.paid_when(record)
    say("{}.", payment.words(payment.HELPER, "earlier_payment", when[1]))
    return _dated(result, when)


def unsaid(message: str) -> str:
    """A result's message, less the sentence stderr has already: when it was paid for."""
    dated = message.startswith(payment.words(payment.HELPER, "earlier_payment", own("")))
    return message.split(". ", 1)[1] if dated else message


def _kept(record: Path | None) -> dict:
    """What a payment's record keeps of its upload ({} when it cannot be read)."""
    try:
        kept = json.loads(record.read_text())["upload"]
    except (AttributeError, OSError, ValueError, KeyError, TypeError):
        return {}
    return kept if isinstance(kept, dict) else {}


def retry_upload(path: str | Path, verify: bool = True) -> dict:
    """Send a paid upload's file again to the place its payment bought, from its record;
    a file already stored is not sent again, and its result is given from the record.

    Never pays: it reads the record and PUTs the file.  It stops, with what to do,
    when the place has expired and the file is not there, when the paid answer named
    none, or when the file is not the one that was paid for.  Returns what
    ``do_upload`` returns.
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
    if "stored_at" in facts or found_stored(record, path):
        return _given_later(_result(record["upload"], path, verify), record)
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
        return _given_later(_send_file(facts, data, path, verify, record.get("txid")), record)
    except UploadError as exc:
        raise _carried(exc, _links_of(record))


def _links_of(record: dict) -> UploadError:
    """A record's refund links, as ``_carried`` reads an ending's."""
    holder = UploadError()
    holder.refund_links = payment.refund_links(record)
    return holder


def _send_file(slot: dict, data: bytes, record: Path | None, verify: bool,
               txid=None) -> dict:
    """PUT the bytes to ``slot`` (payment.upload_slot) and say where they are served.
    Whatever stops the sending is a stop that leads back to the payment (_stop)."""
    upload_url = slot["uploadURL"]
    storage_host = urllib.parse.urlparse(upload_url).netloc
    # requiredHeaders are part of the storage signature and MUST be sent
    # verbatim. Content-Type is unsigned but sets the served MIME type.
    headers = {**slot["requiredHeaders"], "Content-Type": slot["content_type"]}
    try:
        # No redirect is followed: only the storage's own answer says the file is stored.
        with library_unsaid():
            put = requests.put(upload_url, data=data, headers=headers, timeout=180,
                               allow_redirects=False)
    except (Exception, KeyboardInterrupt) as exc:
        # The error's own words can hold the signed address: its kind only.
        return _found_or_stop(fmt("PUT to storage at {} stopped before storage answered ({})",
                                  payment.named_host(storage_host), own(type(exc).__name__)),
                              record, verify, txid)
    if put.status_code not in (200, 201):
        return _found_or_stop(fmt("PUT to storage failed: HTTP {}{}", put.status_code,
                                  _storage_said(put.text, upload_url)), record, verify, txid)
    return _result(payment.slot_stored(record, slot), record, verify)


def _storage_said(text: str, upload_url: str) -> own:
    """What is said of storage's error answer: its code and its message, when ``text`` is
    storage's error in XML (``<Error>``) or JSON (``code``, ``message``, or those in
    ``error``), without the signed address's query, signature or credential.  Nothing of
    any other answer."""
    if re.match(r"\s*(?:<\?xml[^>]*>\s*)?<Error[\s>]", text):
        found = [re.search(f"<{name}>([^<]*)</{name}>", text) for name in ("Code", "Message")]
        fields = [field and field.group(1) for field in found]
    else:
        try:
            body = json.loads(text)
        except (ValueError, RecursionError):
            body = None
        body = body if isinstance(body, dict) else {}
        body = body["error"] if isinstance(body.get("error"), dict) else body
        fields = [body.get("code"), body.get("message")]
    query = urllib.parse.urlparse(upload_url).query
    signed = {query or upload_url}
    for name, _, value in (pair.partition("=") for pair in query.split("&")):
        if value and name.lower().endswith(("signature", "credential")):
            signed |= {value, urllib.parse.unquote(value)}
    unsaid = re.compile("|".join(map(re.escape, sorted(signed, key=len, reverse=True))), re.I)
    said = [unsaid.sub("...", html.unescape(str(field))) for field in fields
            if isinstance(field, (str, int))]
    return fmt(": {}", joined(": ", said)) if said else own("")


def _found_or_stop(lead: str, path: Path | None, verify: bool, txid) -> dict:
    """A send that did not finish: the stop, unless its place has expired meanwhile and
    the file is found there."""
    record = {"upload": _kept(path)}
    if record["upload"] and found_stored(record, path):
        return _result(record["upload"], path, verify)
    raise _stop(lead, path, txid)


def _public_url(stored: dict) -> str | None:
    url, base = stored["object_url"], stored["public_base"]
    return _derive_public_url(url, _object_key(url), base,
                              None if base else _fetch_manifest(stored["server"]))


def _serves(url: str, size: int, sha256: str) -> bool:
    """``url`` answers 200 with exactly these bytes; nothing is read past ``size``."""
    answer = requests.get(url, timeout=25, stream=True)
    try:
        if answer.status_code != 200:
            return False
        seen, digest = 0, hashlib.sha256()
        for piece in answer.iter_content(65536):
            seen += len(piece)
            if seen > size:
                return False
            digest.update(piece)
        return digest.hexdigest() == sha256
    finally:
        answer.close()


def found_stored(record: dict, path: Path) -> bool:
    """A place whose address has expired, its hosting not over, the file not known stored:
    one look at the file's public address (free).  True: the bytes there are the file's own,
    by the record's size and sha256, and ``record`` and its file now say so.  The whole look
    has the bound of one question to a door (``ASK_TIMEOUT``): past it, not found."""
    kept = record["upload"]
    if (payment.slot_of(record, time.time()) != "slot-expired" or "stored_at" in kept
            or kept["hosted_until"] is not None and time.time() >= kept["hosted_until"]):
        return False
    found = []

    def look():
        try:
            url = _public_url({**kept, "object_url": payment.unsigned(kept["uploadURL"])})
            found.append(url is not None and _serves(url, kept["size"], kept["sha256"]))
        except Exception:
            pass                                        # not found
    # Each read has its own timeout, and a server can answer a byte at a time: a look still
    # running at its bound is left behind.
    looking = threading.Thread(target=look, daemon=True)
    looking.start()
    looking.join(payment_status.ASK_TIMEOUT)
    if not any(found):
        return False
    record["upload"] = payment.slot_stored(path, kept)
    return True


def _result(stored: dict, record: Path | None, verify: bool) -> dict:
    """A stored file's result, from what its record keeps (payment.slot_stored).  An
    interrupt in here ends with what is known, the record and the command that gives the
    result again."""
    object_key = _object_key(stored["object_url"])
    ends = stored["hosted_until"]
    interrupted, public_url = False, None
    try:
        public_url = _public_url(stored)
    except KeyboardInterrupt:
        interrupted = True
    result: dict = {
        "status": "success",
        "publicURL": public_url,
        "objectKey": object_key,
        "amountSats": stored["amount"],
        "fileSize": stored["size"],
        "contentType": stored["content_type"],
        "retentionMinutes": stored["retention_minutes"],
        "hostedUntil": None if ends is None else time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                               time.gmtime(ends)),
        "storageHost": urllib.parse.urlparse(stored["object_url"]).netloc,
        "record": str(record) if record else None,
    }
    if record:
        payment.got_again_by(record, "retry-upload")
    if public_url is None and not interrupted:
        result["note"] = (
            "Uploaded, but the public URL can't be auto-derived: this server "
            "stores to an R2 S3 endpoint whose public domain is separate. "
            "Run the same upload again with --public-base <https://your-r2.dev-or-custom-domain> "
            "to print this stored file's browsable URL; it is not uploaded again. "
            f"Object key: {object_key}"
        )
    elif verify and not interrupted:
        try:
            g = requests.get(public_url, timeout=25)
            result["verified"] = g.status_code == 200
            result["verifyStatus"] = g.status_code
        except (Exception, KeyboardInterrupt) as exc:  # the file is stored: report it
            result["verified"] = False
            result["verifyError"] = str(exc) or type(exc).__name__
            interrupted = isinstance(exc, KeyboardInterrupt)
    said = [fmt("The hosting of this file {} {}.", own("ends" if ends is None or
                time.time() < ends else "ended"), payment._at(ends))]
    if interrupted and record:
        command = payment._recovery_command(record, "retry-upload")
        result["upload"] = {"record": str(record), "command": str(command)}
        said.append(fmt("The file is stored, and the run was interrupted after that. Record: {}. "
                        "{}", own(record), payment.words(payment.NEXT, "read_result", command)))
    result["message"] = str(joined(" ", said))
    return result
