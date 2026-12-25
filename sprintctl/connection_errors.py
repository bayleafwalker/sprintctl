"""Describe a failed PostgreSQL connection without repeating a credential.

The driver quotes whatever part of a connection string or PG* variable it could
not use. When a password holds an unencoded reserved character, that part can
be a piece of the password, reported as a host, a port or an option. No search
can find such a piece reliably, so the driver's text is never used: a failure
is described by one of the fixed reasons below.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

INVALID = "invalid connection string; percent-encode reserved characters in the user name and password"
UNKNOWN = "connection failed; check the host, port, database, user and TLS settings"
#: Refusal codes of a served call that may be shown. Any other is only counted
#: as a refusal: a proxy or a wrong server can put any text there.
SERVER_CODES = frozenset({
    "authority-denied", "authority-required", "credential-invalid", "identity-invalid",
    "identity-required", "identity-revoked", "principal-epoch-stale", "repo-unauthorized",
})
#: First match wins. The patterns only choose a reason; what they match is not shown.
_REASONS = tuple((re.compile(pattern, re.IGNORECASE), reason) for pattern, reason in (
    (r"password authentication failed|no password supplied", "the server refused the user name or password"),
    (r"no pg_hba\.conf entry", "the server does not allow this client, user or database"),
    (r"(database|role) .* does not exist", "the database or role does not exist"),
    (r"too many (clients|connections)|remaining connection slots", "the server has no free connections"),
    (r"starting up|shutting down|in recovery mode", "the server is starting or stopping"),
    (r"timeout|timed out", "the connection timed out"),
    (r"connection refused", "connection refused; check that the server runs on that host and port"),
    (r"resolve host|translate host|name or service not known", "the host name was not found; if the password "
     "holds a reserved character such as @, percent-encode it"),
    (r"no route to host|network is unreachable", "the host cannot be reached"),
    (r"certificate|\bssl\b|\btls\b", "TLS was refused or could not be verified"),
    (r"no such file or directory", "there is no server on the local socket"),
))
_SERVED_REASONS = tuple((re.compile(pattern, re.IGNORECASE), reason) for pattern, reason in (
    (r"timeout|timed out", "the server did not answer in time"),
    (r"connection refused|all connection attempts failed", "connection refused; check that the server runs"),
    (r"resolve host|translate host|name or service not known|name resolution", "the server's host name was not found"),
    (r"no route to host|network is unreachable", "the server cannot be reached"),
    (r"certificate|\bssl\b|\btls\b", "TLS was refused or could not be verified"),
    (r"reset by peer|disconnected", "the server closed the connection"),
))
_INVALID_TYPES = frozenset({"ProgrammingError", "UnicodeError", "UnicodeEncodeError", "ValueError"})


class _Described(str):
    """Text that this module wrote, so describing it again keeps it."""


def describe(exc: BaseException) -> str:
    """A fixed reason for ``exc`` and its type. The text of ``exc`` is never repeated."""
    from .backend import BackendConfigError

    text = exc.args[0] if len(exc.args) == 1 else None
    if isinstance(text, _Described) or isinstance(exc, BackendConfigError):
        return str(exc)
    if type(exc).__name__ in _INVALID_TYPES:
        reason = INVALID
    else:
        message = str(exc)
        reason = next((reason for pattern, reason in _REASONS if pattern.search(message)), UNKNOWN)
    return _Described(f"{reason} ({type(exc).__name__})")


def describe_served(exc: BaseException) -> str:
    """Why a served call failed, keeping only text written for the operator.

    That is a refusal with its code, and this package's own errors. The text of
    any other exception can repeat a setting, a response or a driver's message,
    so it is replaced by a fixed reason and the exception type.
    """
    module = type(exc).__module__
    status = getattr(exc, "status_code", None)
    if isinstance(exc, ModuleNotFoundError):
        return "vuoro-client is not installed. Install sprintctl[served]"
    if getattr(exc, "code", None) == "transport-error":
        return f"transport-error: the server answered HTTP {status} without a usable result"
    if module == "vuoro_client.errors" or module.partition(".")[0] == "sprintctl":
        return str(exc).strip() or type(exc).__name__
    seen: BaseException | None = exc
    while seen is not None:
        message = f"{type(seen).__name__}: {seen}"
        reason = next((reason for pattern, reason in _SERVED_REASONS if pattern.search(message)), None)
        if reason:
            return f"{reason} ({type(exc).__name__})"
        seen = seen.__cause__ or seen.__context__
    return f"the served client failed; run 'sprintctl doctor' to check the profile and the server ({type(exc).__name__})"


def driver_missing() -> RuntimeError:
    return RuntimeError(_Described("psycopg is not installed. Install sprintctl[remote]."))


#: A PostgreSQL URI anywhere in the value, also mistyped or naming a driver, with or without a password that can be recognised.
_POSTGRES_URI = re.compile(r"postgres(?:ql)?(?:\+[a-z0-9_]+)?(?::/|//)", re.IGNORECASE)
#: Another URI with a user name and password before its path.
_PASSWORD_URI = re.compile(r"[a-z][a-z0-9+.-]*://[^\s/?#]*:[^\s/?#]*@", re.IGNORECASE)
_PASSWORD_FIELD = re.compile(r"(?:^|[\s?&;'\"])(?:ssl|pg)?password\s*=", re.IGNORECASE)
_WEB_LINK = re.compile(r"https?://\S*", re.IGNORECASE)
#: Commands whose --url or --source-url is a connection string.
_CONNECTING_COMMANDS = frozenset({"remote-schema", "migrate-to-remote", "remote-backfill"})
_CONNECTION_OPTIONS = frozenset({"--url", "--source-url"})
#: Options that hold prose or JSON, where text about a connection string is ordinary.
_TEXT_OPTIONS = frozenset({
    "--acceptance", "--assumption", "--context", "--description", "--detail", "--goal", "--label", "--name",
    "--note", "--payload", "--query", "--rationale", "--reason", "--summary", "--tags", "--title",
})
#: Commands where such an option takes a fixed choice or a file, and a refused value is repeated.
_NOT_TEXT = {("item", "status"): "--reason", ("result", "packet"): "--acceptance"}


def is_connection_string(value: str) -> bool:
    """Whether ``value`` is or contains a connection string. A web link is one only with a user and password."""
    return bool(
        _POSTGRES_URI.search(value) or _PASSWORD_URI.search(value)
        or _PASSWORD_FIELD.search(_WEB_LINK.sub("", value))
    )


def _command(args: Sequence[str]) -> tuple[str, ...]:
    """The first two command names in ``args``, after the options of the root command."""
    names: list[str] = []
    skip = False
    for argument in args:
        if skip:
            skip = False
        elif argument.startswith("-"):
            skip = argument == "--repo-id"
        else:
            names.append(argument)
    return tuple(names[:2])


def split_connection_string(args: Sequence[str]) -> str | None:
    """What to say about a word that a connecting command did not expect.

    An unquoted connection string with a space in it arrives as two arguments,
    and the second one can be the rest of the password.
    """
    options = {argument.partition("=")[0] for argument in args}
    if _command(args)[:1] and _command(args)[0] in _CONNECTING_COMMANDS and options & _CONNECTION_OPTIONS:
        return "unexpected extra argument; put quotes around the connection string"
    return None


def misplaced_connection_string(args: Sequence[str], environ: Mapping[str, str]) -> str | None:
    """Name the setting or argument that wrongly holds a connection string.

    A path, a mode or a repository name is repeated in output and in errors.
    A connection string put there by mistake would be repeated with it, so it
    is refused before anything can print it, and is not repeated here either.
    """
    for name, value in environ.items():
        if name.startswith("SPRINTCTL_") and not name.endswith("_URL") and is_connection_string(value):
            return f"{name} holds a connection string, but expects another kind of value; only SPRINTCTL_URL and SPRINTCTL_SOURCE_URL take one"
    command = _command(args)
    connecting = command[:1] and command[0] in _CONNECTING_COMMANDS
    prose = _TEXT_OPTIONS - {_NOT_TEXT.get(command)}
    previous = ""
    for argument in args:
        head, separator, tail = argument.partition("=")
        if separator and re.fullmatch(r"--[a-z][a-z0-9-]*", head):
            option, value = head, tail
        else:
            option, value = previous, argument
        previous = argument if re.fullmatch(r"--[a-z][a-z0-9-]*", argument) else ""
        if option in prose or (connecting and option in _CONNECTION_OPTIONS):
            continue
        if is_connection_string(value):
            where = f"the value after {option}" if option else "an argument"
            return (f"{where} is a connection string; pass one only in SPRINTCTL_URL, or as --url of a PostgreSQL command, "
                    "or for the source of remote-backfill in SPRINTCTL_SOURCE_URL or --source-url")
    return None
