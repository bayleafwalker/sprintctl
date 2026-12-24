"""Compare authenticated principals across epochs.

A gateway principal is ``<issuer>:<subject>:<epoch>``. A new epoch replaces the
credentials of the same subject, so rules such as "nobody approves their own
work" compare issuer and subject only.

Reviews of outcome reports use an older rule that drops the last part whatever
it is. The two agree on every gateway principal.
"""
from __future__ import annotations

import re

_WITH_EPOCH = re.compile(r"(.+:.+):[0-9]+", re.DOTALL)


def without_epoch(principal_id: str) -> str:
    """``principal_id`` without its epoch; an id of another form is returned whole."""
    match = _WITH_EPOCH.fullmatch(principal_id)
    return match[1] if match else principal_id


def same_principal(left: str, right: str) -> bool:
    return without_epoch(left) == without_epoch(right)
