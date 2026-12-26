"""Reads a PDF's text in a separate process, so a hostile file can only waste a few seconds.
Run by path with -I: it must import nothing from the app."""

import json
import subprocess
import sys

SECONDS = 20
MEMORY = 768 * 1024 * 1024
MAX_CHARS = 500_000


def main(max_pages: int) -> dict:
    from io import BytesIO

    from pypdf import PdfReader

    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    except ImportError:
        pass  # Windows: the time limit still applies
    try:
        reader = PdfReader(BytesIO(sys.stdin.buffer.read()))
        if reader.is_encrypted:
            return {"error": "the PDF is password protected"}
        if len(reader.pages) > max_pages:
            return {"error": f"the PDF has more than {max_pages} pages"}
        text = "\n".join(p.extract_text(extraction_mode="layout") for p in reader.pages)
    except Exception:
        return {"error": "the PDF could not be opened"}
    return {"error": "the PDF has too much text for an invoice"} if len(text) > MAX_CHARS else {"text": text}


def read(pdf: bytes, max_pages: int) -> dict:
    try:
        done = subprocess.run([sys.executable, "-I", __file__, str(max_pages)],  # noqa: S603 - fixed command
                              input=pdf, capture_output=True, timeout=SECONDS, check=True)
        return json.loads(done.stdout)
    except subprocess.TimeoutExpired:
        return {"error": "the PDF took too long to open"}
    except (subprocess.CalledProcessError, json.JSONDecodeError):
        return {"error": "the PDF could not be opened"}


if __name__ == "__main__":
    print(json.dumps(main(int(sys.argv[1]))))
