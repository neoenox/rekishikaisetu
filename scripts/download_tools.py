"""Verified ranged downloads for the official portable distributions."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import re
import shutil
import time

import requests

ROOT = Path(__file__).resolve().parents[1]
CHUNK_SIZE = 16 * 1024 * 1024
MAX_WORKERS = 8
RETRIES = 4
RETRY_DELAY_SECONDS = 2
VOICEVOX_WINDOWS_CPU_SHA256 = (
    "2ab86e4bf29448e3317ee97327efb3211c4ecc1063b03a62ab72b15a92ec531d"
)
BLENDER_SHA256_MANIFEST = (
    "https://download.blender.org/release/Blender4.5/blender-4.5.3.sha256"
)


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def sha256_bytes(content):
    return hashlib.sha256(content).hexdigest()


def fetch_sha256_manifest(url, filename):
    """Fetch an upstream SHA-256 manifest and select one exact asset filename."""
    response = requests.get(url, timeout=30)
    response.raise_for_status()
    if response.status_code != 200:
        raise ValueError(f"checksum manifest returned HTTP {response.status_code}")

    for line in response.text.splitlines():
        fields = line.strip().split()
        if len(fields) < 2 or Path(fields[-1].lstrip("*")).name != filename:
            continue
        digest = fields[0].lower()
        if re.fullmatch(r"[0-9a-f]{64}", digest):
            return digest
        raise ValueError(f"invalid SHA-256 entry for {filename}")

    raise ValueError(f"{filename} is missing from the official SHA-256 manifest")


def _part_digest_path(part):
    return part.with_name(part.name + ".sha256")


def _discard_part(part):
    part.unlink(missing_ok=True)
    _part_digest_path(part).unlink(missing_ok=True)
    part.with_name(part.name + ".tmp").unlink(missing_ok=True)
    _part_digest_path(part).with_name(part.name + ".sha256.tmp").unlink(
        missing_ok=True
    )


def _cached_part_is_valid(part, expected_length):
    digest_path = _part_digest_path(part)
    if not part.is_file() or part.stat().st_size != expected_length:
        _discard_part(part)
        return False

    try:
        expected_digest = digest_path.read_text(encoding="ascii").strip().lower()
    except OSError:
        _discard_part(part)
        return False

    if not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        _discard_part(part)
        return False

    if sha256_file(part) != expected_digest:
        _discard_part(part)
        return False

    return True


def download(url, name, size, expected_sha256):
    """Download, verify, and atomically publish one ranged archive.

    Cached chunks are reused only when their sidecar digest still matches.
    The final archive digest is authoritative; a mismatch clears the entire
    chunk cache and leaves any previously published target untouched.
    """
    expected_sha256 = str(expected_sha256).strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("expected_sha256 must be a 64-character SHA-256 hex digest")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise ValueError("size must be a positive integer")

    target = ROOT / "tools" / name
    partdir = ROOT / "tools" / (name + ".parts")
    target.parent.mkdir(parents=True, exist_ok=True)
    partdir.mkdir(parents=True, exist_ok=True)

    if target.is_file() and target.stat().st_size == size:
        if sha256_file(target) == expected_sha256:
            return target

    part_count = (size + CHUNK_SIZE - 1) // CHUNK_SIZE

    def one(index):
        start = index * CHUNK_SIZE
        end = min(size, start + CHUNK_SIZE) - 1
        expected_length = end - start + 1
        part = partdir / str(index)

        if _cached_part_is_valid(part, expected_length):
            return

        for attempt in range(RETRIES):
            try:
                response = requests.get(
                    url,
                    headers={"Range": f"bytes={start}-{end}"},
                    timeout=180,
                )
                response.raise_for_status()
                expected_range = f"bytes {start}-{end}/{size}"
                actual_range = response.headers.get("Content-Range", "")
                if response.status_code != 206:
                    raise ValueError(
                        f"unexpected HTTP status for range {index}: "
                        f"{response.status_code}"
                    )
                if actual_range.strip().lower() != expected_range:
                    raise ValueError(
                        f"unexpected Content-Range for chunk {index}: "
                        f"{actual_range!r}"
                    )
                content = response.content
                if len(content) != expected_length:
                    raise ValueError(
                        f"unexpected chunk length for {index}: "
                        f"{len(content)} != {expected_length}"
                    )

                part_tmp = part.with_name(part.name + ".tmp")
                part_tmp.write_bytes(content)
                os.replace(part_tmp, part)

                digest_path = _part_digest_path(part)
                digest_tmp = digest_path.with_name(digest_path.name + ".tmp")
                digest_tmp.write_text(
                    sha256_bytes(content) + "\n", encoding="ascii"
                )
                os.replace(digest_tmp, digest_path)
                print(name, index, "verified chunk", flush=True)
                return
            except Exception:
                if attempt == RETRIES - 1:
                    raise
                time.sleep(RETRY_DELAY_SECONDS)

    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, part_count)) as pool:
        list(pool.map(one, range(part_count)))

    target_tmp = target.with_name(target.name + ".download.tmp")
    try:
        with target_tmp.open("wb") as output:
            for index in range(part_count):
                with (partdir / str(index)).open("rb") as source:
                    shutil.copyfileobj(source, output)

        actual_sha256 = sha256_file(target_tmp)
        if actual_sha256 != expected_sha256:
            raise ValueError(
                f"SHA-256 mismatch for {name}: expected {expected_sha256}, "
                f"got {actual_sha256}; cached chunks were discarded"
            )

        os.replace(target_tmp, target)
    except Exception:
        target_tmp.unlink(missing_ok=True)
        if target_tmp.exists():
            target_tmp.unlink()
        if "actual_sha256" in locals() and actual_sha256 != expected_sha256:
            shutil.rmtree(partdir, ignore_errors=True)
        raise

    print(name, "SHA-256 verified", flush=True)
    return target


if __name__ == "__main__":
    import sys

    if len(sys.argv) != 2 or sys.argv[1] not in {"blender", "voicevox"}:
        raise SystemExit("usage: download_tools.py blender|voicevox")

    if sys.argv[1] == "blender":
        name = "blender-portable.zip"
        expected = fetch_sha256_manifest(
            BLENDER_SHA256_MANIFEST, "blender-4.5.3-windows-x64.zip"
        )
        download(
            "https://download.blender.org/release/Blender4.5/"
            "blender-4.5.3-windows-x64.zip",
            name,
            400100678,
            expected,
        )
    else:
        download(
            "https://github.com/VOICEVOX/voicevox_engine/releases/download/0.25.2/"
            "voicevox_engine-windows-cpu-0.25.2.7z.001",
            "voicevox-portable.7z",
            1802304190,
            VOICEVOX_WINDOWS_CPU_SHA256,
        )
