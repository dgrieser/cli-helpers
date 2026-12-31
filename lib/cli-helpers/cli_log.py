"""Human-readable diagnostics on stderr, including before make notice."""
import os
from pathlib import Path
import sys

_notice = None
if Path(__file__).with_name("cli_notice.py").is_file():
    try:
        import cli_notice as _notice
    except (ImportError, OSError, SyntaxError):
        pass


def terminal(mode="interactive", *, stdin=None, stdout=None, stderr=None):
    """Test the relevant streams once, before redirecting them for display."""
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    streams = {
        "stdin": (stdin,), "input": (stdin,), "stdout": (stdout,), "stderr": (stderr,),
        "interactive": (stdin, stdout), "pretty": (stdin, stdout, stderr),
        "color": (stdout,), "controls": (stderr,), "animate": (stderr,),
    }[mode]
    try:
        if not all(s is not None and s.isatty() for s in streams):
            return False
    except (AttributeError, OSError, ValueError):
        return False
    try:
        if hasattr(_notice, "terminal") and _notice.available():
            # An in-process UI may provide a terminal without a file descriptor.
            for stream in streams:
                stream.fileno()
            return _notice.terminal(mode, stdin=stdin, stdout=stdout, stderr=stderr)
    except (AttributeError, OSError, ValueError):
        pass
    if mode == "stdin":
        return True
    if os.getenv("CI", "").lower() not in ("", "false", "no", "off", "0"):
        return False
    if mode == "controls":
        return os.getenv("TERM") != "dumb"
    if mode in ("color", "animate", "pretty"):
        return ("NO_COLOR" not in os.environ and os.getenv("TERM", "") not in ("", "dumb", "unknown")
                and os.getenv("CLI_NOTICE_COLOR") != "never")
    return True


def roll_frame(message):
    """Render a snapshot without moving a picker's cursor."""
    if hasattr(_notice, "roll_frame") and _notice.available():
        try:
            return _notice.roll_frame(message)
        except (OSError, RuntimeError, ValueError):
            pass
    # Keep redaction on older renderers. The caller serializes progress.
    from contextlib import redirect_stderr
    from io import StringIO
    with redirect_stderr(StringIO()) as buffer:
        for line in message.splitlines()[-10:]:
            muted("  + " + "".join(c for c in line if c.isprintable()))
    return buffer.getvalue().splitlines()


_updater = False


def report_to_updater():
    """Let updater render and log diagnostics. Keep stderr available for prompts."""
    global _updater
    _updater = True


def _emit(level, message, prefix="", label=None):
    global _notice
    if _updater:
        # NUL-delimited fields keep newlines in messages and filenames intact.
        print(level, str(message).replace("\0", ""), sep="\0", end="\0", flush=True)
        return
    emit = getattr(_notice, level, None)
    padding = _label_padding(label) if label and level != "debug" else ""
    if emit is not None and _notice.available():
        try:
            if label:
                # v0.19 trims label whitespace and has no column option.
                if padding and not hasattr(_notice, "text"):
                    sys.stderr.write(padding)
                    padding = ""
                emit(message, label=label)
            else:
                emit(message)
            return
        except TypeError:
            # The v0.18 binding has no label keyword. Keep it for ordinary messages.
            if not label:
                raise
        except (AttributeError, OSError, RuntimeError, ValueError):
            # A broken optional renderer must not change the command's outcome.
            _notice = None
    if label:
        prefix = ("+ " if level == "debug" else padding) + label
        prefix += " " if os.getenv("CLI_NOTICE_NO_COLON") == "1" else ": "
    if hasattr(_notice, "info") and _notice.available():
        try:
            _notice.info(f"{prefix}{message}")
            return
        except (AttributeError, OSError, RuntimeError, ValueError):
            _notice = None
    print(f"{prefix}{message}", file=sys.stderr, flush=True)


def _label_padding(label):
    width = os.getenv("CLI_NOTICE_LABEL_WIDTH", "")
    if len(width) <= 3 and width.isdecimal() and int(width) <= 128:
        return " " * (int(width) - len(label))
    return ""


def info(message, *, label=None):
    _emit("info", message, label=label)


def ok(message, *, label=None):
    _emit("ok", message, "OK: ", label)


def unchanged(message):
    _emit("unchanged" if _updater else "ok", message, "OK: ")


def warn(message, *, label=None):
    _emit("warn", message, "WARN: ", label)


def error(message, *, label=None):
    _emit("error", message, "ERROR: ", label)


def debug(message, *, label=None):
    _emit("debug", message, "+ ", label)


def muted(message):
    _emit("muted", message)


def heading(message):
    _emit("heading", message)


def text(message):
    _emit("text", message)


def fail(message):
    error(message)
    raise SystemExit(1)
