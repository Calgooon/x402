"""Registry discovery must separate R2 uploads from public downloads."""
from __future__ import annotations
import pytest
import cli
from lib.upload import _derive_public_url


@pytest.mark.parametrize("url_format", [
    {"pattern": "https://files.example.com/cdn/{id}"},
    {"pattern": "https://files.example.com/cdn/{base58id}"},
    "https://files.example.com/cdn/{id}",
])
def test_public_download_uses_manifest_host(url_format):
    assert _derive_public_url(
        "https://example.r2.cloudflarestorage.com/bucket/cdn/sample?signature=private",
        "cdn/sample", None, {"publicUrlFormat": url_format},
    ) == "https://files.example.com/cdn/sample"


def test_upload_defaults_to_registry_storage():
    args = cli.build_parser().parse_args(["upload", "report.txt"])
    assert args.server == "bsv-storage"
    assert args.retention == 525600


def test_upload_keeps_explicit_server_and_retention():
    args = cli.build_parser().parse_args(["upload", "report.txt", "https://other.example", "180"])
    assert args.server == "https://other.example"
    assert args.retention == 180


def test_skill_helper_defaults_to_registry_storage(monkeypatch, capsys):
    import importlib.util
    import sys
    from pathlib import Path
    path = Path(__file__).parents[1] / "skills/x402/scripts/brc31_helpers.py"
    spec = importlib.util.spec_from_file_location("storage_helper", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []
    def upload(file_path, server, **kwargs):
        calls.append((file_path, server, kwargs))
        return {"status": "success"}
    monkeypatch.setattr(module, "do_upload", upload)
    monkeypatch.setattr(sys, "argv", ["helper", "upload", "report.txt"])
    module.main()
    assert calls == [("report.txt", "bsv-storage", {
        "retention_minutes": 525600, "public_base": None, "pay_again": False, "max_sats": None,
    })]
