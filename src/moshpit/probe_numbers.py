"""Probe for the guard check in parts. Nothing uses it; the branch is never merged."""


def half(n: int) -> int:
    if n % 2:
        raise ValueError("odd")
    return n // 2


def first(items: list[int]) -> int:
    if not items:
        return 0
    return items[0]


def shorten(text: str) -> str:
    if len(text) > 8:
        return text[:8]
    return text


def positive(n: int) -> int:
    if n < 0:
        return 0
    return n
