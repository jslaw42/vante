"""The normalization of registry identifiers, one rule for each scheme (ADR-0035)."""

import re
import unicodedata
from collections.abc import Callable
from string import ascii_uppercase

from vante.schema.entities._types import InvalidIdentifierError


def _company_number(value: str) -> str:
    return value.zfill(8) if value.isdigit() else value.upper()


def _rir_org(value: str) -> str:
    rir, _, handle = value.partition(":")
    return f"{rir.lower()}:{handle.upper()}"


def _siren(value: str) -> str:
    siren = "".join(value.split())
    if siren == "000000000":  # A placeholder, though its check digit is right.
        raise InvalidIdentifierError(f"not a SIREN: {value!r}")
    # The last digit is a Luhn check digit: every second digit from the right counts double.
    doubled = (int(digit) * (1 + i % 2) for i, digit in enumerate(reversed(siren)))
    if sum(n - 9 if n > 9 else n for n in doubled) % 10:
        raise InvalidIdentifierError(f"not a SIREN, its check digit is wrong: {value!r}")
    return siren


def _fr_officer(value: str) -> str:
    siren, name, born = value.split(":")
    letters = unicodedata.normalize("NFKD", name)
    plain = "".join(char for char in letters if not unicodedata.combining(char))
    key = " ".join(plain.casefold().split())
    if not key or ":" in key:  # NFKD can turn another character into a colon.
        raise InvalidIdentifierError(f"not an officer's name: {value!r}")
    return f"{_siren(siren)}:{key}:{born}"


_GERMAN_REGISTERS: dict[str, str] = {
    name.lower(): name for name in ("HRA", "HRB", "GnR", "GsR", "PR", "VR")
}

# Register departments with a code of their own, mapped to their court's: four in
# Baden-Württemberg, and the association registers of nine Saarland courts. The other
# departments add a letter to the court's code, as in `F1103R`, which is dropped.
_GERMAN_COURT_ALIASES = {
    "B8534": "B2609",  # Stuttgart
    "B8535": "B1601",  # Mannheim
    "B8536": "B1204",  # Freiburg
    "B8537": "B2805",  # Ulm
    "V1120": "V1105",  # Neunkirchen
    "V1121": "V1110",  # Saarlouis
    "V1122": "V1102",  # Homburg
    "V1123": "V1111",  # St. Ingbert
    "V1124": "V1107",  # Ottweiler
    "V1125": "V1103",  # Lebach
    "V1126": "V1112",  # St. Wendel
    "V1127": "V1104",  # Merzig
    "V1128": "V1115",  # Völklingen
}

# These courts have one suffix, which sources often leave out: Berlin, Cottbus,
# Frankfurt (Oder), Neuruppin and Potsdam.
_GERMAN_COURT_SUFFIXES = {"F1103": "B", "G1103": "CB", "G1207": "FF", "G1309": "NP", "G1312": "P"}

# Bremen, Flensburg, Kiel, Lübeck and Pinneberg took over other courts' registers, and only a
# suffix tells the numbers apart, as in `18394 FL`.
_GERMAN_COURTS_NEEDING_A_SUFFIX = frozenset({"H1101", "X1112", "X1517", "X1721", "X1321"})

_BERLIN = "F1103"


def _de_register(value: str) -> str:
    register, court, number = value.split("-")
    court = court.upper()[:5]  # Without a register department's letter.
    court = _GERMAN_COURT_ALIASES.get(court, court)
    number = "".join(number.split()).upper().lstrip("0")
    digits = number.rstrip(ascii_uppercase)
    suffix = number.removeprefix(digits)
    register = _GERMAN_REGISTERS[register.lower()]
    # Berlin numbers its associations twice, as `B` and as `Nz`.
    berlin_association = court == _BERLIN and register == "VR"
    if court in _GERMAN_COURTS_NEEDING_A_SUFFIX or berlin_association:
        if not suffix:
            raise InvalidIdentifierError(f"this court's numbers need their suffix: {value!r}")
    elif suffix and suffix != _GERMAN_COURT_SUFFIXES.get(court):
        raise InvalidIdentifierError(f"not a suffix of this court: {value!r}")
    else:
        number = digits
    return f"{register}-{court}-{number}"


_SIREN = r"[0-9](?:\s*[0-9]){8}"

# Each scheme supplies the accepted value format and its canonical form (ADR-0035).
_REGISTRY_SCHEMES: dict[str, tuple[str, Callable[[str], str]]] = {
    "lei": (r"[a-zA-Z0-9]{18}[0-9]{2}", str.upper),
    "gb-coh": (r"[0-9]{1,8}|[a-zA-Z0-9]{8}", _company_number),
    "gb-coh-officer": (r"[a-zA-Z0-9_-]+", str),  # Opaque, case-sensitive ID.
    "rir-org": (r"[A-Za-z]+:[A-Za-z0-9_.-]+", _rir_org),
    "fr-siren": (_SIREN, _siren),
    "fr-officer": (rf"{_SIREN}:[^:]+:[0-9]{{4}}-(?:0[1-9]|1[0-2])", _fr_officer),
    "de-register": (
        rf"(?ai:{'|'.join(_GERMAN_REGISTERS)})-[A-Za-z][0-9]{{4}}[A-Za-z]?"
        r"-0*[1-9][0-9]*\s*[A-Za-z]{0,3}",
        _de_register,
    ),
}
REGISTRY_IDENTIFIER_PATTERN = rf"^({'|'.join(_REGISTRY_SCHEMES)}):.+$"


def normalize_registry_identifier(identifier: str) -> str:
    """Canonical scheme:value for a Person or Organization."""
    scheme, _, value = identifier.strip().partition(":")
    rule = _REGISTRY_SCHEMES.get(scheme)
    if rule is None or not re.fullmatch(rule[0], value):
        raise InvalidIdentifierError(f"invalid registry identifier: {identifier!r}")
    return f"{scheme}:{rule[1](value)}"
