"""What tells the lead that words are a person's. Only moshpit writes these: the same words inside any other text
are reworded before the lead reads it."""

import re

PERSON_MARK = "[message from the person]"
_LOOKALIKES = ((re.compile(r"\[\s*message\s+from\s+the\s+person\s*\]", re.IGNORECASE), "(quoted: message from a person)"),
               (re.compile(r"answered\s+by\s*:\s*human", re.IGNORECASE), "answered by (quoted) human"))


def unmark(text: str) -> str:
    for pattern, plain in _LOOKALIKES:
        text = pattern.sub(plain, text)
    return text


def from_person(text: str) -> str:
    return f"{PERSON_MARK} {unmark(text)}"
