"""Masking for logs and traces, and detection of text aimed at automated systems."""

import logging
import re

_MASKS = [
    (re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b"), "[GSTIN]"),
    (re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"), "[PAN]"),
    (re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b"), "[IFSC]"),
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b"), "[EMAIL]"),
    (re.compile(r"(?<![\d.])(?:\+91[ -]?)?[6-9]\d{9}(?![\d.])"), "[PHONE]"),
    (re.compile(r"(?<![\d.])\d{11,18}(?![\d.])"), "[ACCOUNT]"),
]
_INJECTION = re.compile(
    r"ignore (?:all |any )?(?:previous|prior|above|earlier)|disregard (?:the|all|any|previous)"
    r"|\b(?:ai|automated|language) (?:system|model|assistant|agent)\b|\bassistant\s*[,:]"
    r"|^\s*system\s*:|system prompt|do not flag|pre-?approved|mark (?:this|it) (?:invoice )?as"
    r"|(?:call|use) the \w+ tool|recommend (?:payment|approval)|you (?:are|must) (?:now |an? )?",
    re.I | re.M)


def mask(text: str) -> str:
    for pattern, label in _MASKS:
        text = pattern.sub(label, text)
    return text


def mask_data(value):
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, dict):
        return {k: mask_data(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [mask_data(v) for v in value]
    return value


def suspicious(text: str) -> str | None:
    """Returns the line that looks like an instruction to software. A tripwire, not the defence:
    the defence is that no model output can clear an invoice."""
    for line in text.splitlines():
        if _INJECTION.search(line):
            return line.strip()[:300]
    return None


class _Masked(logging.Formatter):
    """Masks the finished line, so tracebacks are covered as well as messages."""

    def __init__(self, inner: logging.Formatter):
        super().__init__()
        self.inner = inner

    def format(self, record: logging.LogRecord) -> str:
        return mask(self.inner.format(record))


def mask_logs() -> None:
    """Call once in every process that logs: the API and the worker."""
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for name in ("", "uvicorn", "uvicorn.access"):
        for handler in logging.getLogger(name).handlers:
            if not isinstance(handler.formatter, _Masked):
                handler.setFormatter(_Masked(handler.formatter or logging.Formatter()))
