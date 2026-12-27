"""Draws one page of a PDF as a JPEG in a separate process, so the reviewer sees the same thing on every device and no
browser has to open a file from outside. Run by path with -I: it must import nothing from the app."""

import subprocess
import sys
import threading

SECONDS = 20
MEMORY = 1024 * 1024 * 1024
WIDTH, LONGEST = 1400, 4000
_two_at_a_time = threading.BoundedSemaphore(2)


def main(page: int) -> bytes:
    from io import BytesIO

    import pypdfium2

    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    except ImportError:
        pass  # Windows: the time limit still applies
    pdf = pypdfium2.PdfDocument(sys.stdin.buffer.read())
    if page == 0:
        return str(len(pdf)).encode()
    sheet = pdf[page - 1]
    w, h = sheet.get_size()
    out = BytesIO()
    sheet.render(scale=min(WIDTH / max(w, 1), LONGEST / max(h, 1))).to_pil().convert("RGB").save(out, "JPEG", quality=85)
    return out.getvalue()


def draw(pdf: bytes, page: int) -> bytes | None:
    """Page numbers start at 1. Page 0 gives the number of pages."""
    with _two_at_a_time:
        try:
            return subprocess.run([sys.executable, "-I", __file__, str(page)],  # noqa: S603 - fixed command
                                  input=pdf, capture_output=True, timeout=SECONDS, check=True).stdout
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
            return None


if __name__ == "__main__":
    sys.stdout.buffer.write(main(int(sys.argv[1])))
