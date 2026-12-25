import sys


def describe_error(exc: BaseException) -> str:
    """An error for the user; some exceptions (e.g. network timeouts) have an empty message."""
    message = str(exc).strip()
    name = type(exc).__name__
    if "Timeout" in name:
        return f"GitHub did not answer in time ({name}){': ' + message if message else ''}"
    if name == "ConnectError":  # httpx: DNS failure, no network, blocked by a firewall
        return f"Could not reach GitHub. Check your internet connection and try again. ({message or name})"
    return message or name


def utf8_output() -> None:
    """Write UTF-8 to stdout/stderr even when they are redirected.

    On Windows a redirected stream (a pipe, a log file, the scheduled task) defaults to the
    ANSI code page (cp1252), which cannot encode the ✅/❌/⚠️ the app prints – every print
    would raise UnicodeEncodeError. Characters that still cannot be written are replaced.
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass
