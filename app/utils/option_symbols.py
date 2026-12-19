"""OCC option-symbol identity helpers shared by options providers."""

import re

_PADDED_OCC = re.compile(r"^[A-Z0-9 ]{6}\d{6}[CP]\d{8}$")
_COMPACT_OCC = re.compile(r"^([A-Z0-9]{1,6})\d{6}[CP]\d{8}$")


def occ_option_root(symbol: str | None) -> str | None:
    """Return the root of a padded or compact OCC contract identifier."""
    if not isinstance(symbol, str):
        return None
    stripped = symbol.strip().upper().removeprefix("O:")
    if _PADDED_OCC.fullmatch(stripped):
        root = stripped[:6].strip()
        return root if root and any(ch.isalpha() for ch in root) else None
    match = _COMPACT_OCC.fullmatch(stripped)
    if match is None:
        return None
    root = match.group(1)
    return root if any(ch.isalpha() for ch in root) else None


def option_root(value: str | None, symbol: str | None = None) -> str | None:
    """Prefer explicit provider metadata, falling back to an OCC identifier."""
    root = value.strip().upper() if isinstance(value, str) else ""
    return root or occ_option_root(symbol)


def normalized_option_symbol(symbol: str) -> str:
    """Normalize whitespace and case without losing the root of an OCC symbol."""
    return " ".join(symbol.split()).upper()
