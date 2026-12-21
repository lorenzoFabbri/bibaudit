"""Read a BibTeX (``.bib``) file into :class:`~bibaudit.model.Reference` objects.

Five public functions:

``parse_bibtex(path)``
    Parse *path* with :mod:`bibtexparser` (v2) and return one Reference per
    successfully parsed entry, plus one :class:`~bibaudit.model.Unread` per
    block the parser left out.

``read_bibtex(path)``
    The References alone, with each left-out block raised as a
    :class:`RuntimeWarning`.

``entry_kind(entry_type)``
    The internal kind of an entry type, BibTeX's or BibLaTeX's.

``entry_locator(path, key)``
    Map a citekey back to a ``"filename:line"`` string, independent of any
    particular parse — a report can call this for any key it already knows
    about without holding a parsed library around.

``duplicate_report(refs)``
    Find references that are probably the same work cited more than once:
    a shared DOI, a reused citekey, or a near-identical title.

BibTeX itself does not require one entry per line: v2's block parser handles
that correctly (confirmed against a real 438-entry file with only 250 lines
starting in column 1 — the rest are entries opening mid-indentation or
following another entry's closing brace on the same line), so nothing here
splits the file on newlines or on ``^@``.
"""

from __future__ import annotations

import logging
import pathlib
import re
import warnings
from collections import defaultdict
from collections.abc import Sequence
from typing import Any

import bibtexparser
from bibtexparser.model import DuplicateBlockKeyBlock, Entry, ParsingFailedBlock
from rapidfuzz import fuzz

from ..model import Name, Reference, Unread
from ..names import parse_name_list
from ..normalize import (
    clean,
    extract_dois,
    fold,
    join_title,
    normalize_doi,
    normalize_kind,
    normalize_pmid,
    parse_year,
)

__all__ = ["duplicate_report", "entry_kind", "entry_locator", "parse_bibtex", "read_bibtex"]

# bibtexparser logs every block it abandons, and with no handler configured
# Python's last-resort handler prints that line to stderr beside this tool's
# own account of the same block. A library adds a NullHandler to the loggers
# it owns; here it is added on bibtexparser's behalf, which leaves any handler
# an application configures untouched.
logging.getLogger("bibtexparser").addHandler(logging.NullHandler())


def parse_bibtex(path: pathlib.Path) -> tuple[list[Reference], list[Unread]]:
    """Parse *path* as BibTeX: the References, and every block left out of them.

    Uses bibtexparser's default middleware stack (string resolution + one
    layer of enclosing-brace removal per field) rather than a bespoke one:
    that default is what strips the outer ``{...}``/``"..."`` BibTeX wraps
    every field in without touching braces *inside* a value, which is what
    keeps an inner ``{GWAS}`` (capitalisation protection) or a fully braced
    single author (``{World Health Organization}``) intact for
    :func:`~bibaudit.names.parse_name_list` to see.

    A block bibtexparser could not attach to the library — a syntax error, or
    a second entry reusing a citekey, which is dropped from
    ``library.entries`` entirely — comes back as an
    :class:`~bibaudit.model.Unread` naming the file, line and reason, because
    the entry it belongs to is not checked and the run has to say so.
    """
    path = pathlib.Path(path)
    # bibtexparser imports parse_file into its top level without declaring an
    # __all__, which mypy --strict's implicit-reexport check flags even though
    # it is documented top-level API.
    library = bibtexparser.parse_file(str(path))  # type: ignore[attr-defined]
    references = [_entry_to_reference(path, entry) for entry in library.entries]
    return references, _unread_blocks(path, library.failed_blocks)


def read_bibtex(path: pathlib.Path) -> list[Reference]:
    """The References in *path*, each block left out of them raised as a warning.

    For a caller that wants only the References; :func:`parse_bibtex` returns
    the left-out blocks as data instead. Each warning names the file, line and
    reason, so the defect is visible even though the reference it belongs to
    cannot be built.
    """
    references, unread = parse_bibtex(path)
    for block in unread:
        # stacklevel=2 blames the caller of read_bibtex, the code that chose
        # to receive these as warnings.
        warnings.warn(str(block), RuntimeWarning, stacklevel=2)
    return references


# ---------------------------------------------------------------------------
# Entry -> Reference
# ---------------------------------------------------------------------------


def _select_creators(fields: dict[str, str]) -> tuple[list[Name], str]:
    """Creators for one entry, and the role marker if they came from ``editor``.

    An edited volume ("Methods in Biobanking", cited by its editors) has no
    ``author`` field at all — that is correct BibTeX, not a defect — so
    falling back to ``editor`` when ``author`` is absent is the right read of
    the entry rather than reporting zero authors. The returned role is
    empty for the ordinary case, matching
    ``adapters.zotero._select_creator_role``'s convention, so a comparison
    downstream sees the same ``raw["creator_role"] == "editor"`` marker
    regardless of which adapter produced the Reference.
    """
    author_field = fields.get("author")
    if author_field and author_field.strip():
        return parse_name_list(author_field), ""
    editor_field = fields.get("editor")
    if editor_field and editor_field.strip():
        return parse_name_list(editor_field), "editor"
    return [], ""


def _extract_doi(fields: dict[str, str]) -> str | None:
    """The entry's DOI, preferring the dedicated field over one buried in a URL.

    Crossref's BibTeX export writes the same DOI twice on many entries —
    once in ``DOI``, once as a resolver link in ``url`` — and the two
    commonly disagree only in case
    (``10.1158/1055-9965.EPI-20-0378`` vs. the url's
    ``...epi-20-0378``). Preferring the dedicated field means that
    disagreement is never even evaluated; falling back to ``url`` only when
    ``DOI`` is absent covers entries (mostly older ones) that carry a
    doi.org link but no separate DOI field.

    ``extract_dois`` (not a bare ``normalize_doi``) is used on *both* fields
    so a placeholder some reference managers write into ``doi`` — ``N/A``,
    ``TBD``, an empty pair of braces that survives as whitespace — is
    recognised as not-a-DOI and falls through to ``url`` instead of being
    normalised into a confident-looking fake like ``"n/a"`` that a registry
    lookup would then report as a bad identifier on an otherwise-fine entry.
    """
    doi_field = fields.get("doi")
    if doi_field and doi_field.strip():
        found = extract_dois(doi_field)
        if found:
            return found[0]
    url_field = fields.get("url")
    if url_field:
        found = extract_dois(url_field)
        if found:
            return found[0]
    return None


#: What ``eprinttype`` (BibLaTeX) or ``archiveprefix`` (the older spelling,
#: still emitted by tools that predate it) says when the companion ``eprint``
#: field holds a PMID rather than some other repository's number.
_PUBMED_EPRINT_TYPES = frozenset({"pubmed", "pmid"})


def _extract_pmid(fields: dict[str, str]) -> str | None:
    """The entry's PMID, from ``pmid`` or from a PubMed-typed ``eprint``.

    Both spellings reach a ``.bib`` file from ordinary tools: PubMed's own
    "Send to > Citation manager" route arrives, once converted, as a dedicated
    ``pmid = {28520842}``, while BibLaTeX-flavoured exports write
    ``eprint = {28520842}`` beside ``eprinttype = {pubmed}``.

    The type gate is load-bearing, not ceremony. ``eprint`` is a shared slot
    with no meaning of its own — the same field carries an arXiv id, an SSRN
    working-paper number or a HAL id depending on its companion — and an SSRN
    number is exactly as bare-numeric as a PMID. Reading one as the other
    would send a sound entry to PubMed under an identifier drawn from another
    registry's numbering, where it resolves to a different paper or to none.

    ``normalize_pmid`` (rather than the field's value as typed) is applied on
    both routes for the reason ``_extract_doi`` uses ``extract_dois``: a
    reference manager writing ``N/A`` or an empty pair of braces into ``pmid``
    must fall through as "no PMID recorded", not become a confident-looking
    identifier the audit then reports as bad.
    """
    pmid = normalize_pmid(fields.get("pmid"))
    if pmid:
        return pmid
    if fold(fields.get("eprinttype") or fields.get("archiveprefix")) in _PUBMED_EPRINT_TYPES:
        return normalize_pmid(fields.get("eprint"))
    return None


#: Entry types naming a book or a part of one that the shared type map does not
#: carry, nearly all of them BibLaTeX's. They are read here and not added to
#: ``normalize._KIND_MAP`` because registries use two of the same words for
#: something else: DataCite's ``Collection`` is a set of datasets, and
#: Crossref's ``proceedings`` would start contradicting an ``@inproceedings``.
_ENTRY_KINDS = {
    "mvbook": "book",
    "collection": "book",
    "mvcollection": "book",
    "proceedings": "book",
    "mvproceedings": "book",
    "reference": "book",
    "mvreference": "book",
    "bookinbook": "chapter",
    "suppbook": "chapter",
    "suppcollection": "chapter",
    "inreference": "chapter",
    "suppperiodical": "article",
    "review": "article",
    "www": "webpage",
}


def entry_kind(entry_type: str) -> str:
    """The internal kind of a ``.bib`` entry type, as bibtexparser lowercases it."""
    return _ENTRY_KINDS.get(entry_type) or normalize_kind(entry_type)


def _reference_kind(entry_type: str, fields: dict[str, str]) -> str:
    """The internal kind of one entry, which for a preprint its fields decide.

    BibLaTeX has no preprint type. Better BibTeX exports one as ``@online`` with
    ``pubstate = {prepublished}``, and the biblatex manual (§3.14.7) names arXiv
    in ``eprinttype``, or in its alias ``archiveprefix``. Any other ``eprint`` is
    no such mark: the field holds PubMed and JSTOR numbers too.
    """
    kind = entry_kind(entry_type)
    if kind != "webpage":
        return kind
    prepublished = fold(_first(fields, "pubstate")) == "prepublished"
    arxiv = fold(_first(fields, "eprinttype", "archiveprefix")) == "arxiv"
    return "preprint" if prepublished or arxiv else kind


def _first(fields: dict[str, str], *names: str) -> str | None:
    """The first of *names* holding any text, cleaned for display.

    BibTeX and BibLaTeX keep the same fact under different names, and an export
    may carry one of the pair empty, so a blank field falls through to the next.
    """
    for name in names:
        value = clean(fields.get(name))
        if value:
            return value
    return None


def _publisher(fields: dict[str, str], kind: str) -> str | None:
    """The publisher, which a report or a thesis keeps in ``institution``.

    The biblatex manual gives ``@report`` and ``@thesis`` an ``institution``
    and no ``publisher``; BibTeX's ``@techreport`` uses ``institution`` and
    its ``@phdthesis`` and ``@mastersthesis`` use ``school``, which biblatex
    accepts as an alias.
    """
    if kind in {"report", "thesis"}:
        return _first(fields, "publisher", "institution", "school")
    return _first(fields, "publisher")


def _container(fields: dict[str, str], kind: str) -> str | None:
    """The journal, the book a chapter appeared in, or the series a book did.

    BibLaTeX calls the journal ``journaltitle`` and treats ``journal`` as an
    alias of it, so ``journaltitle`` wins where an entry has both.
    ``journalsubtitle`` is not joined on, as ``booksubtitle`` is: Better BibTeX
    writes a newspaper's section there. ``series`` is read on a book alone,
    because on an article it numbers the journal's own series ("3rd ser.").
    """
    container = _first(fields, "journaltitle", "journal") or join_title(
        fields.get("booktitle"), fields.get("booksubtitle")
    )
    return container or (_first(fields, "series") if kind == "book" else None)


#: An issue identified by number: "3", "1-2", "3es", "suppl 3", "6 Pt 1".
_NUMBERED_ISSUE_RE = re.compile(
    r"(?:(?:supplement|suppl|part|pt|s)?[\s._]*+\d++[a-z]{0,2}+[\s,/\u2013-]*+)++", re.IGNORECASE
)


def _issue(fields: dict[str, str]) -> str | None:
    """The issue number, from ``number`` or from a numbered ``issue``.

    The biblatex manual keeps ``issue`` for a designation that dates the issue,
    such as "Spring", and sends "Suppl. 3" to ``number``; Better BibTeX writes
    "suppl 3" to ``issue``. Registries file the number, so a designation
    compared with it would disagree on a correct entry.
    """
    number = _first(fields, "number")
    if number:
        return number
    issue = _first(fields, "issue")
    return issue if issue and _NUMBERED_ISSUE_RE.fullmatch(issue) else None


def _pages(fields: dict[str, str], kind: str) -> str | None:
    """The pages, or the article number BibLaTeX keeps in ``eid``.

    The biblatex manual defines ``eid`` for an article or a chapter-like section
    of a larger work. On a report Better BibTeX writes the issuing body's own
    document number there, such as ICH's "E9(R1)", which locates no page.
    """
    names = ("pages", "eid") if kind in {"article", "chapter"} else ("pages",)
    return _first(fields, *names)


def _entry_to_reference(path: pathlib.Path, entry: Entry) -> Reference:
    """Build one Reference from a parsed bibtexparser Entry.

    Field names arrive from bibtexparser in whatever case the source file
    used (``DOI``, ``ISSN``, ``url`` all appear in the same real file); every
    lookup here goes through *fields*, a lowercase-keyed copy, while *raw*
    keeps the original casing intact as "untouched adapter output".
    """
    raw: dict[str, Any] = {name: field.value for name, field in entry.fields_dict.items()}
    fields = {name.lower(): value for name, value in raw.items()}

    authors, role = _select_creators(fields)
    if role:
        raw["creator_role"] = role

    kind = _reference_kind(entry.entry_type, fields)

    return Reference(
        key=entry.key,
        locator=entry_locator(path, entry.key),
        kind=kind,
        source_type=entry.entry_type,
        doi=_extract_doi(fields),
        pmid=_extract_pmid(fields),
        isbn=_first(fields, "isbn"),
        url=_first(fields, "url"),
        title=join_title(fields.get("title"), fields.get("subtitle")),
        authors=authors,
        # BibTeX conventionally uses "year"; a "date" field (Zotero's Better
        # BibTeX export, some CSL-flavoured .bib files) is the fallback
        # parse_year handles on its own once handed the right string.
        year=parse_year(fields.get("year")) or parse_year(fields.get("date")),
        container=_container(fields, kind),
        volume=_first(fields, "volume"),
        issue=_issue(fields),
        pages=_pages(fields, kind),
        publisher=_publisher(fields, kind),
        raw=raw,
    )


def _unread_blocks(path: pathlib.Path, failed_blocks: list[ParsingFailedBlock]) -> list[Unread]:
    """One :class:`~bibaudit.model.Unread` per block bibtexparser could not parse.

    A duplicate-citekey block is bibtexparser's own way of catching a real
    defect (two entries claiming the same key): it does not raise, it quietly
    excludes the second entry from ``library.entries`` and records a
    :class:`DuplicateBlockKeyBlock` here instead. Left unreported,
    ``read_bibtex`` returns 437 references from a 438-entry file with no
    indication why.
    """
    unread: list[Unread] = []
    for block in failed_blocks:
        line = block.start_line
        location = f"{path.name}:{line + 1}" if line is not None else path.name
        if isinstance(block, DuplicateBlockKeyBlock):
            unread.append(
                Unread(
                    location,
                    f"duplicate citekey {block.key!r} — the second entry using this "
                    "key was discarded and is not in the audit",
                    key=block.key,
                )
            )
            continue
        # BlockAbortedException (bibtexparser's usual syntax-error exception)
        # carries its message in .abort_reason, not in str(exc) — the base
        # Exception is constructed without one, so str() alone is blank.
        reason = getattr(block.error, "abort_reason", None) or str(block.error) or repr(block.error)
        unread.append(Unread(location, f"block failed to parse ({reason})"))
    return unread


# ---------------------------------------------------------------------------
# entry_locator
# ---------------------------------------------------------------------------

#: "@type" and an opening delimiter start a block. BibTeX accepts "(" as the
#: delimiter as readily as "{", and bibtexparser reads both.
_BLOCK_OPEN_RE = re.compile(r"@([A-Za-z]+)\s*([{(])")

#: The citekey after an entry's opening delimiter: "key," or, rarely, "key}" /
#: "key)" for a field-less entry. Each class excludes comma, whitespace and
#: that block's own closing delimiter rather than allowlisting characters,
#: because real citekeys use ':', '.' and '/' (DOI-derived keys, Better
#: BibTeX's "auto-export" keys) that an allowlist would have to keep growing
#: to cover.
_ENTRY_KEY_RE = {
    "{": re.compile(r"\s*([^,\s}]+)\s*[,}]"),
    "(": re.compile(r"\s*([^,\s)]+)\s*[,)]"),
}

#: "@string", "@comment" and "@preamble" open blocks too. None of them has a
#: citekey worth indexing, and each is skipped whole whatever it begins with,
#: so neither a macro name that collides with a real citekey nor an entry
#: quoted inside a comment can shadow the entry's own line.
_NON_ENTRY_BLOCK_TYPES = frozenset({"string", "comment", "preamble"})

#: (resolved path, mtime_ns) -> {citekey: 1-based line number}. entry_locator
#: is called once per reference — hundreds of times in one read_bibtex() run
#: — so the file is regex-scanned once per (path, mtime) rather than once per
#: call; without this, locating N references would cost O(N * file size)
#: instead of O(file size + N).
_LINE_CACHE: dict[tuple[str, int], dict[str, int]] = {}


def _block_end(text: str, i: int, parenthesised: bool, track_quotes: bool) -> int | None:
    """Index just past the delimiter closing a block whose body starts at *i*.

    The rule is bibtexparser's own, so the locator and the parser agree on
    where a block ends. A braced block closes at the ``}`` balancing its
    opener. A parenthesised block closes at the first ``)`` outside every
    nested ``{...}`` and, with *track_quotes*, outside a ``"..."`` value at
    brace depth 0: a ``)`` is ordinary text in both places, and a DOI such as
    ``10.1016/S0140-6736(03)14065-2`` carries two. ``@comment`` blocks do not
    track quotes, because free text may leave one unbalanced. ``None`` when the
    block never closes.
    """
    depth = 0
    in_quotes = False
    for j in range(i, len(text)):
        c = text[j]
        if c == "{":
            depth += 1
        elif c == "}":
            if depth > 0:
                depth -= 1
            elif not parenthesised:
                return j + 1
        elif parenthesised and depth == 0:
            if c == '"' and track_quotes:
                in_quotes = not in_quotes
            elif c == ")" and not in_quotes:
                return j + 1
    return None


def _citekey_lines(path: pathlib.Path) -> dict[str, int]:
    """citekey -> 1-based line number for every entry in *path*, cached by mtime."""
    resolved = path.resolve()
    cache_key = (str(resolved), resolved.stat().st_mtime_ns)
    cached = _LINE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    text = resolved.read_text(encoding="utf-8")
    lines: dict[str, int] = {}
    line_no = 1
    pos = 0  # last position line_no has been advanced to
    scan_from = 0
    # Repeated search-and-skip rather than a flat finditer(): a bare
    # _BLOCK_OPEN_RE.finditer(text) matches "@type{" anywhere in the raw text,
    # including *inside* another entry's own title — "A study mentioning
    # @article{other-key, as an example}" — and when that fake occurrence
    # comes first in the file, lines.setdefault keeps it and the real
    # "other-key" entry is reported at the wrong line. So once a block is
    # found, its own body is skipped from *that block's* opening delimiter
    # only — never across the free text between blocks, which BibTeX's
    # implicit-comment rule leaves unbalanced by design (a stray "{" in a note
    # is not a defect) and which a whole-file depth counter would misread as
    # "still inside a block" forever after.
    while True:
        match = _BLOCK_OPEN_RE.search(text, scan_from)
        if match is None:
            break
        start = match.start()
        block_type = match.group(1).lower()
        delimiter = match.group(2)
        if block_type not in _NON_ENTRY_BLOCK_TYPES:
            key = _ENTRY_KEY_RE[delimiter].match(text, match.end())
            if key is None:
                # No citekey where bibtexparser requires one, so the parser
                # rejects this opening too and there is no body to skip.
                scan_from = start + 1
                continue
            line_no += text.count("\n", pos, start)
            pos = start
            # First occurrence wins. A duplicate citekey's second block never
            # reaches library.entries (see _unread_blocks), so its line
            # must not overwrite the line of the entry actually in the audit.
            lines.setdefault(key.group(1), line_no)

        end = _block_end(
            text, match.end(), delimiter == "(", track_quotes=block_type != "comment"
        )
        # None means the block never closes: a syntax error bibtexparser will
        # already have reported via _unread_blocks. Resuming right after
        # its opener (rather than scanning to EOF as "still inside") keeps that
        # one bad block from hiding every entry that follows it, at the cost
        # of possibly re-scanning its own (already broken) interior.
        scan_from = end if end is not None else start + 1

    # Drop any earlier snapshot of this same path so a long-lived process
    # that re-reads a file across edits does not accumulate one cache entry
    # per edit forever.
    for stale_key in [k for k in _LINE_CACHE if k[0] == cache_key[0] and k != cache_key]:
        del _LINE_CACHE[stale_key]
    _LINE_CACHE[cache_key] = lines
    return lines


def entry_locator(path: pathlib.Path, key: str) -> str:
    """A clickable ``"filename:line"`` locator for citekey *key* in *path*.

    Only the basename is used, matching the exact form ``Reference.locator``
    itself documents for a bibliography ("references.bib:412"): unlike a
    per-page ``.qmd`` locator, where the directory disambiguates one page
    among hundreds, a bibliography is normally one shared file, and a full
    path would just repeat the same prefix on every line of a report.
    """
    path = pathlib.Path(path)
    line = _citekey_lines(path).get(key)
    if line is None:
        # A key that came from read_bibtex() on this same file always has a
        # line; this only fires for a key looked up against a file that
        # changed (or never contained it), and "filename:?" is a better
        # failure than a KeyError aborting an otherwise-successful report.
        return f"{path.name}:?"
    return f"{path.name}:{line}"


# ---------------------------------------------------------------------------
# duplicate_report
# ---------------------------------------------------------------------------

#: rapidfuzz's fuzz.ratio() is on a 0-100 scale; this is the contract's 0.95
#: threshold expressed on that scale.
_TITLE_SIMILARITY_THRESHOLD = 95.0


def duplicate_report(refs: Sequence[Reference]) -> dict[str, list[str]]:
    """Group *refs* into three kinds of probable accidental duplication.

    Always returns exactly the keys ``"doi"``, ``"key"`` and ``"title"``,
    each a list of one human-readable line per colliding group (empty when
    nothing collided in that category). A duplicate DOI under two different
    citekeys is a common, real defect (a paper pasted into the bibliography
    twice under two different keys, once by hand and once from an export) —
    distinct from a duplicate *citekey*, which bibtexparser itself already
    prevents from reaching a single ``read_bibtex()`` call's output (see
    ``read_bibtex``'s failed-block handling); the "key" category exists for
    callers that merge references from more than one source, where the same
    key can legitimately reappear.
    """
    report: dict[str, list[str]] = {"doi": [], "key": [], "title": []}

    by_doi: dict[str, list[Reference]] = defaultdict(list)
    for ref in refs:
        if ref.doi:
            by_doi[normalize_doi(ref.doi)].append(ref)
    for doi, group in sorted(by_doi.items()):
        if len(group) > 1:
            where = ", ".join(f"{r.key} ({r.locator})" for r in group)
            report["doi"].append(f"{doi}: {where}")

    by_key: dict[str, list[Reference]] = defaultdict(list)
    for ref in refs:
        by_key[ref.key].append(ref)
    for key, group in sorted(by_key.items()):
        if len(group) > 1:
            where = ", ".join(r.locator for r in group)
            report["key"].append(f"{key}: {where}")

    # Folded once per reference up front so an O(n^2) comparison pays for
    # fold() O(n) times, not O(n) times per candidate pair.
    titled = [(ref, fold(ref.title)) for ref in refs if ref.title and fold(ref.title)]
    for i, (left, left_folded) in enumerate(titled):
        for right, right_folded in titled[i + 1 :]:
            if right.key == left.key:
                continue
            score = fuzz.ratio(left_folded, right_folded)
            if score >= _TITLE_SIMILARITY_THRESHOLD:
                report["title"].append(
                    f"{left.key} ({left.locator}) ~ {right.key} ({right.locator}) "
                    f"[{score:.0f}%]: {clean(left.title)}"
                )

    return report
