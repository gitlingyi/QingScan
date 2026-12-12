"""Shared PDF input validation, document snapshots and output streams."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import stat

import pymupdf


MAX_MERGE_FILES = 100
MAX_MERGE_PAGES = 5000
MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_BATCH_BYTES = 1024 * 1024 * 1024


class PdfMergeError(ValueError):
    """A readable validation or processing error for the PDF merge dialog."""


@dataclass(frozen=True)
class PdfMergeSource:
    path: Path
    page_count: int
    size_bytes: int
    sha256: str


def _local_pdf_path(value, *, resolve_leaf: bool = True) -> Path:
    try:
        raw = os.fspath(value)
        if not isinstance(raw, str) or not raw.strip() or raw.startswith(("\\\\", "//")) or "://" in raw:
            raise PdfMergeError("请选择本机磁盘上的 PDF 文件。")
        expanded = Path(raw).expanduser()
        # Keep an output's final path component intact. Resolving a dangling
        # symlink here would turn an existing target into a different new file.
        path = expanded.resolve() if resolve_leaf else expanded.parent.resolve() / expanded.name
        if str(path).startswith(("\\\\", "//")):
            raise PdfMergeError("请选择本机磁盘上的 PDF 文件。")
        if path.suffix.lower() != ".pdf":
            raise PdfMergeError("合并工具只支持 PDF 文件。")
        return path
    except PdfMergeError:
        raise
    except (TypeError, ValueError, OSError, RuntimeError):
        raise PdfMergeError("文件路径无效，请重新选择本机 PDF。") from None


def _read_snapshot(path: Path, expected: PdfMergeSource | None = None) -> tuple[bytes, str]:
    """Hash exactly the bounded bytes that MuPDF will subsequently parse."""
    try:
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise PdfMergeError(f"{path.name}：不是普通文件，请重新选择。")
            if info.st_size > MAX_FILE_BYTES:
                raise PdfMergeError(f"{path.name}：单个 PDF 不能超过 256 MiB。")
            raw = stream.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            raise PdfMergeError(f"{path.name}：单个 PDF 不能超过 256 MiB。")
        digest = hashlib.sha256(raw).hexdigest()
        if expected is not None and (len(raw) != expected.size_bytes or digest != expected.sha256):
            raise PdfMergeError(f"{path.name}：源文件已变化，请移除后重新添加。")
        if b"%PDF-" not in raw[:1024]:
            raise PdfMergeError(f"{path.name}：文件内容不是有效 PDF。")
        return raw, digest
    except PdfMergeError:
        raise
    except (OSError, ValueError):
        raise PdfMergeError(f"{path.name}：无法读取，请检查文件是否存在及读取权限。") from None
    except MemoryError:
        raise PdfMergeError("读取 PDF 时内存不足，请减少文件大小后重试。") from None


def _open_snapshot(raw: bytes, path: Path):
    document = None
    try:
        document = pymupdf.open(stream=raw, filetype="pdf")
        if not document.is_pdf:
            raise PdfMergeError(f"{path.name}：文件内容不是有效 PDF。")
        if document.needs_pass:
            raise PdfMergeError(f"{path.name}：需要密码，请先解锁 PDF 后重新添加。")
        if not 1 <= document.page_count <= MAX_MERGE_PAGES:
            raise PdfMergeError(f"{path.name}：PDF 必须包含 1 至 {MAX_MERGE_PAGES} 页。")
        return document
    except Exception as exc:
        if document is not None:
            document.close()
        if isinstance(exc, PdfMergeError):
            raise
        if isinstance(exc, MemoryError):
            raise PdfMergeError("打开 PDF 时内存不足，请减少文件大小后重试。") from None
        raise PdfMergeError(f"{path.name}：PDF 无法打开，文件可能已损坏。") from None


def _shift_bookmarks(document, offset: int) -> list:
    bookmarks = document.get_toc(simple=False)
    for entry in bookmarks:
        if entry[2] > 0:
            entry[2] += offset
        if len(entry) > 3:
            destination = entry[3]
            destination.pop("xref", None)
            if destination.get("kind") == pymupdf.LINK_GOTO and destination.get("page", -1) >= 0:
                destination["page"] += offset
    return bookmarks


class _OutputStream:
    """Hide .name so PyMuPDF writes the exclusive handle instead of reopening it."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, data):
        return self._stream.write(data)

    def seek(self, offset, whence=0):
        return self._stream.seek(offset, whence)

    def tell(self):
        return self._stream.tell()

    def truncate(self):
        return self._stream.truncate()
