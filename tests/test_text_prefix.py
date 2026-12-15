"""通常ファイルの先頭を読む量、復号と改行の境界を確かめる。"""

import errno
import os
from pathlib import Path

import pytest

from jigane.git.text_prefix import TextPrefix
from jigane.git.tree_files import read_input_text_prefix
from jigane.judgment_map.declaration import DECLARATION_TEXT_LIMIT


@pytest.mark.parametrize(
    ("last", "suffix", "probe_bytes"),
    [
        (b"", b"", 0),
        (b"", b"\xff" * 100_000, 1),
        (b"\r", b"", 0),
        (b"\r", b"\n", 1),
        (b"\r", b"\n\xff", 2),
        (b"\r", b"\xff", 1),
    ],
    ids=["exact", "large", "cr-eof", "crlf-eof", "crlf-over", "cr-over"],
)
def test_descriptor_reads_stop_at_the_prefix_and_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, last: bytes, suffix: bytes, probe_bytes: int
) -> None:
    characters = "😀" * (DECLARATION_TEXT_LIMIT - len(last))
    prefix = characters.encode("utf-8") + last
    path = tmp_path / "intent.txt"
    path.write_bytes(prefix + suffix)
    open_file = os.open
    read = os.read
    opened: list[int] = []
    reads: list[tuple[int, int]] = []

    def record_open(file: str | Path, flags: int, *, dir_fd: int | None = None) -> int:
        descriptor = open_file(file, flags, dir_fd=dir_fd)
        if Path(file).name == path.name:
            opened.append(descriptor)
        return descriptor

    def record_read(descriptor: int, size: int) -> bytes:
        data = read(descriptor, size)
        reads.append((descriptor, len(data)))
        return data

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", record_open)
        patch.setattr(os, "read", record_read)
        result = read_input_text_prefix(tmp_path, path, DECLARATION_TEXT_LIMIT)

    assert result.text == characters + ("\n" if last else "")
    assert result.truncated == suffix.endswith(b"\xff")
    assert len(result.text) == 16_000
    assert len(opened) == 1
    assert {descriptor for descriptor, _ in reads} == set(opened)
    total = sum(size for _, size in reads)
    assert total == len(prefix) + probe_bytes
    assert total <= 64_002


@pytest.mark.parametrize(("chunk_size", "limit"), [(1, 16_000), (2, 6), (3, 5), (4, 5), (5, 0)])
def test_short_reads_split_utf8_and_newlines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chunk_size: int, limit: int
) -> None:
    path = tmp_path / "intent.txt"
    path.write_bytes("a\r\n😀\rあ\r\r\n終\n".encode())
    expected = "a\n😀\nあ\n\n終\n"
    read = os.read

    def short_read(descriptor: int, size: int) -> bytes:
        return read(descriptor, min(size, chunk_size))

    with monkeypatch.context() as patch:
        patch.setattr(os, "read", short_read)
        result = read_input_text_prefix(tmp_path, path, limit)
    assert result == TextPrefix(expected[:limit], len(expected) > limit)


def test_empty_file_reaches_eof(tmp_path: Path) -> None:
    path = tmp_path / "empty.txt"
    path.touch()
    assert read_input_text_prefix(tmp_path, path, DECLARATION_TEXT_LIMIT) == TextPrefix(
        "", truncated=False
    )


@pytest.mark.parametrize("invalid", [b"\xff", b"\xf0\x9f"], ids=["invalid", "unfinished-at-eof"])
def test_invalid_utf8_in_the_prefix_raises(tmp_path: Path, invalid: bytes) -> None:
    path = tmp_path / "intent.txt"
    path.write_bytes(b"a\r\n" + invalid)
    with pytest.raises(UnicodeDecodeError):
        read_input_text_prefix(tmp_path, path, 3)


@pytest.mark.parametrize("fail_on", [2, 3], ids=["prefix", "probe"])
def test_io_failure_maps_to_input_error_and_closes_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_on: int
) -> None:
    path = tmp_path / "intent.txt"
    path.write_bytes(b"abc")
    read = os.read
    descriptors: list[int] = []

    def failing_read(descriptor: int, size: int) -> bytes:
        descriptors.append(descriptor)
        if len(descriptors) == fail_on:
            raise OSError(errno.EACCES, "injected read failure")
        return read(descriptor, min(size, 1))

    with monkeypatch.context() as patch:
        patch.setattr(os, "read", failing_read)
        with pytest.raises(OSError, match="injected read failure") as caught:
            read_input_text_prefix(tmp_path, path, 2)
    assert caught.value.errno == errno.EIO
    assert caught.value.filename == str(path)
    # Windows の fstat は無効なハンドルの文言を返すが、errno は EBADF になる。
    with pytest.raises(OSError, check=lambda error: error.errno == errno.EBADF):
        os.fstat(descriptors[-1])
