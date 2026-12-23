"""Bounded text-only PDF extraction in an isolated child process (no OCR)."""
from __future__ import annotations

import io
import subprocess
import sys

MAX_BYTES = 5*1024*1024
MAX_CHARS = 8000


def extract_pdf(data):
    if len(data)>MAX_BYTES or not data.startswith(b"%PDF-"):
        raise ValueError("Invalid or oversized PDF")
    try:
        result = subprocess.run([sys.executable, "-m", "app.pdf_extract"], input=data, capture_output=True, timeout=12, check=True)
        text = result.stdout.decode("utf-8")
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise ValueError("PDF must have selectable text, at most 10 pages/8000 characters, and no password") from None
    if not text.strip() or len(text)>MAX_CHARS:
        raise ValueError("PDF contains no selectable text or too much text")
    return text


def _worker():
    # Linux deployment limits; subprocess timeout also applies on Windows.
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS,(384*1024*1024,384*1024*1024))
        resource.setrlimit(resource.RLIMIT_CPU,(8,8))
    except (ImportError, OSError, ValueError):
        pass
    from pypdf import PdfReader
    data = sys.stdin.buffer.read(MAX_BYTES+1)
    if len(data)>MAX_BYTES:
        raise ValueError("PDF too large")
    reader = PdfReader(io.BytesIO(data),strict=True)
    if reader.is_encrypted or not 1<=len(reader.pages)<=10:
        raise ValueError("Unsupported PDF")
    chunks=[]
    for page in reader.pages:
        text=page.extract_text() or ""
        chunks.append(text)
        if sum(map(len,chunks))>MAX_CHARS:
            raise ValueError("Too much PDF text")
    sys.stdout.buffer.write("\n".join(chunks).encode("utf-8"))


if __name__ == "__main__":
    try:
        _worker()
    except Exception:
        sys.exit(2)
