"""The --budget value: a whole number of bytes, or a human size in binary units (200G, 1.5T)."""

import re

_UNITS = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40, "P": 1 << 50}
_SIZE = re.compile(r"([0-9]+(?:\.[0-9]+)?)[ \t]*([A-Za-z]*)")


def parse_budget(text, minimum=1):
    """--budget as a byte count. Raises ValueError with the message the user needs when it is not one."""
    match = _SIZE.fullmatch((text or "").strip())
    if not match:
        raise ValueError("use a size like 200G or 1.5T (binary units), or a whole number of bytes")
    number, unit = match.group(1), match.group(2).upper()
    for suffix in ("B", "I"):  # 200GB, 200GiB and 200B all mean the binary unit here
        if unit.endswith(suffix):
            unit = unit[:-1]
    if unit not in _UNITS:
        raise ValueError("use a size unit of K, M, G, T or P (binary), or no unit for bare bytes")
    size = int(float(number) * _UNITS[unit])
    if size < minimum:
        raise ValueError("use a budget above zero bytes")
    return size
