import hashlib

import pytest
import requests

import download_tools


class FakeResponse:
    def __init__(self, content=b"", status_code=206, headers=None, text=""):
        self.content = content
        self.status_code = status_code
        self.headers = headers or {}
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def range_response(data, start, total, status=206, content_range=None):
    end = start + len(data) - 1
    return FakeResponse(
        data,
        status_code=status,
        headers={
            "Content-Range": content_range
            if content_range is not None
            else f"bytes {start}-{end}/{total}"
        },
    )


def test_valid_cached_part_is_reused_without_network(tmp_path, monkeypatch):
    monkeypatch.setattr(download_tools, "ROOT", tmp_path)
    payload = b"good"
    partdir = tmp_path / "tools" / "archive.bin.parts"
    partdir.mkdir(parents=True)
    (partdir / "0").write_bytes(payload)
    (partdir / "0.sha256").write_text(digest(payload) + "\n", encoding="ascii")

    def unexpected_request(*args, **kwargs):
        raise AssertionError("valid cached part should not be downloaded again")

    monkeypatch.setattr(download_tools.requests, "get", unexpected_request)
    result = download_tools.download("https://example.invalid/archive", "archive.bin", 4, digest(payload))

    assert result.read_bytes() == payload


def test_same_size_corrupt_cached_part_is_redownloaded(tmp_path, monkeypatch):
    monkeypatch.setattr(download_tools, "ROOT", tmp_path)
    payload = b"good"
    partdir = tmp_path / "tools" / "archive.bin.parts"
    partdir.mkdir(parents=True)
    (partdir / "0").write_bytes(b"evil")
    (partdir / "0.sha256").write_text(digest(payload) + "\n", encoding="ascii")
    calls = []

    def get(url, headers, timeout):
        calls.append(headers["Range"])
        return range_response(payload, 0, len(payload))

    monkeypatch.setattr(download_tools.requests, "get", get)
    result = download_tools.download("https://example.invalid/archive", "archive.bin", 4, digest(payload))

    assert calls == ["bytes=0-3"]
    assert result.read_bytes() == payload
    assert (partdir / "0.sha256").read_text(encoding="ascii").strip() == digest(payload)


def test_missing_sidecar_forces_cached_part_redownload(tmp_path, monkeypatch):
    monkeypatch.setattr(download_tools, "ROOT", tmp_path)
    payload = b"good"
    partdir = tmp_path / "tools" / "archive.bin.parts"
    partdir.mkdir(parents=True)
    (partdir / "0").write_bytes(payload)
    calls = []

    def get(url, headers, timeout):
        calls.append(headers["Range"])
        return range_response(payload, 0, len(payload))

    monkeypatch.setattr(download_tools.requests, "get", get)
    result = download_tools.download("https://example.invalid/archive", "archive.bin", 4, digest(payload))

    assert calls == ["bytes=0-3"]
    assert result.read_bytes() == payload


def test_wrong_content_range_is_rejected_and_old_target_is_preserved(tmp_path, monkeypatch):
    monkeypatch.setattr(download_tools, "ROOT", tmp_path)
    target = tmp_path / "tools" / "archive.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old!")

    monkeypatch.setattr(download_tools.time, "sleep", lambda _: None)
    monkeypatch.setattr(
        download_tools.requests,
        "get",
        lambda *args, **kwargs: range_response(
            b"good", 0, 4, content_range="bytes 1-4/4"
        ),
    )

    with pytest.raises(ValueError, match="Content-Range"):
        download_tools.download("https://example.invalid/archive", "archive.bin", 4, digest(b"good"))

    assert target.read_bytes() == b"old!"


def test_final_digest_mismatch_discards_cache_and_preserves_old_target(tmp_path, monkeypatch):
    monkeypatch.setattr(download_tools, "ROOT", tmp_path)
    target = tmp_path / "tools" / "archive.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old!")
    partdir = tmp_path / "tools" / "archive.bin.parts"
    partdir.mkdir(parents=True)
    payload = b"evil"

    monkeypatch.setattr(
        download_tools.requests,
        "get",
        lambda *args, **kwargs: range_response(payload, 0, 4),
    )

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        download_tools.download("https://example.invalid/archive", "archive.bin", 4, digest(b"good"))

    assert target.read_bytes() == b"old!"
    assert not partdir.exists()


def test_official_manifest_selects_exact_filename(tmp_path, monkeypatch):
    expected = "a" * 64
    monkeypatch.setattr(
        download_tools.requests,
        "get",
        lambda *args, **kwargs: FakeResponse(
            status_code=200,
            text=f"{'b' * 64}  other.zip\n{expected} *blender-4.5.3-windows-x64.zip\n",
        ),
    )

    assert (
        download_tools.fetch_sha256_manifest(
            "https://example.invalid/checksums", "blender-4.5.3-windows-x64.zip"
        )
        == expected
    )


def test_missing_or_invalid_manifest_entry_fails_closed(monkeypatch):
    monkeypatch.setattr(
        download_tools.requests,
        "get",
        lambda *args, **kwargs: FakeResponse(
            status_code=200, text=f"{'x' * 64}  other.zip\n"
        ),
    )

    with pytest.raises(ValueError, match="missing"):
        download_tools.fetch_sha256_manifest(
            "https://example.invalid/checksums", "wanted.zip"
        )


def test_invalid_expected_digest_fails_before_network(tmp_path, monkeypatch):
    monkeypatch.setattr(download_tools, "ROOT", tmp_path)

    def unexpected_request(*args, **kwargs):
        raise AssertionError("invalid digest must fail before network access")

    monkeypatch.setattr(download_tools.requests, "get", unexpected_request)
    with pytest.raises(ValueError, match="expected_sha256"):
        download_tools.download("https://example.invalid/archive", "archive.bin", 4, "bad")
