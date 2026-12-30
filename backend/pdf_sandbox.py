"""Parse PDFs with pypdf in a short-lived process that has no secrets and hard limits.

The parent never imports pypdf. The worker gets the PDF on stdin and an empty
environment, then gives up the ability to open files, connect to the network,
or start processes before it reads the first untrusted byte.
"""
import json
import os
import subprocess
import sys
import tempfile

TIMEOUT_SECONDS = 30
CPU_SECONDS = 20
MEMORY_BYTES = 1024 * 1024 * 1024
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_TEXT_CHARACTERS = 1_000_000
UNPRIVILEGED_ID = 65534


class PdfSandboxError(RuntimeError):
    """The PDF could not be parsed inside the sandbox limits."""


def count_pdf_pages(pdf_bytes):
    """Return the number of pages."""
    return _run_worker("pages", pdf_bytes)


def extract_pdf_text(pdf_bytes):
    """Return the text of every page, one page after the other."""
    return _run_worker("text", pdf_bytes)


def _run_worker(operation, pdf_bytes):
    # A root parent, as in many containers, must not hand its rights to the parser.
    identity = {}
    if os.geteuid() == 0:
        identity = {"user": UNPRIVILEGED_ID, "group": UNPRIVILEGED_ID, "extra_groups": []}
    with tempfile.TemporaryFile() as output:
        try:
            completed = subprocess.run(
                [sys.executable, "-I", os.path.abspath(__file__), operation],
                input=pdf_bytes, stdout=output, stderr=subprocess.DEVNULL,
                cwd="/", env={}, timeout=TIMEOUT_SECONDS, check=False, **identity,
            )
        except subprocess.TimeoutExpired as error:
            raise PdfSandboxError("The PDF took too long to read.") from error
        except (OSError, subprocess.SubprocessError) as error:
            raise PdfSandboxError(f"Could not start the PDF reader: {error}") from error
        output.seek(0)
        payload = output.read(MAX_OUTPUT_BYTES + 1)
    try:
        result = json.loads(payload)
    except ValueError as error:
        raise PdfSandboxError(
            f"The PDF reader stopped at a safety limit (exit code {completed.returncode})."
        ) from error
    if not isinstance(result, dict) or "value" not in result:
        detail = result.get("error") if isinstance(result, dict) else None
        raise PdfSandboxError(f"The PDF could not be read: {detail or 'unknown error'}")
    if not isinstance(result["value"], int if operation == "pages" else str):
        raise PdfSandboxError("The PDF reader returned an unexpected result.")
    return result["value"]


def _limit(resource, name, value):
    kind = getattr(resource, name)
    hard = resource.getrlimit(kind)[1]
    if hard != resource.RLIM_INFINITY:
        value = min(value, hard)
    resource.setrlimit(kind, (value, value))


def _lock_down():
    import resource

    _limit(resource, "RLIMIT_CORE", 0)
    _limit(resource, "RLIMIT_CPU", CPU_SECONDS)
    _limit(resource, "RLIMIT_FSIZE", MAX_OUTPUT_BYTES)
    if sys.platform == "linux":  # macOS does not enforce RLIMIT_AS.
        _limit(resource, "RLIMIT_AS", MEMORY_BYTES)
    _limit(resource, "RLIMIT_NPROC", 0)
    # stdin and stdout stay usable; every later open, socket, or pipe fails.
    _limit(resource, "RLIMIT_NOFILE", 0)


def _preload(package):
    """Import every module of a package, because lazy imports fail once files are closed off."""
    import importlib
    import pkgutil

    for module in pkgutil.iter_modules(package.__path__, f"{package.__name__}."):
        try:
            loaded = importlib.import_module(module.name)
        except ImportError:  # Codecs of other systems and optional pypdf backends.
            continue
        if module.ispkg:
            _preload(loaded)


def _read_pdf(operation):
    import encodings
    from io import BytesIO

    import pypdf

    _preload(encodings)
    _preload(pypdf)
    _lock_down()
    pages = pypdf.PdfReader(BytesIO(sys.stdin.buffer.read())).pages
    if operation == "pages":
        return len(pages)
    texts = []
    remaining = MAX_TEXT_CHARACTERS
    for page in pages:
        texts.append(page.extract_text() + "\n")
        remaining -= len(texts[-1])
        if remaining < 0:
            raise ValueError(f"more than {MAX_TEXT_CHARACTERS} characters of text")
    return "".join(texts).strip()


def _main(operation):
    try:
        result = {"value": _read_pdf(operation)}
    except MemoryError:
        result = {"error": "it needs too much memory"}
    except Exception as error:
        result = {"error": f"{type(error).__name__}: {error}"[:300]}
    sys.stdout.write(json.dumps(result))
    sys.stdout.flush()


if __name__ == "__main__":
    _main(sys.argv[1])
