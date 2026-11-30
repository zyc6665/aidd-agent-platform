"""Tests for storage-agnostic file content access."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.files.content import ensure_local_file, file_exists, read_file_bytes


@pytest.mark.asyncio
async def test_local_file_content_uses_persisted_path(tmp_path: Path) -> None:
    source = tmp_path / "source.pdb"
    source.write_bytes(b"ATOM\n")
    record = SimpleNamespace(
        id="file-local",
        filename="source.pdb",
        storage_backend="local",
        storage_path=str(source),
    )

    assert await file_exists(record) is True
    assert await read_file_bytes(record) == b"ATOM\n"

    destination = tmp_path / "materialized" / "source.pdb"
    assert await ensure_local_file(record, destination) == destination
    assert destination.read_bytes() == b"ATOM\n"


@pytest.mark.asyncio
async def test_minio_file_content_is_downloaded_before_local_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeStorage:
        async def exists(self, path: str) -> bool:
            assert path == "inputs/files/file-remote/source.pdb"
            return True

        async def download(self, path: str) -> bytes:
            assert path == "inputs/files/file-remote/source.pdb"
            return b"ATOM\n"

        def open_stream(self, path: str, chunk_size: int = 1024 * 1024):
            assert path == "inputs/files/file-remote/source.pdb"

            async def _iter():
                yield b"ATOM\n"

            return _iter()

    monkeypatch.setattr(
        "app.files.content.get_storage_backend",
        lambda backend: FakeStorage(),
    )
    record = SimpleNamespace(
        id="file-remote",
        filename="source.pdb",
        storage_backend="minio",
        storage_path="inputs/files/file-remote/source.pdb",
    )

    assert await file_exists(record) is True
    assert await read_file_bytes(record) == b"ATOM\n"

    destination = tmp_path / "materialized" / "source.pdb"
    assert await ensure_local_file(record, destination) == destination
    assert destination.read_bytes() == b"ATOM\n"


@pytest.mark.asyncio
async def test_concurrent_materialization_uses_isolated_part_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SlowStorage:
        def open_stream(self, path: str, chunk_size: int = 1024 * 1024):
            async def _iter():
                yield b"DATA"
                await asyncio.sleep(0)  # 让另一个 materialize 在同一目标上并发执行
                yield b"-END"

            return _iter()

    monkeypatch.setattr(
        "app.files.content.get_storage_backend",
        lambda backend: SlowStorage(),
    )
    record = SimpleNamespace(
        id="file-remote",
        filename="source.bin",
        storage_backend="minio",
        storage_path="inputs/files/file-remote/source.bin",
    )
    destination = tmp_path / "materialized" / "source.bin"

    await asyncio.gather(
        ensure_local_file(record, destination),
        ensure_local_file(record, destination),
    )

    assert destination.read_bytes() == b"DATA-END"
    assert list(destination.parent.glob("*.part")) == []
