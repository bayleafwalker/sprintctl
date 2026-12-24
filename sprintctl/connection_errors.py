"""Describe a failed PostgreSQL connection without repeating a credential.

The driver quotes whatever part of a connection string it could not read. When
a password holds an unencoded reserved character, that part is a piece of the
password, reported as a host, a port or an option. Such a piece cannot be found
by searching for the password, so the driver's text is used only for a string
that has exactly one reading.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

INVALID_CONNECTION_STRING = (
    "invalid connection string ({kind}); percent-encode reserved characters in the user name and password"
)
#: A password as written in a URI, where it may be percent-encoded.
_WRITTEN = re.compile(r"(?:://[^/?@:]*:|[?&](?:ssl)?password=)([^@&]+)")


def _parsed(url: str) -> dict[str, str] | None:
    """The driver's reading of ``url``, or ``None`` when it may be a misreading."""
    from psycopg.conninfo import conninfo_to_dict

    try:
        parsed = {key: str(value) for key, value in conninfo_to_dict(url).items() if value is not None}
    except Exception:  # noqa: BLE001 - the error text is what must not escape
        return None
    # The driver splits a URI at its first "@", so a second one lands in a field
    # that cannot hold it; a "/" or "?" leaves the start of the password as port.
    if any("@" in parsed.get(key, "") for key in ("host", "hostaddr", "port", "dbname")):
        return None
    if not re.fullmatch(r"[0-9,\s]*", parsed.get("port", "")):
        return None
    return parsed


def describe(exc: BaseException, url: str | None) -> str:
    """The text of ``exc``, or a fixed message when ``url`` has no single reading."""
    message = str(exc)
    if url:
        try:
            parsed = _parsed(url)
        except ImportError:
            parsed = {}  # No driver, so the text is not a driver's.
        if parsed is None:
            return INVALID_CONNECTION_STRING.format(kind=type(exc).__name__)
        message = message.replace(url, "<redacted SPRINTCTL_URL>")
        for secret in (parsed.get("password"), parsed.get("sslpassword"), *_WRITTEN.findall(url)):
            if secret:
                message = message.replace(secret, "<redacted>")
    return re.sub(r"(postgres(?:ql)?://)[^\s@]+@", r"\1<redacted>@", message, flags=re.IGNORECASE)


_ANY_URI = r"[a-z][a-z0-9+.-]*://[^\s/]*:.*@"
_CREDENTIAL = re.compile(rf"\s*{_ANY_URI}|(?:.*[\s?&])?(?:ssl)?password\s*=", re.IGNORECASE | re.DOTALL)
#: An argument that starts as a connection string. Prose that mentions one later is left alone.
_CONNECTION_ARGUMENT = re.compile(
    r"\s*(?:postgres[a-z0-9+]*://[^\s/]*:.*@|(?:host|hostaddr|port|user|dbname|password)\s*=(?:.*\s)?password\s*=|password\s*=)",
    re.IGNORECASE | re.DOTALL,
)
_URL_OPTIONS = ("--url", "--source-url")


def misplaced_connection_string(args: Sequence[str], environ: Mapping[str, str]) -> str | None:
    """Name the setting or argument that wrongly holds a connection string.

    A path, a mode or a repository name is repeated in output and in errors.
    A connection string put there by mistake would be repeated with it, so it
    is refused before anything can print it, and is not repeated here either.
    """
    for name, value in environ.items():
        if name.startswith("SPRINTCTL_") and not name.endswith("_URL") and _CREDENTIAL.match(value):
            return f"{name} holds a connection string, but expects another kind of value; only SPRINTCTL_URL takes one"
    previous = ""
    for argument in args:
        option, separator, value = argument.partition("=") if argument.startswith("--") else ("", "", argument)
        if previous not in _URL_OPTIONS and not (separator and option in _URL_OPTIONS):
            if _CONNECTION_ARGUMENT.match(value if separator else argument):
                where = f"the value of {previous}" if previous.startswith("--") else option or "an argument"
                return f"{where} is a connection string; pass it with --url or SPRINTCTL_URL"
        previous = argument
    return None
