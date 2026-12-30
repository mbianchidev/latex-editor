"""Synthetic coverage for PDF parsing in the locked-down worker process."""
import os
import subprocess
import sys
from io import BytesIO

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

import pdf_sandbox


def make_pdf(text=b"Synthetic page", pages=1, encoding=None, password=None):
    """Build a small PDF with real text operators."""
    writer = PdfWriter()
    for _ in range(pages):
        page = writer.add_blank_page(width=612, height=792)
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        if encoding:
            font[NameObject("/Encoding")] = NameObject(encoding)
        content = DecodedStreamObject()
        content.set_data(b"BT /F1 12 Tf 72 700 Td <" + text.hex().encode() + b"> Tj ET")
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)}),
        })
        page[NameObject("/Contents")] = writer._add_object(content)
    if password is not None:
        writer.encrypt(password, algorithm="AES-256")
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize("pdf", [
    make_pdf(pages=3),
    make_pdf(text="\u5408\u6210".encode("gbk"), encoding="/GBK-EUC-H"),
    make_pdf(password=""),
], ids=["pages", "lazy codec", "empty password"])
def test_matches_direct_parsing(pdf):
    """Closing files off must not change what pypdf returns."""
    pages = PdfReader(BytesIO(pdf)).pages
    assert pdf_sandbox.count_pdf_pages(pdf) == len(pages)
    assert pdf_sandbox.extract_pdf_text(pdf) == "\n".join(page.extract_text() for page in pages).strip()


@pytest.mark.parametrize("pdf, reason", [
    (b"", "EmptyFileError"),
    (b"not a PDF", "PdfStreamError"),
    (make_pdf(password="synthetic"), "FileNotDecryptedError"),
])
def test_unreadable_pdf_is_a_clear_error(pdf, reason):
    """Every parser failure reaches the caller as one exception type."""
    with pytest.raises(pdf_sandbox.PdfSandboxError, match=reason):
        pdf_sandbox.extract_pdf_text(pdf)


def test_slow_parser_is_stopped(monkeypatch):
    """The parent never waits longer than the time limit."""
    monkeypatch.setattr(pdf_sandbox, "TIMEOUT_SECONDS", 0.001)
    with pytest.raises(pdf_sandbox.PdfSandboxError, match="too long"):
        pdf_sandbox.count_pdf_pages(make_pdf())


def test_worker_gets_no_environment(monkeypatch):
    """Secrets of the web process never reach the parser."""
    calls = []
    real_run = subprocess.run

    def record(*args, **kwargs):
        calls.append(kwargs)
        return real_run(*args, **kwargs)

    monkeypatch.setenv("SYNTHETIC_SECRET", "synthetic-value")
    monkeypatch.setattr(pdf_sandbox.subprocess, "run", record)
    assert pdf_sandbox.count_pdf_pages(make_pdf()) == 1
    assert calls[0]["env"] == {}


PROBE = """
import importlib.util, os, socket, subprocess, sys
spec = importlib.util.spec_from_file_location("sandbox", sys.argv[1])
sandbox = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sandbox)
sandbox._lock_down()
attempts = {
    "file": lambda: open("/etc/hosts"),
    "socket": socket.socket,
    "process": lambda: subprocess.run(["/bin/ls"]),
    "memory": lambda: bytearray(sandbox.MEMORY_BYTES + 1),
}
try:
    attempts[sys.argv[2]]()
except (OSError, MemoryError):
    print("blocked")
"""


@pytest.mark.parametrize("attempt", [
    "file", "socket", "process",
    pytest.param("memory", marks=pytest.mark.skipif(
        sys.platform != "linux", reason="Only Linux enforces the memory limit",
    )),
])
def test_locked_down_worker_is_contained(attempt):
    """The kernel, not Python code, refuses new files, sockets, processes, and memory."""
    completed = subprocess.run(
        [sys.executable, "-I", "-c", PROBE, os.path.abspath(pdf_sandbox.__file__), attempt],
        capture_output=True, text=True, timeout=30, check=True,
    )
    assert completed.stdout.strip() == "blocked"
