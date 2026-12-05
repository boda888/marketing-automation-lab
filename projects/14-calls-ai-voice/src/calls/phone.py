"""Phone numbers as one E.164 key, or `None` — never a guess.

A dialer queue entry (Aircall Power Dialer `dialer_campaign/phone_numbers`) carries nothing
but the number, so the number is the only join back to the lead. Two spellings of one number
must give one key, and a number whose country is not written down is refused rather than
completed with a default country: guessing it is how a lead in one country gets dialled at a
number that belongs to someone else.
"""

from __future__ import annotations

import re

PLACEHOLDERS = {"", "unknown", "n/a", "na", "none", "null", "-", "tbd", "not found", "0"}
_SEPARATORS = re.compile(r"[\s\-.()/ ]")
_E164 = re.compile(r"\+[1-9]\d{7,14}")


def normalise_phone(raw: object) -> str | None:
    """Return `+<digits>` (E.164: country code first, 8-15 digits) or `None`.

    Accepted: `+44 20 7946 0000`, `+1 (555) 010-0000`, `0044 20 7946 0000` (international
    `00` prefix). Refused (`None`): placeholders such as `"Unknown"`, numbers without a
    country code (`(555) 010-0000`, `020 7946 0000`), extensions (`x12`, `ext. 12` — a
    dialer queue cannot press them), letters, too short or too long.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if text.lower() in PLACEHOLDERS:
        return None
    compact = _SEPARATORS.sub("", text)
    if compact.startswith("00"):
        compact = "+" + compact[2:]
    return compact if _E164.fullmatch(compact) else None
