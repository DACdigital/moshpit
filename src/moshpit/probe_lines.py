"""Probe for the guard check's log. Not to be merged."""


def first(a):
    if a < 0:
        raise ValueError("negative")
    return a


def second(a):
    if a > 9:
        raise ValueError("too large")
    return a


def third(a):
    if a == 0:
        raise ValueError("zero")
    return a
