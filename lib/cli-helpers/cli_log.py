"""Human-readable diagnostics on stderr, including before make notice."""
from pathlib import Path
import sys

_notice = None
if Path(__file__).with_name("cli_notice.py").is_file():
    try:
        import cli_notice as _notice
    except (ImportError, OSError, SyntaxError):
        pass


def _emit(level, message, prefix):
    global _notice
    if _notice is not None and _notice.available():
        try:
            getattr(_notice, level)(message)
            return
        except (AttributeError, OSError, RuntimeError, ValueError):
            # A broken optional renderer must not change the command's outcome.
            _notice = None
    print(f"{prefix}{message}", file=sys.stderr, flush=True)


def info(message):
    _emit("info", message, "")


def ok(message):
    _emit("ok", message, "OK: ")


def warn(message):
    _emit("warn", message, "WARN: ")


def error(message):
    _emit("error", message, "ERROR: ")


def debug(message):
    _emit("debug", message, "+ ")


def fail(message):
    error(message)
    raise SystemExit(1)
