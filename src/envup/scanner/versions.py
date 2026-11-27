"""Pick a concrete runtime version that satisfies a version constraint."""

from __future__ import annotations

import re

_CLAUSE = re.compile(r"^(\^|~=|~|>=|<=|==|!=|>|<|=)?v?(\d+(?:\.(?:\d+|x|X|\*))*)")
_LATEST = 10**6


def _parts(text: str) -> tuple[int, ...]:
    numbers: list[int] = []
    for piece in text.split("."):
        if not piece.isdigit():
            break
        numbers.append(int(piece))
    return tuple(numbers)


def _pad(value: tuple[int, ...], filler: int, size: int = 4) -> tuple[int, ...]:
    return (value + (filler,) * size)[:size]


def _satisfies(candidate: tuple[int, ...], operator: str, wanted: tuple[int, ...]) -> bool:
    # A candidate such as "22" stands for the newest release of that line.
    newest = _pad(candidate, _LATEST)
    floor = _pad(wanted, 0)
    shared = min(len(candidate), len(wanted))
    if operator in ("", "=", "=="):
        return candidate[:shared] == wanted[:shared]
    if operator == "!=":
        return candidate[:shared] != wanted[:shared]
    if operator == ">=":
        return newest >= floor
    if operator == ">":
        return newest > floor
    if operator == "<=":
        return candidate[: len(wanted)] <= wanted
    if operator == "<":
        return candidate[: len(wanted)] < wanted
    if operator == "^":
        return candidate[:1] == wanted[:1] and newest >= floor
    if operator == "~":
        depth = min(shared, 2)
        return candidate[:depth] == wanted[:depth] and newest >= floor
    if operator == "~=":
        depth = max(len(wanted) - 1, 1)
        return candidate[:depth] == wanted[:depth] and newest >= floor
    return False


def _clauses(alternative: str) -> list[tuple[str, tuple[int, ...]]]:
    text = alternative.strip()
    hyphen = re.match(r"^v?([\d.]+)\s+-\s+v?([\d.]+)$", text)
    if hyphen:
        return [(">=", _parts(hyphen.group(1))), ("<=", _parts(hyphen.group(2)))]
    text = re.sub(r"(\^|~=|~|>=|<=|==|!=|>|<|=)\s+", r"\1", text)
    result = []
    for token in re.split(r"[,\s]+", text):
        match = _CLAUSE.match(token)
        if match:
            result.append((match.group(1) or "", _parts(match.group(2))))
    return result


def pick_version(constraint: str, candidates: list[str]) -> str | None:
    """Return the first candidate (in preference order) that fits ``constraint``.

    When no candidate fits, fall back to the lowest version the constraint names.
    ``None`` means the constraint could not be understood at all.
    """
    alternatives = [c for c in (_clauses(a) for a in re.split(r"\|\|?", constraint)) if c]
    if not alternatives:
        return None
    for candidate in candidates:
        value = _parts(candidate)
        if any(all(_satisfies(value, op, wanted) for op, wanted in alt) for alt in alternatives):
            return candidate
    for operator, wanted in alternatives[0]:
        if operator not in ("<", "<=", "!="):
            size = len(candidates[0].split("."))
            return ".".join(str(n) for n in wanted[:size])
    return None
