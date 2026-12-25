"""Shared fixtures: an in-memory fake wallet and BRC-31 server.

No real wallet or network is touched. ``requests.post`` (wallet + handshake)
and ``requests.request`` (general messages) are replaced with fakes that route
by URL.
"""
from __future__ import annotations
import base64
import json
import os
import sys

import socket

import pytest

# No test reaches a socket: every connect is refused and counted, and a run with
# any connect fails (the count is printed at the end).  No wallet, no door, no
# public source is ever reached from the suite.
CONNECTS = []


def _refuse(self, address, *args, **kwargs):
    CONNECTS.append(address)
    raise ConnectionRefusedError(f"tests reach no socket (tried {address!r})")


def pytest_configure(config):
    socket.socket.connect = _refuse
    socket.socket.connect_ex = _refuse


def pytest_terminal_summary(terminalreporter):
    terminalreporter.write_line(f"socket connections attempted: {len(CONNECTS)}")


def pytest_sessionfinish(session, exitstatus):
    if CONNECTS:
        session.exitstatus = 1

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "skills", "x402"))

import requests  # noqa: E402

from lib import metanet, session as session_mod  # noqa: E402

def atomic_tx(seed: bytes) -> tuple[str, str]:
    """A refund's transaction as a door sends it: Atomic BEEF (BRC-95) of one transaction
    (no proof), base64, with that transaction's own txid."""
    import hashlib
    raw = (b"\x01\x00\x00\x00" + b"\x01" + hashlib.sha256(seed).digest() + b"\x00" * 4
           + b"\x00" + b"\xff" * 4 + b"\x01" + (3).to_bytes(8, "little") + b"\x00"
           + b"\x00" * 4)
    txid = hashlib.sha256(hashlib.sha256(raw).digest()).digest()[::-1]
    beef = ((0x01010101).to_bytes(4, "little") + txid[::-1] + (0xEFBE0001).to_bytes(4, "little")
            + b"\x00" + b"\x01" + raw + b"\x00")
    return base64.b64encode(beef).decode(), txid.hex()


KEY_A = "02" + "aa" * 32
KEY_B = "03" + "bb" * 32
SERVER_KEY = "02" + "5e" * 32
SERVER = "https://api.example.test"


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None):
        self.status_code = status_code
        self.ok = status_code < 400
        self.reason = "OK" if self.ok else "ERR"
        self._body = body
        self.text = json.dumps(body) if body is not None else ""
        self.headers = headers or {}

    def iter_content(self, chunk_size=1):
        yield self.text.encode("utf-8")

    def close(self):
        pass

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FileResponse(FakeResponse):
    """An address that serves these bytes, in pieces; ``read`` counts what was taken."""

    def __init__(self, content: bytes, status_code=200, piece=4):
        super().__init__(status_code)
        self.content, self.piece, self.read = content, piece, 0

    def iter_content(self, chunk_size=1):
        for at in range(0, len(self.content), self.piece):
            piece = self.content[at:at + self.piece]
            self.read += len(piece)
            yield piece


class FakeNet:
    """Routes wallet and server traffic; records every call."""

    def __init__(self):
        # wallet base URL -> identity key it reports
        self.wallets = {"http://localhost:3321": KEY_A, "http://localhost:3322": KEY_B}
        self.wallet_calls = []      # (url, params)
        self.handshakes = []        # identityKey sent in each initialRequest
        self.general = []           # (url, x-bsv-auth-identity-key)
        self.general_status = 200
        self._nonce = 0
        self.beef = {}              # txid -> what the public source answers (hex text)
        self.gets = []              # every GET (the public transaction source)

    def post(self, url, headers=None, json=None, data=None, timeout=None):
        for base, key in self.wallets.items():
            if url.startswith(base + "/"):
                self.wallet_calls.append((url, json))
                method = url[len(base) + 1:]
                if method == "getPublicKey":
                    return FakeResponse(body={"publicKey": key})
                if method == "createSignature":
                    return FakeResponse(body={"signature": [0x30, 0x06, 1, 2, 3, 4]})
                return FakeResponse(404, {"error": f"unknown {method}"})
        if url.endswith("/.well-known/auth"):
            req = __import__("json").loads(data)
            self.handshakes.append(req["identityKey"])
            self._nonce += 1
            server_nonce = base64.b64encode(bytes([self._nonce]) * 32).decode()
            return FakeResponse(body={
                "identityKey": SERVER_KEY,
                "initialNonce": server_nonce,
                "yourNonce": req["initialNonce"],
            })
        raise requests.ConnectionError(f"unexpected POST {url}")

    def get(self, url, timeout=None, **options):
        """The public transaction source: what ``beef`` holds for the txid, else 404."""
        self.gets.append(url)
        for txid, text in self.beef.items():
            if f"/tx/{txid}/" in url:
                answer = FakeResponse(200)
                answer.text = text
                return answer
        return FakeResponse(404)

    def request(self, method, url, headers=None, data=None, timeout=None, **options):
        self.general.append((url, headers.get("x-bsv-auth-identity-key")))
        return FakeResponse(self.general_status, {"ok": self.general_status == 200})


@pytest.fixture
def net(monkeypatch, tmp_path):
    fake = FakeNet()
    monkeypatch.setattr(requests, "post", fake.post)
    monkeypatch.setattr(requests, "request", fake.request)
    monkeypatch.setattr(requests, "get", fake.get)
    monkeypatch.setattr(session_mod, "SESSION_DIR", tmp_path / "sessions")
    monkeypatch.delenv("X402_WALLET_URL", raising=False)
    monkeypatch.delenv("METANET_URL", raising=False)
    monkeypatch.delenv("X402_MAX_SATS", raising=False)  # a test that wants a cap sets its own
    metanet.reset_identity_cache()
    yield fake
    metanet.reset_identity_cache()


@pytest.fixture
def use_wallet(monkeypatch):
    """Point the helper at a wallet URL, as a new process would."""
    def _use(url):
        monkeypatch.setenv("X402_WALLET_URL", url)
        metanet.reset_identity_cache()
    return _use
