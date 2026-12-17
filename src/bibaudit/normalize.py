"""Normalisation primitives shared by every comparison.

Two levels, and keeping them apart is what makes the report readable:

``clean()``
    Presentation level. Undoes markup and encoding damage but preserves the
    text a human would recognise. Report output uses this.

``fold()``
    Comparison level. Aggressively strips case, accents and punctuation to
    produce a key that answers "is this the same string". Never shown to a user
    — printing a folded value hides the very glyph that caused the mismatch.

Every rule here was put in because a real bibliography broke without it; the
comments say which.
"""

from __future__ import annotations

import html
import re
import unicodedata
import urllib.parse
from difflib import SequenceMatcher
from functools import lru_cache

__all__ = [
    "DOI_PATTERN",
    "clean",
    "doi_from_match",
    "extract_dois",
    "extract_pmid",
    "first_page",
    "fold",
    "is_article_number",
    "join_title",
    "normalize_doi",
    "normalize_kind",
    "normalize_pmid",
    "parse_year",
    "pmc_number",
    "similarity",
]

#: DOIs must be allowed to contain parentheses. Elsevier and Lancet DOIs look
#: like ``10.1016/S0140-6736(03)14065-2``; a character class that omits ``()``
#: truncates them at the bracket and reports a live DOI as unresolvable. That
#: mistake produced 12 false "does not exist" hits on a clean bibliography.
#: Trailing punctuation is stripped afterwards rather than excluded here, so a
#: DOI ending in a bracket is not cut short.
#:
#: Angle brackets end a DOI in running text, where they are markup — an HTML
#: tag, a markdown autolink ``<https://doi.org/...>`` — except as one segment
#: shaped ``<digits:...>``. That is the SICI form Wiley and the American
#: Meteorological Society deposited for 1990s articles,
#: ``10.1002/(SICI)1099-1255(199611)11:6<619::AID-JAE418>3.0.CO;2-1``, and no
#: tag or autolink opens with digits and a colon.
DOI_PATTERN = re.compile(r"10\.\d{4,9}/(?:[^\s\"<>]|<\d+:[^\s\"<>/]*>)+", re.IGNORECASE)

#: Closing punctuation that is nearly always sentence furniture rather than part
#: of the DOI. A DOI legitimately ending in ``)`` keeps it, because we only strip
#: an unbalanced trailing bracket.
_DOI_TRAILING = ".,;:'\"]}>"

_DOI_RESOLVER_RE = re.compile(r"^https?://(?:dx\.)?doi\.org/", re.IGNORECASE)
_DOI_SCHEME_RE = re.compile(r"^doi:\s*", re.IGNORECASE)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_BRACE_RE = re.compile(r"[{}]")
_NONWORD_RE = re.compile(r"[^a-z0-9]+")
_YEAR_RE = re.compile(r"(1[5-9]\d\d|20\d\d)")
#: An opening page or article number: an optional letter prefix, any zero
#: padding, and the digits. The padding is captured rather than skipped because
#: :func:`first_page` drops it and :func:`is_article_number` counts it — the
#: same value written two ways is one article, and how wide the journal writes
#: it is what says it is an article number at all.
_PAGE_RE = re.compile(r"\s*([A-Za-z]?)(0*)(\d+)")

#: The combining mark each LaTeX accent command puts on the letter after it, as
#: in ``{\'e}``, ``\"{o}``, ``\c{c}`` or ``{\v s}``. :func:`clean` composes the
#: pair, so a report shows the glyph the entry encodes; :func:`fold` then drops
#: the mark as it does for any accented letter.
_LATEX_ACCENTS = {
    "`": "\u0300", "'": "\u0301", "^": "\u0302", "~": "\u0303", "=": "\u0304",
    "u": "\u0306", ".": "\u0307", '"': "\u0308", "r": "\u030a", "H": "\u030b",
    "v": "\u030c", "d": "\u0323", "c": "\u0327", "k": "\u0328", "b": "\u0331",
}

#: An accent command and the letter it takes. A symbol-named accent may touch
#: its letter (``\'e``); a letter-named one needs braces or a space (``\v{s}``,
#: ``\v s``), because ``\vs`` would be a control word of its own. The letter may
#: be ``\i`` or ``\j``, the dotless forms LaTeX accents ``i`` and ``j`` through:
#: ``Mart{\'\i}nez`` is Martínez.
_LATEX_ACCENT_RE = re.compile(
    r"\\(?:([`'^\"~=.])\s*|([uvHrdckb])(?=[\s{]))"
    r"(?:\{\s*(\\[ij](?![A-Za-z])|[A-Za-z])\s*\}|\s*(?:(\\[ij])(?![A-Za-z])[ \t]*|([A-Za-z])))"
)

#: The tie accent spans two letters: ``\t{oo}``.
_LATEX_TIE_RE = re.compile(r"\\t\s*\{([A-Za-z])([A-Za-z])\}")

#: Letters LaTeX writes as a command of their own rather than as a base letter
#: and an accent. Without this table each became a space or nothing, so
#: ``{\O}rnulf`` read as ``rnulf``. ``\SS`` is LaTeX's capital of ``ß`` and
#: prints as two letters.
_LATEX_LETTERS = {
    "o": "\u00f8", "O": "\u00d8", "aa": "\u00e5", "AA": "\u00c5", "ae": "\u00e6",
    "AE": "\u00c6", "oe": "\u0153", "OE": "\u0152", "ss": "\u00df", "SS": "SS",
    "l": "\u0142", "L": "\u0141", "i": "\u0131", "j": "\u0237", "dh": "\u00f0",
    "DH": "\u00d0", "th": "\u00fe", "TH": "\u00de", "ng": "\u014b", "NG": "\u014a",
    "dj": "\u0111", "DJ": "\u0110",
}

#: A letter command ends at the first non-letter, and a control word swallows
#: the spaces after it, so ``Gro\ss e`` is Große.
_LATEX_LETTER_RE = re.compile(
    r"\\(" + "|".join(sorted(_LATEX_LETTERS, key=len, reverse=True)) + r")(?![A-Za-z])[ \t]*"
)

#: Characters BibTeX escapes because they are special to TeX: ``Chapman \& Hall``,
#: ``50\%``, ``10.1000/abc\_def``.
_LATEX_ESCAPE_RE = re.compile(r"\\([&%$#_])")

#: Remaining LaTeX control words, e.g. ``\emph``, ``\&``, ``\ldots``.
_LATEX_CMD_RE = re.compile(r"\\([a-zA-Z]+)\s*")

#: Unicode dashes and quotes that registries and BibTeX exports mix freely.
#: Folding them prevents an entry differing from Crossref only by a curly
#: apostrophe from being reported as a title mismatch.
_PUNCT_MAP = {
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-",
    "\u2014": "-", "\u2015": "-", "\u2212": "-",
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"',
    "\u00a0": " ", "\u2009": " ", "\u202f": " ",
}
_PUNCT_TABLE = str.maketrans(_PUNCT_MAP)

#: Latin letters that NFKD leaves whole, with the ASCII spelling a registry
#: writes instead of them. Every value is the mapping CLDR's ``Latin-ASCII``
#: transform gives — https://github.com/unicode-org/cldr, at
#: ``common/transforms/Latin-ASCII.xml`` — and none of them is this project's
#: invention, which matters because ``ĸ → q`` and ``ŋ → n`` are not the
#: spellings a reader would guess.
#:
#: NFKD splits a *precomposed* letter from its diacritic, so ``ü`` becomes
#: ``u`` and the mark is dropped. It does nothing for a letter that is not a
#: base plus a mark, and those reached :data:`_NONWORD_RE`, which replaced each
#: one with a **space**: ``Straße`` folded to ``stra e`` and ``Kjær`` to
#: ``kj r``. That is CLAUDE.md's own banned shape — ``AragonÃ©s`` folding to
#: ``aragona s``, whose last token is ``s`` — arriving by a second route, and
#: it bites because the two registries disagree systematically: MEDLINE
#: romanises a byline and Crossref deposits it as the author writes it. Susanne
#: Kjær is ``Kjaer, Susanne K`` on PMID 42550510 and ``Kjær`` in Crossref's
#: record for the same DOI, 10.1001/jamanetworkopen.2026.26893, and the entry
#: failed on ``authors/mismatch``.
#:
#: Confined to the letters that occur in living orthographies — German,
#: Danish, Norwegian, Icelandic, Faroese, Polish, Croatian, Maltese, Turkish,
#: French, Northern Sami, Greenlandic — rather than the whole of CLDR's table,
#: whose remaining rows are IPA and Africanist orthography that no byline in
#: this literature carries. A letter with no row here is *removed* by
#: :func:`fold` rather than spaced, so it can still never break a surname into
#: two tokens; what it cannot do is make the two spellings agree.
#:
#: One spelling per letter, which is all a table can hold and less than the
#: registries write. NLM romanises eth as ``d`` on the overwhelming majority of
#: its bylines and as ``eth`` on a few — ``Gudmundsdottir[au]`` answers 884
#: records and ``Guethmundsdottir[au]`` none, ``Sigurdsson[au]`` 2,433 against
#: ``Sigurethsson[au]`` 5 — and the minority spelling is a difference this
#: cannot fold away. A stated limit rather than a second row: a letter with two
#: mappings is two keys, and nothing in the pair being compared says which of
#: them the other side used. See ``docs/limits.md``.
#:
#: Capitals need no rows: :func:`fold` lowercases first, and the accented
#: composites arrive here already reduced — ``ǽ`` is ``æ`` once NFKD has taken
#: its acute off.
_ROMANISED_MAP = {
    "\u00df": "ss",  # German. Weiß / Weiss, Groß / Gross
    "\u00e6": "ae",  # Danish, Norwegian, Icelandic. Kjær / Kjaer
    "\u00f8": "o",  # Danish, Norwegian. Jørgensen / Jorgensen
    "\u00f0": "d",  # Icelandic, Faroese. PMID 38747246: Crossref deposits
    #                Guðmundsdóttir, MEDLINE writes Gudmundsdottir.
    "\u00fe": "th",  # Icelandic. Þórsson / Thorsson
    "\u0111": "d",  # Croatian, Serbian, Vietnamese. Đorđević / Dordevic
    "\u0127": "h",  # Maltese
    "\u0131": "i",  # Turkish dotless i
    "\u0237": "j",  # dotless j, which a BibTeX \j decodes to
    "\u0142": "l",  # Polish. Łukszo / Lukszo, Łapińska / Lapinska
    "\u0153": "oe",  # French
    "\u014b": "n",  # Northern Sami
    "\u0167": "t",  # Northern Sami
    "\u0138": "q",  # Greenlandic
}
_ROMANISED_TABLE = str.maketrans(_ROMANISED_MAP)

#: Unicode's category for a letter that modifies the one beside it rather than
#: standing for a sound of its own. ALA-LC romanisation writes the Russian soft
#: sign as U+02B9 MODIFIER LETTER PRIME and the Hawaiian and Uzbek glottal
#: stops as U+02BB and U+02BC, all three of which a keyboard and a reference
#: manager render as an ordinary apostrophe — punctuation, which
#: :func:`fold` turns into a space. Removing the letter form while spacing the
#: ASCII form makes two spellings of one name two keys: Crossref's own title
#: for 10.15862/24sats419 spells the surname with U+02B9, and an entry writing
#: ``Vasil'ev`` folded to ``vasil ev`` beside the deposit's ``vasilev``. They
#: agreed before :data:`_ROMANISED_MAP` existed, when both reached the
#: punctuation rule. So a modifier letter keeps doing what the character it
#: stands in for does, and the removal in :func:`fold` is for letters that
#: carry a sound.
_MODIFIER_LETTER = "Lm"

#: Letters from another script that are drawn as a Latin letter, mapped to the
#: Latin letter they are drawn as. Every row is Unicode's own, taken from UTS
#: #39's ``confusables.txt``
#: (https://www.unicode.org/Public/security/latest/confusables.txt, version
#: 17.0.0) restricted to a Cyrillic or Greek source and a single ASCII Latin
#: target; not one of the pairings is this project's reading of what a glyph
#: looks like.
#:
#: They arrive as a *substitution*, not as an orthography. Crossref's deposit
#: for 10.26442/00403660.2024.07.202907 gives a creator whose ``given`` reads
#: *Tatiana A.* with CYRILLIC CAPITAL LETTER TE in place of the ``T``, and
#: NLM's own XML for the same paper (PMID 39106512) carries
#: ``<ForeName>&#x422; A</ForeName>`` — the damage is the publisher's and both
#: registries inherited it. The witnessed instances span both name fields and
#: both scripts: 10.33285/0132-2222-2019-9(554)-28-35 deposits the surname
#: *Solovyev* with CYRILLIC SMALL LETTER U where the ``y`` belongs, and
#: 10.1007/s13399-025-06952-4 the forename *Konstantinos* opening on GREEK
#: CAPITAL LETTER KAPPA. 23 of the 91,226 creators in a 32,000-work random
#: Crossref sample carry one, and this map reads 19 of them; the four it
#: leaves are the guard working, and :func:`_read_confusables` says how.
#:
#: :func:`fold` used to *delete* such a letter, there being no row for it in
#: :data:`_ROMANISED_MAP`. Deletion is honest for a value written wholly in
#: that script — the key comes out empty and every caller reads an empty key as
#: ignorance — and dishonest for one letter's worth of damage inside a Latin
#: word, where the key survives one letter shorter and every caller reads
#: *that* as knowledge. That forename folded to ``atiana a``, so
#: ``names._initials_of`` read its second letter as its first: an entry
#: spelling it *Tatiana* was reported ``authors/forename``, and one spelling it
#: *Anna* was cleared, on the same creator.
#:
#: Two exclusions, both because the source table answers a neighbouring
#: question — UTS #39 maps a glyph to a *representative* of its confusable
#: class, for spoof detection, not to the letter a writer meant:
#:
#: * anything whose representative is ``l``, that being the class holding
#:   ``I``, ``l`` and ``1`` at once: U+0406, U+04C0, U+04CF and U+0399.
#:   Nothing in the pair being compared says which of the three was typed, and
#:   guessing would make this an invention rather than a repair;
#: * **every lower-case Greek letter**, which in this literature is a symbol
#:   rather than a substitution: alpha in *TNF-alpha*, gamma in *IFN-gamma*,
#:   kappa in Cohen's coefficient, chi in a chi-squared. Reading those as
#:   ``a``, ``y``, ``k`` and ``x`` would rewrite a title's meaning instead of
#:   repairing it. The Greek capitals kept below are the converse case: no
#:   author writes a symbol ALPHA, BETA, EPSILON, KAPPA or TAU, precisely
#:   because a reader could not tell them from Latin.
_CONFUSABLE_MAP = {
    "\u0405": "S",  # CYRILLIC CAPITAL LETTER DZE
    "\u0408": "J",  # CYRILLIC CAPITAL LETTER JE
    "\u0410": "A",  # CYRILLIC CAPITAL LETTER A
    "\u0412": "B",  # CYRILLIC CAPITAL LETTER VE
    "\u0415": "E",  # CYRILLIC CAPITAL LETTER IE
    "\u041a": "K",  # CYRILLIC CAPITAL LETTER KA
    "\u041c": "M",  # CYRILLIC CAPITAL LETTER EM
    "\u041d": "H",  # CYRILLIC CAPITAL LETTER EN
    "\u041e": "O",  # CYRILLIC CAPITAL LETTER O
    "\u0420": "P",  # CYRILLIC CAPITAL LETTER ER
    "\u0421": "C",  # CYRILLIC CAPITAL LETTER ES
    "\u0422": "T",  # CYRILLIC CAPITAL LETTER TE
    "\u0423": "Y",  # CYRILLIC CAPITAL LETTER U
    "\u0425": "X",  # CYRILLIC CAPITAL LETTER HA
    "\u042c": "b",  # CYRILLIC CAPITAL LETTER SOFT SIGN
    "\u0430": "a",  # CYRILLIC SMALL LETTER A
    "\u0433": "r",  # CYRILLIC SMALL LETTER GHE
    "\u0435": "e",  # CYRILLIC SMALL LETTER IE
    "\u043e": "o",  # CYRILLIC SMALL LETTER O
    "\u0440": "p",  # CYRILLIC SMALL LETTER ER
    "\u0441": "c",  # CYRILLIC SMALL LETTER ES
    "\u0443": "y",  # CYRILLIC SMALL LETTER U
    "\u0445": "x",  # CYRILLIC SMALL LETTER HA
    "\u0448": "w",  # CYRILLIC SMALL LETTER SHA
    "\u0455": "s",  # CYRILLIC SMALL LETTER DZE
    "\u0456": "i",  # CYRILLIC SMALL LETTER BYELORUSSIAN-UKRAINIAN I
    "\u0458": "j",  # CYRILLIC SMALL LETTER JE
    "\u0461": "w",  # CYRILLIC SMALL LETTER OMEGA
    "\u0474": "V",  # CYRILLIC CAPITAL LETTER IZHITSA
    "\u0475": "v",  # CYRILLIC SMALL LETTER IZHITSA
    "\u04ae": "Y",  # CYRILLIC CAPITAL LETTER STRAIGHT U
    "\u04af": "y",  # CYRILLIC SMALL LETTER STRAIGHT U
    "\u04bb": "h",  # CYRILLIC SMALL LETTER SHHA
    "\u04bd": "e",  # CYRILLIC SMALL LETTER ABKHASIAN CHE
    "\u0501": "d",  # CYRILLIC SMALL LETTER KOMI DE
    "\u050c": "G",  # CYRILLIC CAPITAL LETTER KOMI SJE
    "\u051b": "q",  # CYRILLIC SMALL LETTER QA
    "\u051c": "W",  # CYRILLIC CAPITAL LETTER WE
    "\u051d": "w",  # CYRILLIC SMALL LETTER WE
    "\ua647": "i",  # CYRILLIC SMALL LETTER IOTA
    "\u037f": "J",  # GREEK CAPITAL LETTER YOT
    "\u0391": "A",  # GREEK CAPITAL LETTER ALPHA
    "\u0392": "B",  # GREEK CAPITAL LETTER BETA
    "\u0395": "E",  # GREEK CAPITAL LETTER EPSILON
    "\u0396": "Z",  # GREEK CAPITAL LETTER ZETA
    "\u0397": "H",  # GREEK CAPITAL LETTER ETA
    "\u039a": "K",  # GREEK CAPITAL LETTER KAPPA
    "\u039c": "M",  # GREEK CAPITAL LETTER MU
    "\u039d": "N",  # GREEK CAPITAL LETTER NU
    "\u039f": "O",  # GREEK CAPITAL LETTER OMICRON
    "\u03a1": "P",  # GREEK CAPITAL LETTER RHO
    "\u03a4": "T",  # GREEK CAPITAL LETTER TAU
    "\u03a5": "Y",  # GREEK CAPITAL LETTER UPSILON
    "\u03a7": "X",  # GREEK CAPITAL LETTER CHI
    "\u03d2": "Y",  # GREEK UPSILON WITH HOOK SYMBOL
    "\u03dc": "F",  # GREEK LETTER DIGAMMA
    "\u03f9": "C",  # GREEK CAPITAL LUNATE SIGMA SYMBOL
    "\u03fa": "M",  # GREEK CAPITAL LETTER SAN
}
_CONFUSABLE_TABLE = str.maketrans(_CONFUSABLE_MAP)


@lru_cache(maxsize=4096)
def _is_latin_letter(ch: str) -> bool:
    """True if *ch* is a letter of the Latin script, accented or not."""
    return unicodedata.name(ch, "").startswith("LATIN ")


def _read_confusables(text: str) -> str:
    """Read a Latin-lookalike letter as the Latin letter it stands in for.

    Applies :data:`_CONFUSABLE_MAP`, under both halves of a guard that keeps
    the repair to values where a lookalike is *damage*:

    * the value has to carry a Latin letter of its own. Without that, a short
      Russian word spelled entirely in lookalikes would come out as a Latin
      one, where an empty key — this tool cannot express this — is the truthful
      answer. Everything written wholly in Cyrillic or Greek keeps folding to
      nothing, exactly as it did;
    * every non-Latin letter in it has to have a row. Real Cyrillic and Greek
      text reaches for letters no Latin alphabet draws — 24 of Russian's 33
      have no row here — so one of those says the script is the writer's choice
      rather than a slip, and the value is left alone entire. That is what
      keeps a Russian journal's own name intact where a container string
      carries it beside its romanisation.

    Four of the 23 mixed-script creator values in a 32,000-work random Crossref
    sample are left alone by one half of that guard or the other, and each is
    the guard working rather than a miss: a surname carrying GREEK SMALL LETTER
    OMEGA for ``o`` and one carrying GREEK SMALL LETTER BETA for ``ss``, which
    have no row and cannot without taking every lower-case Greek letter with
    them; a Ukrainian surname spelled with CYRILLIC SMALL LETTER UKRAINIAN IE,
    which no Latin letter is drawn as; and a Russian name written in Cyrillic
    that happens to carry one stray Latin letter, where the whole point is to
    leave it unreadable rather than transliterate it here.

    The residual limit is a value mixing Latin with a short word spelled
    *only* in lookalikes, which is repaired as though it were damage. No
    instance has been seen; ``docs/limits.md`` states it.
    """
    if text.isascii():
        return text
    letters = [ch for ch in text if ch.isalpha()]
    foreign = [ch for ch in letters if not _is_latin_letter(ch)]
    if not foreign or len(foreign) == len(letters):
        return text
    if any(ch not in _CONFUSABLE_MAP for ch in foreign):
        return text
    return text.translate(_CONFUSABLE_TABLE)


def clean(value: object) -> str:
    """Return *value* as display text: no markup, no entities, no brace armour.

    Crossref ships titles containing real HTML (``<i>``, ``<sub>``, ``&amp;``)
    and BibTeX uses ``{...}`` to protect capitalisation. Both are encoding, not
    content, and neither should reach a report or a comparison.
    """
    if value is None:
        return ""
    return _decode(_TAG_RE.sub("", html.unescape(str(value))))


def _latex_accent(match: re.Match[str]) -> str:
    accent = match.group(1) or match.group(2)
    letter = match.group(3) or match.group(4) or match.group(5)
    # An accented dotless letter is the dotted one with its accent: LaTeX
    # needs the dotless form only so that the dot and the accent do not stack.
    base = {"\\i": "i", "\\j": "j"}.get(letter, letter)
    return base + _LATEX_ACCENTS[accent]


def _decode(text: str) -> str:
    """LaTeX markup, brace armour and typographic variants out of *text*.

    Everything :func:`clean` does after HTML, kept apart because
    :func:`normalize_doi` needs it without the tag stripping: in a SICI DOI,
    ``<619::AID-JAE418>`` is part of the identifier.
    """
    text = _LATEX_TIE_RE.sub(lambda m: m.group(1) + "\u0361" + m.group(2), text)
    text = _LATEX_ACCENT_RE.sub(_latex_accent, text)
    text = _LATEX_LETTER_RE.sub(lambda m: _LATEX_LETTERS[m.group(1)], text)
    text = _LATEX_ESCAPE_RE.sub(lambda m: m.group(1), text)
    text = _LATEX_CMD_RE.sub(lambda m: "&" if m.group(1) == "amp" else " ", text)
    text = _BRACE_RE.sub("", text)
    text = text.translate(_PUNCT_TABLE)
    # NFKC folds ligatures and full-width forms, which registries use
    # inconsistently, and composes each letter with the accent decoded above.
    text = unicodedata.normalize("NFKC", text)
    return _WS_RE.sub(" ", text).strip()


def fold(value: object) -> str:
    """Return a comparison key: lowercase, unaccented, alphanumeric-only.

    ``&`` becomes ``and`` before punctuation is dropped, so "Cancer Epidemiology
    & Prevention" and "Cancer Epidemiology and Prevention" agree rather than
    differing by a token.

    Punctuation becomes a space and a letter never does. A space between two
    words is information — it is what makes them two words — and a space where
    a letter stood is an invented token boundary, which is how a surname comes
    to be compared on a fragment of itself. So a letter is romanised where
    :data:`_ROMANISED_MAP` has a spelling for it, and otherwise removed
    outright: a Cyrillic or Greek title folds to nothing, as it always did, but
    ``Kjær`` folds to ``kjaer`` rather than to two tokens ``kj`` and ``r``.

    Removal is what :func:`_read_confusables` runs ahead of, in the one case it
    cannot survive: a Latin word carrying a single letter drawn from another
    script. There the key is not emptied but *shortened*, and a shortened key
    reads as knowledge where an empty one reads as ignorance — it is a surname
    missing a letter and a forename whose second letter is read as its first.
    The guard in that function is what keeps the sentence above true of
    everything else.

    A :data:`modifier letter <_MODIFIER_LETTER>` is punctuation wearing a
    letter's category, and keeps the punctuation rule, so a surname spelled
    with U+02B9 and the same surname spelled with an apostrophe stay one key
    rather than becoming two.
    """
    text = _read_confusables(clean(value)).lower().replace("&", " and ")
    # NFKD splits a letter from its diacritic so the combining marks can go.
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.translate(_ROMANISED_TABLE)
    text = "".join(
        ch
        for ch in text
        if ch.isascii()
        or not ch.isalpha()
        or unicodedata.category(ch) == _MODIFIER_LETTER
    )
    return _WS_RE.sub(" ", _NONWORD_RE.sub(" ", text)).strip()


def similarity(left: object, right: object) -> float:
    """Similarity of two strings on their folded forms, in ``[0, 1]``.

    ``SequenceMatcher`` is used rather than a token-set ratio because word order
    carries meaning in titles: "Effect of A on B" and "Effect of B on A" are
    different papers, and a set-based measure scores them identically.
    """
    a, b = fold(left), fold(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def join_title(title: object, subtitle: object) -> str | None:
    """One title from a source that keeps the subtitle in a field of its own.

    Crossref, Open Library and BibLaTeX all do, and the three have to be joined
    by one rule or an entry and the record it cites state one title two ways.
    A subtitle already inside the title is not added again: some publishers
    deposit the full "Title: Subtitle" string *and* repeat the subtitle, and
    folding both sides finds the repeat whatever its case or punctuation.
    """
    main, sub = clean(title), clean(subtitle)
    if not main or not sub:
        return main or sub or None
    if fold(sub) in fold(main):
        return main
    return f"{main}: {sub}"


def normalize_doi(value: object) -> str:
    """Lowercase a DOI and strip resolver prefixes and trailing punctuation.

    DOIs are case-insensitive by specification, and the same work turns up as
    ``10.1158/1055-9965.EPI-20-0378`` in a URL field and
    ``10.1158/1055-9965.epi-20-0378`` in a DOI field of the very same entry.

    HTML tags are not stripped, because a SICI DOI's ``<…>`` segment is part
    of it (see :data:`DOI_PATTERN`); LaTeX escapes are, so ``\\_`` reads as
    ``_``. What follows a ``doi.org/`` resolver is a URL path and is
    percent-decoded, so ``%3C`` is the ``<`` the registry holds.
    """
    text = _decode(html.unescape(str(value))) if value is not None else ""
    # A DOI quoted in prose arrives wrapped: "(10.1234/abc)", "[10.1234/abc]".
    text = text.lstrip("([{<\"'")
    resolved = _DOI_RESOLVER_RE.sub("", text)
    if resolved != text:
        text = urllib.parse.unquote(resolved)
    text = _DOI_SCHEME_RE.sub("", text)
    text = text.strip().rstrip(_DOI_TRAILING)
    # Only an *unbalanced* closing bracket is punctuation; 10.1016/S0140-6736(03)14065-2
    # ends in a digit, but a DOI cited as "(10.1234/x)" would not.
    while text.endswith(")") and text.count(")") > text.count("("):
        text = text[:-1]
    return text.lower()


def extract_dois(text: str) -> list[str]:
    """Every DOI in *text*, normalised, in order of appearance, deduplicated."""
    seen: dict[str, None] = {}
    for match in DOI_PATTERN.finditer(text):
        doi = doi_from_match(text, match)
        if doi:
            seen.setdefault(doi, None)
    return list(seen)


def doi_from_match(text: str, match: re.Match[str]) -> str:
    """The normalised DOI a :data:`DOI_PATTERN` *match* in *text* names.

    A match that sits right after ``doi.org/`` is the path of a resolver URL
    and is percent-decoded, as :func:`normalize_doi` does for a whole URL.
    """
    found = match.group(0)
    if text[: match.start()].lower().endswith("doi.org/"):
        found = urllib.parse.unquote(found)
    return normalize_doi(found)


#: Digits in the widest PMID PubMed has assigned. PMIDs come out of one
#: ascending sequence that started at 1 and had reached the 42,000,000s by
#: 2026, so eight digits covers the whole of it with room to spare. It bounds
#: what can be *rejected* and nothing else: a PMID has no internal structure
#: and no check digit, so every all-digit string under the ceiling is accepted.
_MAX_PMID_DIGITS = 8

#: A PubMed Central accession, as MEDLINE's ``PMC`` line writes it and as
#: Zotero's ``Extra`` box does: the letters ``PMC`` and then the number. Case
#: is folded because a bibliography writes it however it was pasted.
_PMCID_RE = re.compile(r"^PMC(\d+)$", re.IGNORECASE)

#: A PMID sitting in free text is declared on a line of its own or not at all.
#: Zotero's convention for an identifier its own schema has no field for is a
#: line of the item's ``Extra`` reading ``PMID: 28520842``, usually with
#: ``PMCID: PMC5860629`` under it; BibTeX notes copy the same shape. An
#: unlabelled run of digits in a note is a grant number, an accession or a
#: sample size far more often than it is a PMID.
#:
#: The label must open its line, because the same box is where people keep
#: prose about *other* documents and MEDLINE's own back-matter is pasted into
#: it verbatim. "Comment in: JAMA. 2003;289:2560. PMID: 12759325" and "Erratum
#: in PMID: 12237289" both name a correction rather than the work being cited,
#: and "no PMID: 2017 reanalysis has one" names no identifier whatsoever. Read
#: mid-line, each mints an identifier the entry never claimed — which becomes
#: the lookup key when no DOI outranks it, so the entry is then resolved as,
#: and compared against, a different document.
#:
#: "Opens its line" means column zero, indent included. ``efetch`` wraps at 80
#: columns and continues a field on a six-space line, so the same back-matter
#: puts a bare label at the start of a continuation. PMID 42104705 (*Arch Esp
#: Urol* 79(3):504-512, retracted) carries::
#:
#:     RIN - Arch Esp Urol. 2026 Jun;79(5):709. doi: 10.56434/j.arch.esp.
#:           urol.20267905.83. PMID: 42438885
#:
#: and 42438885 is the notice, not the paper. Skipping the indent read it as
#: the entry's own: a correct citation of the retracted work was resolved to
#: the retraction, reported ``WRONG-WORK`` against a title it never claimed,
#: and — because the notice is not itself retracted — the report never said
#: the cited paper had been. Zotero writes its own ``PMID:`` at column zero
#: and ``adapters/bibtex.py`` reads a ``pmid``/``eprint`` field rather than
#: prose, so no exporter's declaration is lost to this.
#:
#: The separator class is horizontal whitespace, never ``\s``, so a line ending
#: "...superseded, see PMID" cannot reach across the break and claim the number
#: opening the line below. The neighbouring ``PMCID`` line is safe from both
#: directions: the label ``PMID`` does not open it, and its ``PMC``-prefixed
#: value would fail :func:`normalize_pmid` even if it did.
#:
#: The label is a word of its own and never the opening of a longer token.
#: "PMID12345678" runs the label and the number together with no separator at
#: all, which is not how any of the conventions above writes a declaration, and
#: reading it would resolve the entry against whatever record those digits name.
#: Refusing it costs a lookup.
_LABELLED_PMID_RE = re.compile(r"^PMID\b[ \t]*[:=]?[ \t]*(\d+)", re.IGNORECASE | re.MULTILINE)


def normalize_pmid(value: object) -> str | None:
    """*value* as a bare PMID, or ``None`` when it plainly is not one.

    This rejects; it does not validate. A PMID is a positive integer with no
    check digit, so a value that survives here is *shaped* like a PMID and
    nothing more — unlike an ISBN, no arithmetic on it catches a transposed
    pair of digits, and only PubMed can say whether it names a record. Three
    shapes are refused: a string that is not plain ASCII digits once cleaned,
    one wider than :data:`_MAX_PMID_DIGITS`, and one with a leading zero.

    ``isdigit()`` alone is not the ASCII test it looks like: it is true of
    Arabic-Indic digits (U+0660..U+0669), which ``int()`` accepts too and
    which reach here intact — ``clean``'s NFKC pass folds the fullwidth forms
    to ASCII, and those are the same eight digits and the same PMID, but it
    leaves a script with no compatibility decomposition alone. Accepting one
    would make a lookup key no record can ever match, and the entry would be
    reported for a bad identifier when its real defect is an encoding.

    A leading zero is refused rather than stripped: PubMed assigns from 1 and
    never pads, so ``00285208`` was written by something else, and deciding
    which digits it meant is not this function's to do.
    """
    text = clean(value).strip()
    if not text or not text.isascii() or not text.isdigit():
        return None
    if text.startswith("0") or len(text) > _MAX_PMID_DIGITS:
        return None
    return text


def pmc_number(value: object) -> str | None:
    """The digits of a PubMed Central accession, or ``None``.

    ``PMC5860629`` -> ``"5860629"``. The prefix is required and is the whole
    of the test: a PMC accession and a PMID are both bare ascending integers,
    so a number without it could be either, and one MEDLINE record carries one
    of each — PMID 28520842 (*Am J Epidemiol* 2017, 10.1093/aje/kwx137) has
    ``PMC  - PMC5860629`` beside its own ``PMID- 28520842``. Reading a bare
    number as an accession would make every PMID look like one.

    The digits are returned unprefixed because what asks for them compares
    them against a PMID — see ``benign._pmid_pmc_accession``.
    """
    match = _PMCID_RE.match(clean(value))
    return match.group(1) if match else None


def extract_pmid(text: str) -> str | None:
    """The PMID *text* declares on a line of its own, or ``None``.

    *text* is taken raw, not through :func:`clean`, because ``clean`` collapses
    newlines into spaces, and the line boundary is the whole of what separates
    the entry's own declaration from a sentence about a correction, an erratum
    or a companion paper.

    The first line labelling a number settles it. When that number is one
    :func:`normalize_pmid` refuses — ``PMID: 285208421234`` — the answer is
    ``None`` rather than the next labelled line's, and it is never repaired to
    the first eight of its digits: a truncated identifier names some other
    paper entirely, and so does the PMID of the retraction notice a note goes
    on to cite. Reading no identifier out of a note whose first declaration is
    malformed costs a lookup; reading the wrong one reports a sound entry
    against a document it never cited.
    """
    match = _LABELLED_PMID_RE.search(text)
    return normalize_pmid(match.group(1)) if match else None


def parse_year(value: object) -> int | None:
    """First four-digit year in *value*, or ``None``.

    Accepts anything a date field might hold — ``2021``, ``2021-05``,
    ``May 2021``, ``2021 Aug 12``, ``{2021}`` — because BibTeX, CSL and MEDLINE
    each format dates differently.
    """
    match = _YEAR_RE.search(clean(value))
    return int(match.group(1)) if match else None


def first_page(value: object) -> str:
    """Comparable form of the first page or article number.

    Only the opening page is compared. Closing pages disagree constantly and
    harmlessly: registries record ``1009-1018``, ``1009-18`` and ``1009+`` for
    the same article, and some drop the range entirely.

    Leading zeros are stripped because *Environmental Health Perspectives* and
    similar journals zero-pad article numbers (``027004``) while the citing
    entry carries ``27004``. Both denote the same article.

    A locator :data:`_PAGE_RE` cannot read falls back to the folded text ahead
    of the range separator, which is still *the opening locator* — the thing
    this function is for — and is not the empty string. Returning ``""`` there
    made every unreadable value compare equal to every other unreadable value:
    ``compare._check_pages`` asks whether the two openings match, and two
    inabilities to read one matched. SAGE paginates its online-only articles
    ``NP580-NP599`` and front matter runs ``i-xv``; 24 of 3,250 MEDLINE ``PG``
    values (0.74%) on a live sample of 3,500 citations spanning 1992-2026 are
    one of those two shapes, and a bibliography storing ``NP585-NP599`` against
    a record holding ``NP580-NP599`` came back ``OK``.

    Only the opening, on the fallback path as on the other one, so the closing
    page keeps disagreeing harmlessly: MEDLINE writes ``NP2661-76`` where
    Crossref writes ``NP2661-NP2676`` for 10.1177/1010539511421194 and both
    open at ``np2661``. Of the 24, the 21 whose publisher deposited a page at
    all agree with MEDLINE on the opening locator, character for character.
    """
    text = clean(value).replace("--", "-")
    match = _PAGE_RE.match(text)
    if not match:
        return fold(text.split("-", 1)[0])
    prefix, digits = match.group(1).lower(), match.group(3)
    return f"{prefix}{digits}"


#: Fewest digits in an **all-numeric** value before it reads as an article
#: number rather than as an opening page — counted as the source writes them,
#: zero padding included. Four was too few: ``2461`` is the
#: first page of 10.1001/archinte.167.22.2461 (*Arch Intern Med* 167(22)) and
#: nothing about it says "article number" — so a stored ``2461`` against a
#: registry ``2450-2455`` was excused by ``benign._pages_article_number`` as
#: "article number recorded against a page range" when it is a plain four-digit
#: page disagreement. Six keeps both witnessed article numbers (``693933``,
#: ``672492`` on 10.1155/2009/672492) and excludes every page a volume-relative
#: numbering scheme plausibly reaches.
#:
#: A value carrying a non-digit prefix — ``e0123456``, ``A102`` — gets a
#: four-character floor rather than this one, because the prefix is evidence
#: and not proof: ``e12`` is as easily a mistyped page as a numbered article,
#: and the floor keeps that difference reported rather than excused.
_MIN_NUMERIC_ARTICLE_NUMBER = 6


def is_article_number(value: object) -> bool:
    """True if *value* looks like an article number rather than a page range.

    Journals that number articles instead of paginating them (``e0123456``,
    ``693933``) legitimately have no volume-relative page span, so a missing
    closing page is expected rather than a defect.

    The threshold differs by shape — see :data:`_MIN_NUMERIC_ARTICLE_NUMBER`.
    Getting it wrong is not cosmetic: this predicate is what
    ``benign._pages_article_number`` uses to decide that two page values are one
    article in two notations, and every value it wrongly accepts is a page
    disagreement nobody is told about.
    """
    text = clean(value)
    if not text or "-" in text:
        return False
    match = _PAGE_RE.match(text)
    if not match:
        return False
    prefix, padding, digits = match.groups()
    # Counted as the source wrote it, padding included, because the padding is
    # itself the evidence: a page number is never filed with leading zeros, so
    # ``085001`` is fixed-width notation and not a page. Counting
    # :func:`first_page`'s output instead answers about the digits alone, and
    # ``085001`` and ``85001`` are both five of those — neither an article
    # number, and three live *J Biomed Opt* entries (PMIDs 42571480, 42571556,
    # 42571506, ``PG`` ``085001``/``086003``/``086004`` against a Crossref
    # ``page`` of ``1-15``/``1-16``/``1-37``, all verified 2026-08-09) were
    # reported ``pages/mismatch`` and failed the build.
    #
    # So this reads notation, never the article behind it, and the same article
    # number written without its padding stays under the floor. That residual
    # is stated in ``docs/registry-artifacts.md``; it has no witnessed instance,
    # a bare five-character numeric appearing in none of 4,548 MEDLINE ``PG``
    # values or 258 bare-numeric Crossref ``page`` values.
    if not prefix:
        return len(padding) + len(digits) >= _MIN_NUMERIC_ARTICLE_NUMBER
    return len(prefix) + len(padding) + len(digits) >= 4


#: Registry type strings mapped onto the tool's own vocabulary. The mapping is
#: deliberately coarse: it exists to reject *incompatible* pairings (a book
#: entry whose DOI resolves to a journal article is usually a book review, not
#: the book) rather than to model bibliographic taxonomy.
#:
#: Keys are the output of ``fold(value).replace(" ", "-")``, so they are already
#: lowercase and hyphen-joined; ``bookSection`` arrives as ``booksection`` and
#: ``BookChapter`` as ``bookchapter``. The blocks are grouped by the vocabulary
#: that first needed each key, and a spelling shared by several vocabularies is
#: listed once — ``report`` is spelled identically by Crossref, BibLaTeX, Zotero
#: and CSL. Repeating it in a later block does nothing (the second literal wins
#: and the first is dead), and one such repetition had in fact displaced the CSL
#: spelling of a blog post, so ``post-weblog`` silently mapped to ``other``.
#: :func:`test_no_input_type_is_shadowed_by_a_repeated_key` guards against that
#: happening again.
_KIND_MAP = {
    # Crossref
    "journal-article": "article",
    "proceedings-article": "article",
    "posted-content": "preprint",
    "book": "book",
    "monograph": "book",
    "reference-book": "book",
    "edited-book": "book",
    "book-chapter": "chapter",
    "book-section": "chapter",
    "book-part": "chapter",
    "dissertation": "thesis",
    "report": "report",
    "report-component": "report",
    "dataset": "dataset",
    "component": "other",
    "peer-review": "other",
    # BibTeX
    "article": "article",
    "inproceedings": "article",
    "conference": "article",
    "inbook": "chapter",
    "incollection": "chapter",
    "booklet": "book",
    "phdthesis": "thesis",
    "mastersthesis": "thesis",
    "techreport": "report",
    "manual": "report",
    "unpublished": "preprint",
    "misc": "other",
    "online": "webpage",
    "electronic": "webpage",
    # Zotero / CSL. Each Zotero itemType is followed by the CSL type it exports
    # to; "report", "thesis", "preprint" and "webpage" are spelled the same in
    # both and are already listed above.
    "journalarticle": "article",
    "article-journal": "article",
    "conferencepaper": "article",
    "paper-conference": "article",
    "booksection": "chapter",
    "chapter": "chapter",
    "thesis": "thesis",
    "preprint": "preprint",
    "webpage": "webpage",
    "blogpost": "webpage",
    "post-weblog": "webpage",
    "manuscript": "preprint",
    # DataCite resourceTypeGeneral. Every other value DataCite emits for a
    # citable work already folds onto a key above (JournalArticle,
    # ConferencePaper, Dissertation, Preprint, Report, Book, Dataset);
    # BookChapter was the one spelling with no equivalent, so a chapter
    # deposited with DataCite came back as "other" and its type was never
    # checked against the entry's.
    "bookchapter": "chapter",
}


def normalize_kind(value: object) -> str:
    """Map a registry or adapter type string onto the internal vocabulary."""
    key = fold(value).replace(" ", "-")
    return _KIND_MAP.get(key, "other")
