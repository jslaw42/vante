"""Which domain names vante takes, checked with the stdlib."""

import ipaddress
import re
import unicodedata

# What vante takes as a domain (vante.schema.normalize_domain), checked with the stdlib:
# ASCII labels of letters, digits, `-` and `_`, and A-labels whose decoded U-label satisfies
# RFC 5891 (NFC, hyphen restrictions, no initial combiner), RFC 5892 (allowed categories,
# NFKC/casefold stability, §2.6 PVALID/DISALLOWED exceptions, Appendix A CONTEXTO/CONTEXTJ)
# and RFC 5893 (Bidi rule).
_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
_MAX_NAME_LENGTH = 253
_U_LABEL_CATEGORIES = frozenset({"Ll", "Lm", "Lo", "Mn", "Mc", "Nd"})
_IDNA_PVALID_EXCEPTIONS = frozenset({"\u00df", "\u03c2", "\u06fd", "\u06fe", "\u0f0b", "\u3007"})

# RFC 5892 §2.6 DISALLOWED, Default_Ignorable, Hangul Jamo, variation selectors, and combining
# musical/symbol marks that pass category+NFKC stability in stdlib unicodedata but are
# DISALLOWED by IDNA 2008 (`idna.idnadata`).
_IDNA_DISALLOWED_RANGES: tuple[tuple[int, int], ...] = (
    (0x034F, 0x034F),
    (0x0640, 0x0640),
    (0x07FA, 0x07FA),
    (0x1100, 0x11FF),
    (0x17B4, 0x17B5),
    (0x180B, 0x180D),
    (0x180F, 0x180F),
    (0x20D0, 0x20DC),
    (0x20E1, 0x20E1),
    (0x20E5, 0x20F0),
    (0x302E, 0x302F),
    (0x3031, 0x3035),
    (0x303B, 0x303B),
    (0xA960, 0xA97C),
    (0xD7B0, 0xD7C6),
    (0xD7CB, 0xD7FB),
    (0xFE00, 0xFE0F),
    (0x1D165, 0x1D169),
    (0x1D16D, 0x1D172),
    (0x1D17B, 0x1D182),
    (0x1D185, 0x1D18B),
    (0x1D1AA, 0x1D1AD),
    (0x1D242, 0x1D244),
    (0xE0100, 0xE01EF),
)
_VIRAMA_COMBINING_CLASS = 9
_BIDI_RTL_CATEGORIES = frozenset({"AL", "AN", "R"})
_BIDI_RTL_FIRST = frozenset({"AL", "R"})
_BIDI_RTL_ALLOWED = frozenset({"AL", "AN", "EN", "ET", "R", "CS", "NSM", "BN", "ON", "ES"})
_BIDI_RTL_VALID_ENDING = frozenset({"AL", "AN", "EN", "R"})
_BIDI_LTR_ALLOWED = frozenset({"EN", "L", "ET", "CS", "NSM", "BN", "ON", "ES"})
_BIDI_LTR_VALID_ENDING = frozenset({"L", "EN"})


def is_valid_ascii_name(name: str) -> bool:
    """Syntactic ASCII DNS domain check (no Unicode decoding of `xn--` labels)."""
    if not name or not name.isascii() or len(name) > _MAX_NAME_LENGTH:
        return False
    if not all(_LABEL.fullmatch(label) for label in name.split(".")):
        return False
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return True
    return False


def is_valid_name(name: str) -> bool:
    return is_valid_ascii_name(name) and all(_is_valid_label(label) for label in name.split("."))


def is_valid_output_host(host: str, parent: str) -> bool:
    """Validate a discovered subdomain; `parent` was already normalized by vante."""
    if not is_valid_ascii_name(host):
        return False
    prefix = host.removesuffix(f".{parent}")
    return all(_is_valid_label(label) for label in prefix.split("."))


def _is_valid_label(label: str) -> bool:
    if not _LABEL.fullmatch(label):
        return False
    if not label.startswith("xn--"):
        return True
    try:
        decoded = label[4:].encode("ascii").decode("punycode")
    except UnicodeError:
        return False
    if (
        not decoded
        or decoded.isascii()
        or unicodedata.normalize("NFC", decoded) != decoded
        or decoded.startswith("-")
        or decoded.endswith("-")
        or decoded[2:4] == "--"
        or unicodedata.category(decoded[0]).startswith("M")
        or not all(
            _is_valid_u_label_char(ch) or _is_valid_context_char(decoded, index)
            for index, ch in enumerate(decoded)
        )
        or not _check_arabic_indic_digits(decoded)
        or not _check_bidi(decoded)
    ):
        return False
    return decoded.encode("punycode").decode("ascii") == label[4:]


def _is_valid_u_label_char(ch: str) -> bool:
    if ch == "-" or ch in _IDNA_PVALID_EXCEPTIONS:
        return True
    cp = ord(ch)
    if any(lo <= cp <= hi for lo, hi in _IDNA_DISALLOWED_RANGES):
        return False
    if unicodedata.category(ch) not in _U_LABEL_CATEGORIES:
        return False
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", ch).casefold()) == ch


def _is_valid_context_char(label: str, index: int) -> bool:
    """RFC 5892 Appendix A CONTEXTO and virama-based CONTEXTJ rules."""
    ch = label[index]
    if ch == "\u00b7":  # MIDDLE DOT (Appendix A.3)
        return 0 < index < len(label) - 1 and label[index - 1] == "l" and label[index + 1] == "l"
    if ch == "\u0375":  # GREEK LOWER NUMERAL SIGN (Appendix A.4)
        return index + 1 < len(label) and _is_greek(label[index + 1])
    if ch in {"\u05f3", "\u05f4"}:  # HEBREW GERESH / GERSHAYIM (Appendix A.5/A.6)
        return index > 0 and _is_hebrew(label[index - 1])
    if ch == "\u30fb":  # KATAKANA MIDDLE DOT (Appendix A.7)
        return any(_is_hiragana_katakana_han(other) for other in label)
    if ch in {"\u200c", "\u200d"}:  # ZWNJ / ZWJ after Virama (Appendix A.1/A.2)
        return index > 0 and unicodedata.combining(label[index - 1]) == _VIRAMA_COMBINING_CLASS
    return False


def _is_greek(ch: str) -> bool:
    if ch == "\u0375":
        return True
    cp = ord(ch)
    return (
        cp >= 0x0370
        and cp != 0x0374
        and "GREEK" in unicodedata.name(ch, "")
        and unicodedata.category(ch) in {"Ll", "Lm", "Lo", "Lu", "Mn"}
    )


def _is_hebrew(ch: str) -> bool:
    return 0x0591 <= ord(ch) <= 0x05F4 and unicodedata.category(ch) in {"Lo", "Mn", "Po"}


def _is_hiragana_katakana_han(ch: str) -> bool:
    if ch in {"\u3005", "\u3007"}:
        return True
    if ch in {"\u30fb", "\u30fc"}:
        return False
    name = unicodedata.name(ch, "")
    if "HALFWIDTH" in name:
        return False
    return (
        "HIRAGANA" in name
        or "KATAKANA" in name
        or "CJK UNIFIED IDEOGRAPH" in name
        or "CJK COMPATIBILITY IDEOGRAPH" in name
    ) and unicodedata.category(ch) in {"Lo", "Lm", "Nl"}


def _check_arabic_indic_digits(label: str) -> bool:
    """RFC 5892 Appendix A.8/A.9: Arabic-Indic and Extended Arabic-Indic digits cannot mix."""
    has_arabic_indic = any(0x0660 <= ord(ch) <= 0x0669 for ch in label)
    has_extended = any(0x06F0 <= ord(ch) <= 0x06F9 for ch in label)
    return not (has_arabic_indic and has_extended)


def _check_bidi(label: str) -> bool:
    """RFC 5893 Bidi rule for a decoded U-label."""
    directions = [unicodedata.bidirectional(ch) for ch in label]
    if any(direction == "" for direction in directions):
        return False
    if not any(direction in _BIDI_RTL_CATEGORIES for direction in directions):
        return True
    # Rule 1: first character must be L, R or AL.
    first = directions[0]
    if first in _BIDI_RTL_FIRST:
        # Rules 2, 3, 4 for RTL labels.
        if not all(direction in _BIDI_RTL_ALLOWED for direction in directions):
            return False
        if "EN" in directions and "AN" in directions:
            return False
        last_non_nsm = next((d for d in reversed(directions) if d != "NSM"), "")
        return last_non_nsm in _BIDI_RTL_VALID_ENDING
    if first == "L":
        # Rules 5, 6 for LTR labels in a Bidi context.
        if not all(direction in _BIDI_LTR_ALLOWED for direction in directions):
            return False
        last_non_nsm = next((d for d in reversed(directions) if d != "NSM"), "")
        return last_non_nsm in _BIDI_LTR_VALID_ENDING
    return False
