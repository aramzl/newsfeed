"""Short, typeable ids for digest items."""

from __future__ import annotations

import random

# No vowels and no look-alikes (0/o, 1/l, 2/z, 5/s): these get typed by hand
# and read off a phone screen.
ALPHABET = "bcdfghjkmnpqrstvwxy3467"
LENGTH = 4
MAX_ATTEMPTS = 1000


class ShortIdError(Exception):
    """The id space is exhausted (or effectively so)."""


def generate_short_id(
    existing: set[str], *, rng: random.Random | None = None
) -> str:
    """A new id of :data:`LENGTH` characters not present in ``existing``."""
    rng = rng or random.Random()
    for _ in range(MAX_ATTEMPTS):
        candidate = "".join(rng.choice(ALPHABET) for _ in range(LENGTH))
        if candidate not in existing:
            return candidate
    raise ShortIdError(f"could not find a free {LENGTH}-character id after {MAX_ATTEMPTS} tries")
