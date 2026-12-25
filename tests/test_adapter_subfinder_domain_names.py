"""The subfinder wrapper's check of domain names agrees with vante's and with IDNA."""

import unicodedata

import idna.core
import idna.idnadata
import idna.intranges
import pytest

from subfinder import domain_names
from vante.schema.entities import InvalidIdentifierError, normalize_domain


@pytest.mark.parametrize(
    ("domain", "expected"),
    [
        ("xn--strae-oqa.example.com", True),  # German sharp s
        ("xn--mnchen-3ya.example.com", True),  # German u-umlaut
        ("xn--bcher-kva.example", True),  # German u-umlaut
        ("xn--mgbh0fb.example.com", True),  # Arabic RTL
        ("xn--5dbqzzl.example.com", True),  # Hebrew RTL
        ("xn--1-ymcl5hc.example.com", True),  # Arabic RTL + European digit
        ("xn--mgbh0fb7l.example.com", True),  # Arabic RTL + Arabic-Indic digit
        ("xn--ll-0ea.example.com", True),  # U+00B7 MIDDLE DOT between l and l (CONTEXTO)
        ("xn--wva4j.example.com", True),  # U+0375 GREEK LOWER NUMERAL SIGN before Greek (CONTEXTO)
        ("xn--4db4e.example.com", True),  # U+05F3 HEBREW GERESH after Hebrew (CONTEXTO)
        ("xn--4db6e.example.com", True),  # U+05F4 HEBREW GERSHAYIM after Hebrew (CONTEXTO)
        ("xn--ccke4x.example.com", True),  # U+30FB KATAKANA MIDDLE DOT with Katakana (CONTEXTO)
        ("xn--11ba1o090g.example.com", True),  # U+200D ZWJ after virama (CONTEXTJ)
        ("xn--a-0cg.example.com", True),  # U+0F0B PVALID exception
        ("xn--a-j4t.example.com", True),  # U+3007 PVALID exception
        ("xn--mgb14b.example.com", True),  # U+06FD PVALID exception
        ("_dmarc.example.com", True),  # service label with underscore
        ("xn--pgba0a3c.example.com", False),  # U+0640 ARABIC TATWEEL (RFC 5892 §2.6 DISALLOWED)
        ("xn--al-0ea.example.com", False),  # U+00B7 MIDDLE DOT not between l and l
        ("xn--a-jib.example.com", False),  # U+0375 before non-Greek
        ("xn--a-0jc.example.com", False),  # U+05F3 after non-Hebrew
        ("xn--a-iju.example.com", False),  # U+30FB without Hiragana/Katakana/Han
        ("xn--ab-m1t.example.com", False),  # U+200D ZWJ without virama
        ("xn--a-bqc.example.com", False),  # mixed L + AN (RFC 5893 Bidi violation)
        ("xn--jos-1ea30a.example.net", False),  # mojibake
        ("xn--1-ymcl5hc6o.example.com", False),  # RTL mixing EN + AN
        ("xn--ab--cd-gua.example.com", False),  # hyphens in 3rd/4th position
        ("xn--9hb20a.example.com", False),  # mixed Arabic-Indic + Extended Arabic-Indic
        ("xn--1-zmcl5hc.example.com", False),  # RTL starting with EN
        ("xn----ymcl5hc.example.com", False),  # U-label starting with hyphen
        ("xn--a-ymcl5hc.example.com", False),  # RTL containing L
        ("xn--le-1b1n.example.com", False),  # NFKC-unstable fi ligature
        ("1.2.3.4", False),  # IPv4 address
    ],
)
def test_domain_validation_matches_vante_normalize_domain_on_idna_edge_cases(
    domain: str, expected: bool
) -> None:
    try:
        normalize_domain(domain)
        vante_accepts = True
    except InvalidIdentifierError:
        vante_accepts = False

    assert vante_accepts is expected
    assert domain_names.is_valid_name(domain) is expected


def test_u_label_character_checks_have_zero_false_positives_against_idna() -> None:
    pvalid = idna.idnadata.codepoint_classes["PVALID"]
    scripts = idna.idnadata.scripts

    char_false_positives: list[int] = []
    greek_false_positives: list[int] = []
    hebrew_false_positives: list[int] = []
    cjk_false_positives: list[int] = []
    virama_false_positives: list[int] = []

    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        ch = chr(cp)
        is_arabic_indic_digit = (0x0660 <= cp <= 0x0669) or (0x06F0 <= cp <= 0x06F9)
        if domain_names._is_valid_u_label_char(ch) and not (
            idna.intranges.intranges_contain(cp, pvalid) or is_arabic_indic_digit
        ):
            char_false_positives.append(cp)
        if domain_names._is_greek(ch) and not idna.intranges.intranges_contain(
            cp, scripts["Greek"]
        ):
            greek_false_positives.append(cp)
        if domain_names._is_hebrew(ch) and not idna.intranges.intranges_contain(
            cp, scripts["Hebrew"]
        ):
            hebrew_false_positives.append(cp)
        if domain_names._is_hiragana_katakana_han(ch) and not (
            idna.intranges.intranges_contain(cp, scripts["Hiragana"])
            or idna.intranges.intranges_contain(cp, scripts["Katakana"])
            or idna.intranges.intranges_contain(cp, scripts["Han"])
        ):
            cjk_false_positives.append(cp)
        if (
            unicodedata.combining(ch) == domain_names._VIRAMA_COMBINING_CLASS
            and idna.core._combining_class(cp) != 9
        ):
            virama_false_positives.append(cp)

    assert char_false_positives == []
    assert greek_false_positives == []
    assert hebrew_false_positives == []
    assert cjk_false_positives == []
    assert virama_false_positives == []
