"""Thread-safe PDF parsing helpers for full-text retrieval."""

from __future__ import annotations

import asyncio
import io
import logging
import subprocess
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

logger = logging.getLogger(__name__)

# How much of a PDF is read as markdown. Extraction uses only this part.
DEFAULT_PDF_MAX_CHARS = 32_000

# Left in the text when a PDF is too slow to read to the end, so the gap is never silent.
UNREAD_PAGES_MARKER = "[LitReview could not read pages"

# PyMuPDF cannot read two PDFs at once in one process: parallel reads fail with
# "not a textpage of this page". One worker means PDFs take turns. Each is read in
# its own short-lived process, so a stuck or crashing PDF is stopped without
# blocking the PDFs behind it.
PDF_READ_TIMEOUT_SECONDS = 30.0
# Stop adding pages after this long, and keep what was read, rather than lose it all.
WHOLE_PDF_BUDGET_SECONDS = 20.0
_REPO_ROOT = Path(__file__).resolve().parents[2]
_reader_command = [sys.executable, "-m", "src.search.pdf_parse"]
_parse_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pdf-parse")


def is_pdf_bytes(body: bytes | None) -> bool:
    """Return True when bytes look like a real PDF file."""
    return bool(body) and len(body) >= 100 and body[:4] == b"%PDF"


def is_html_bytes(body: bytes | None) -> bool:
    """Return True when bytes look like HTML (common mislabeled PDF response)."""
    if not body or len(body) < 15:
        return False
    head = body[:512].lstrip().lower()
    return head.startswith(b"<!doctype html") or head.startswith(b"<html") or b"<head" in head[:200]


def path_is_valid_pdf(path: str | Path) -> bool:
    """Return True when an on-disk file has a PDF magic header."""
    file_path = Path(path)
    if not file_path.is_file() or file_path.suffix.lower() != ".pdf":
        return False
    try:
        return file_path.read_bytes()[:4] == b"%PDF"
    except OSError:
        return False


def is_binary_garbage(text: str) -> bool:
    """Return True when decoded text still looks like raw binary content.

    Letters, numbers, punctuation, and symbols in any script count as text.
    Only control, format, surrogate, private-use, and unassigned characters
    count against the garbage ratio, so CJK or Cyrillic prose is kept while
    a latin-1 decode of PDF bytes is still rejected.
    """
    sample = str(text or "")[:4000]
    if not sample:
        return True
    stripped = sample.lstrip()
    if stripped.startswith("%PDF"):
        return True
    non_text = 0
    total = 0
    for ch in sample:
        total += 1
        if ch in "\n\r\t\f":
            continue
        if unicodedata.category(ch)[0] in "LMNPSZ":
            continue
        non_text += 1
    if total == 0:
        return True
    return (non_text / total) > 0.15


def validated_full_text(text: str, *, max_chars: int | None = DEFAULT_PDF_MAX_CHARS) -> str:
    """Reject empty, binary, or garbage decoded PDF text."""
    cleaned = str(text or "")[:max_chars]
    if not cleaned.strip():
        return ""
    if is_binary_garbage(cleaned):
        return ""
    return cleaned


def parse_pdf_bytes(body: bytes, *, max_chars: int = DEFAULT_PDF_MAX_CHARS, whole: bool = False) -> str:
    """Parse raw PDF bytes into markdown text, cut at max_chars.

    With whole=True nothing is cut: pages after the first max_chars are added as plain
    text, which takes milliseconds a page where markdown can take minutes.

    Not safe to call from several threads; use parse_pdf_bytes_async in the app.
    """
    if not body or len(body) < 100:
        return ""
    started = time.monotonic()
    try:
        import fitz  # PyMuPDF
        import pymupdf4llm

        doc = fitz.open(stream=io.BytesIO(body), filetype="pdf")
        try:
            headers = pymupdf4llm.IdentifyHeaders(doc)
            md_text = ""
            page_number = -1
            # A single page can take minutes, so only the first max_chars are read as markdown.
            for page_number in range(doc.page_count):
                md_text += pymupdf4llm.to_markdown(doc, pages=[page_number], hdr_info=headers, show_progress=False)
                if len(md_text) >= max_chars:
                    break
            if whole:
                for rest in range(page_number + 1, doc.page_count):
                    if time.monotonic() - started > WHOLE_PDF_BUDGET_SECONDS:
                        md_text += f"\n\n{UNREAD_PAGES_MARKER} {rest + 1} to {doc.page_count} in time]"
                        break
                    md_text += "\n\n" + doc[rest].get_text()
        finally:
            doc.close()
        return validated_full_text(md_text, max_chars=None if whole else max_chars)
    except Exception as exc:
        logger.debug("PyMuPDF parsing failed (%s); falling back to latin-1 decode.", exc)
        decoded = body[:max_chars].decode("latin-1", errors="ignore")
        return validated_full_text(decoded, max_chars=max_chars)


def _read_in_own_process(body: bytes, max_chars: int, whole: bool) -> str:
    """Read one PDF in a separate process, stopped after PDF_READ_TIMEOUT_SECONDS."""
    try:
        done = subprocess.run(
            [*_reader_command, str(max_chars), *(["whole"] if whole else [])],
            input=body,
            capture_output=True,
            cwd=_REPO_ROOT,
            timeout=PDF_READ_TIMEOUT_SECONDS,
            check=True,
        )
    except subprocess.TimeoutExpired:
        logger.warning("PDF reading stopped after %.0fs (%d bytes).", PDF_READ_TIMEOUT_SECONDS, len(body))
        return ""
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", errors="replace")[-300:]
        logger.warning("PDF reader process failed with code %s: %s", exc.returncode, detail)
        return ""
    return done.stdout.decode("utf-8", errors="surrogatepass")


async def parse_pdf_bytes_async(body: bytes, *, max_chars: int = DEFAULT_PDF_MAX_CHARS, whole: bool = False) -> str:
    """Parse a PDF off the event loop, one at a time across the whole app."""
    if not body or len(body) < 100:
        return ""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_parse_executor, _read_in_own_process, body, max_chars, whole)


def _reader_main() -> None:
    """Child process: PDF bytes on stdin, text on stdout."""
    out = sys.stdout.buffer
    sys.stdout = sys.stderr  # keep library messages out of the text
    text = parse_pdf_bytes(sys.stdin.buffer.read(), max_chars=int(sys.argv[1]), whole="whole" in sys.argv[2:])
    out.write(text.encode("utf-8", errors="surrogatepass"))


if __name__ == "__main__":
    _reader_main()
