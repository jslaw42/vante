"""How the French company search reads a person's name.

The search takes first names and a family name apart, and compares them word by word. These rules
follow its published code and index settings, so that an officer it finds is recognised here.
"""

import re
import unicodedata
from dataclasses import dataclass

_PARTICLES = frozenset("à au aux dans de des du et la le les par un une".split())  # noqa: SIM905
"""Words the source drops from a name before it searches."""

_STOP_WORDS = (
    "ai aie ait avec c ce ces d elle en es et eu eut eux fut il j je l leur lui m ma mais me mes "
    "moi mon même n ne nos notre nous on ou pas pour que qui s sa se ses sois soit sont suis sur "
    "t ta te tes toi ton tu vos votre vous y étant"
)
_IGNORED = _PARTICLES | frozenset(_STOP_WORDS.split())
"""Words missing from the source's index. It finds nobody for a name with one that isn't a
particle, whoever is registered."""

_ELISION = re.compile(
    r"\b(?:l|m|t|qu|n|s|j|d|c|jusqu|quoiqu|lorsqu|puisqu)['`\u2018\u2019]", re.IGNORECASE
)
_DROPPED = str.maketrans("", "", "'`\u2018\u2019,.")
_LETTERS = str.maketrans({"æ": "ae", "œ": "oe", "ø": "o", "ł": "l", "đ": "d", "\u0131": "i"})
"""Letters the source writes plainly that Unicode doesn't decompose."""


def _words(text: str) -> frozenset[str]:
    """The words of `text` the source compares, without case, accents and punctuation."""
    composed = unicodedata.normalize("NFC", text)
    plain = _ELISION.sub("", composed).translate(_DROPPED).lower()
    # Lowercasing can leave a combining accent, as for a Turkish capital I with its dot.
    kept = [word for word in re.findall(r"[\w\u0300-\u036f]+", plain) if word not in _IGNORED]
    letters = unicodedata.normalize("NFKD", " ".join(kept).casefold().translate(_LETTERS))
    return frozenset("".join(c for c in letters if not unicodedata.combining(c)).split())


def _searchable(text: str) -> bool:
    """Whether the source can find anyone by `text`: every word but a particle must be indexed."""
    words = [w for w in text.replace("-", " ").split() if w.lower() not in _PARTICLES]
    return bool(words) and all(_words(word) for word in words)


@dataclass(frozen=True)
class NameSplit:
    """One way to read a name as first names and a family name."""

    first_names: str | None
    """`None` for a name of one word, which is read as a family name."""
    family_name: str

    @property
    def searchable(self) -> bool:
        """Whether the source can find anyone by both parts."""
        first = self.first_names
        return _searchable(self.family_name) and (first is None or _searchable(first))

    def matches(self, first_names: str | None, family_name: str | None) -> bool:
        """Whether an officer has every word of both parts. They may have more, as the register
        lists all first names."""
        return _words(self.family_name) <= _words(family_name or "") and _words(
            self.first_names or ""
        ) <= _words(first_names or "")


def name_splits(name: str) -> list[NameSplit]:
    """Every split of `name`, from the longest family name to the shortest.

    First names come first, unless a comma marks the family name: "FAMILY, First names", as
    Companies House writes an officer, has one split. A title after another comma is left out.

    A split right after a particle is left out: the source drops particles, so it would answer
    the same as the split before them.
    """
    family, *others = (" ".join(part.split()) for part in name.split(","))
    if family and others and others[0]:
        return [NameSplit(others[0], family)]
    words = [word for word in name.split() if word.strip("-")]
    splits = [
        NameSplit(" ".join(words[:i]), " ".join(words[i:]))
        for i in range(1, len(words))
        if words[i - 1].lower() not in _PARTICLES
    ]
    return splits or [NameSplit(None, " ".join(words))]
