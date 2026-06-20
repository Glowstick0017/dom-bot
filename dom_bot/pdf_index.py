from __future__ import annotations

from collections.abc import Iterable, Iterator
import logging
import re
import shutil
import subprocess
from pathlib import Path

from pypdf import PdfReader

from .db import StoredAttachment


LOG = logging.getLogger(__name__)
PDF_CHUNK_CHARS = 2200
PDF_CHUNK_OVERLAP = 180
PDF_EXTRACT_TIMEOUT_SECONDS = 180


def normalize_pdf_text(text: str) -> str:
    text = text.replace("\x00", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def chunk_text(text: str, *, max_chars: int = PDF_CHUNK_CHARS) -> list[str]:
    text = normalize_pdf_text(text)
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + max_chars)
        if end < len(text):
            paragraph = text.rfind("\n\n", start, end)
            sentence = text.rfind(". ", start, end)
            space = text.rfind(" ", start, end)
            split_at = max(paragraph, sentence, space)
            if split_at > start + max_chars // 2:
                end = split_at + (2 if split_at == sentence else 0)
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(text):
            break
        start = max(end - PDF_CHUNK_OVERLAP, start + 1)
    return chunks


def extract_pdf_text_chunks(attachment: StoredAttachment) -> list[tuple[int, int, str]]:
    chunks = list(iter_pdf_text_chunks(attachment))
    if not chunks:
        return [(0, 0, "No extractable text was found in this PDF.")]
    return chunks


def iter_pdf_text_chunks(attachment: StoredAttachment) -> Iterator[tuple[int, int, str]]:
    path = attachment_local_path(attachment)
    if path is None:
        return

    page_texts = extract_with_pdftotext(path)
    if page_texts is not None:
        yield from chunks_from_page_texts(page_texts)
        return

    yield from chunks_from_page_texts(extract_with_pypdf(path, attachment.attachment_id))


def chunks_from_page_texts(
    page_texts: Iterable[tuple[int, str]]
) -> Iterator[tuple[int, int, str]]:
    for page_number, text in page_texts:
        for chunk_index, chunk in enumerate(chunk_text(text)):
            yield page_number, chunk_index, chunk


def extract_with_pdftotext(path: Path) -> list[tuple[int, str]] | None:
    executable = shutil.which("pdftotext")
    if executable is None:
        return None
    try:
        result = subprocess.run(
            [executable, "-layout", "-enc", "UTF-8", str(path), "-"],
            check=False,
            capture_output=True,
            text=True,
            timeout=PDF_EXTRACT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOG.warning("pdftotext failed for %s: %s", path, exc)
        return None
    if result.returncode != 0 or not result.stdout.strip():
        LOG.warning("pdftotext returned no usable text for %s.", path)
        return None
    pages = result.stdout.split("\f")
    return [(page_number, text) for page_number, text in enumerate(pages, start=1) if text.strip()]


def extract_with_pypdf(path: Path, attachment_id: int) -> Iterator[tuple[int, str]]:
    try:
        reader = PdfReader(path, strict=False)
        if reader.is_encrypted:
            reader.decrypt("")
        for page_number, page in enumerate(reader.pages, start=1):
            yield page_number, page.extract_text() or ""
    except Exception:
        LOG.exception("Failed to extract PDF text from attachment %s.", attachment_id)


def attachment_local_path(attachment: StoredAttachment) -> Path | None:
    if not attachment.local_path:
        return None
    path = Path(attachment.local_path)
    if path.exists() and path.is_file():
        return path

    parts = path.parts
    if "attachments" not in parts:
        return None
    relative = Path(*parts[parts.index("attachments") :])
    candidate = Path.cwd() / relative
    if candidate.exists() and candidate.is_file():
        return candidate
    return None
