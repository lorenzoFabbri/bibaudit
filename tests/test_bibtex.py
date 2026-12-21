"""Reading a BibTeX (``.bib``) file into References: parsing, DOI recovery,
creator handling, entry locators and duplicate detection.

``tests/data/sample.bib`` is deliberately irregular — two entries sharing one
physical line, a citekey reused across two blocks, a block whose closing
brace was never typed — because a real ``.bib`` file, hand-maintained or
exported by different tools over the years, looks exactly like this. A
parser only exercised on tidy one-entry-per-line input is not exercised by
anything a user will actually hand it.
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys
import warnings

import pytest

from bibaudit.adapters.bibtex import duplicate_report, entry_locator, parse_bibtex, read_bibtex
from bibaudit.model import Reference
from bibaudit.normalize import normalize_kind

_FIXTURE = pathlib.Path(__file__).parent / "data" / "sample.bib"


@pytest.fixture
def refs() -> list[Reference]:
    """The fixture's References, with its two expected warnings silenced.

    The warnings themselves (duplicate citekey, unterminated block) are
    asserted on directly in ``TestFailedBlocks``, which calls
    :func:`read_bibtex` again with ``pytest.warns`` instead of using this
    fixture — silencing them here only keeps the rest of the suite's output
    clean.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return read_bibtex(_FIXTURE)


def _by_key(refs: list[Reference], key: str) -> Reference:
    return next(r for r in refs if r.key == key)


class TestParsing:
    def test_entry_count(self, refs: list[Reference]) -> None:
        """13 ``@``-blocks are in the file; two never become References.

        ``dupkey2022``'s second block is dropped by bibtexparser itself
        (a reused citekey), and ``malformed2023`` never closes, so 11
        entries, not 13, reach ``read_bibtex``'s return value.
        """
        assert len(refs) == 11

    def test_entries_sharing_one_physical_line_are_both_read(self, refs: list[Reference]) -> None:
        """BibTeX has no one-entry-per-line rule; v2's block parser does not need one."""
        keys = {r.key for r in refs}
        assert {"oneline1", "oneline2"} <= keys
        assert _by_key(refs, "oneline1").title == "First inline entry"
        assert _by_key(refs, "oneline2").title == "Second inline entry"

    def test_at_sign_inside_a_title_does_not_break_parsing(self, refs: list[Reference]) -> None:
        """An ``@`` inside a field must not be read as a new block opening."""
        ref = _by_key(refs, "atsign2021")
        assert ref.title == "Response to @mentions in social media surveillance"


class TestDoiExtraction:
    def test_parenthesised_lancet_doi_survives(self, refs: list[Reference]) -> None:
        """Elsevier/Lancet DOIs contain parentheses; see normalize.DOI_PATTERN."""
        ref = _by_key(refs, "lancetdoi2003")
        assert ref.doi == "10.1016/s0140-6736(03)14065-2"

    def test_doi_only_in_url_field_is_recovered(self, refs: list[Reference]) -> None:
        """An entry with no ``doi`` field but a doi.org ``url`` still yields a DOI."""
        ref = _by_key(refs, "urlonlydoi2019")
        assert ref.doi == "10.1234/urlonly.2019"


class TestPmidExtraction:
    """The two field spellings a PMID reaches a ``.bib`` file under.

    Written per test rather than added to ``sample.bib``: that fixture's entry
    count and per-entry line numbers are asserted on elsewhere, and a PMID is
    not what it is a fixture of.
    """

    @staticmethod
    def _pmid_of(tmp_path: pathlib.Path, *lines: str) -> str | None:
        path = tmp_path / "pmid.bib"
        body = "\n".join(f"  {line}," for line in lines)
        path.write_text(f"@article{{kim2017,\n{body}\n}}\n", encoding="utf-8")
        return read_bibtex(path)[0].pmid

    def test_a_dedicated_pmid_field_is_read(self, tmp_path: pathlib.Path) -> None:
        assert self._pmid_of(tmp_path, "pmid = {28520842}") == "28520842"

    def test_eprint_is_read_when_eprinttype_says_pubmed(self, tmp_path: pathlib.Path) -> None:
        """BibLaTeX's spelling: the number in ``eprint``, its registry in
        ``eprinttype``.
        """
        pmid = self._pmid_of(tmp_path, "eprint = {28520842}", "eprinttype = {pubmed}")
        assert pmid == "28520842"

    def test_eprint_is_read_when_archiveprefix_says_pubmed(self, tmp_path: pathlib.Path) -> None:
        """The older spelling of the same companion field, and still the one
        most exports write.
        """
        pmid = self._pmid_of(tmp_path, "eprint = {28520842}", "archiveprefix = {PubMed}")
        assert pmid == "28520842"

    def test_an_eprint_from_another_repository_is_not_a_pmid(
        self, tmp_path: pathlib.Path
    ) -> None:
        """``eprint`` has no meaning without its type. An SSRN working-paper
        number is as bare-numeric as a PMID, and reading it as one would send
        the entry to PubMed under another registry's numbering — where it
        names a different paper rather than nothing.
        """
        assert self._pmid_of(tmp_path, "eprint = {4573842}", "eprinttype = {ssrn}") is None

    def test_an_untyped_eprint_is_not_a_pmid(self, tmp_path: pathlib.Path) -> None:
        assert self._pmid_of(tmp_path, "eprint = {4573842}") is None

    def test_the_dedicated_field_wins_over_a_typed_eprint(
        self, tmp_path: pathlib.Path
    ) -> None:
        pmid = self._pmid_of(
            tmp_path, "pmid = {28520842}", "eprint = {26320033}", "eprinttype = {pubmed}"
        )
        assert pmid == "28520842"

    def test_a_non_numeric_pmid_field_is_refused(self, tmp_path: pathlib.Path) -> None:
        """A placeholder must fall through as "no PMID recorded" rather than
        become a confident-looking identifier — the same reason ``_extract_doi``
        goes through ``extract_dois`` instead of normalising whatever it finds.
        """
        assert self._pmid_of(tmp_path, "pmid = {N/A}") is None

    def test_an_empty_pmid_field_is_refused(self, tmp_path: pathlib.Path) -> None:
        assert self._pmid_of(tmp_path, "pmid = {}") is None

    def test_a_placeholder_in_a_typed_eprint_is_refused_too(
        self, tmp_path: pathlib.Path
    ) -> None:
        """``normalize_pmid`` is applied on both routes, not just the first.

        A manager that writes ``N/A`` into ``pmid`` writes it into ``eprint``
        as readily, and the companion ``eprinttype`` says nothing about whether
        the number beside it is one. Passing the value through unnormalised
        makes ``compare._check_pmid`` report a placeholder as a stored PMID
        that disagrees with the registry's.
        """
        assert self._pmid_of(tmp_path, "eprint = {N/A}", "eprinttype = {pubmed}") is None

    def test_an_entry_with_neither_field_has_no_pmid(self, refs: list[Reference]) -> None:
        """Nothing in ``sample.bib`` carries a PMID under any spelling, so
        every reference read from it must come back with ``None`` — the state
        that says "this bibliography does not record one".
        """
        assert [r.pmid for r in refs] == [None] * len(refs)


class TestBibLaTeXSpellings:
    """BibLaTeX renames fields BibTeX already has and splits two others in half.

    Better BibTeX writes BibLaTeX, so a reader that knows only BibTeX's names
    reports the journal of nearly every article in such a file as missing.
    """

    @staticmethod
    def _read(tmp_path: pathlib.Path, *lines: str, kind: str = "article") -> Reference:
        path = tmp_path / "biblatex.bib"
        body = "\n".join(f"  {line}," for line in lines)
        path.write_text(f"@{kind}{{key2020,\n{body}\n}}\n", encoding="utf-8")
        return read_bibtex(path)[0]

    def test_journaltitle_is_the_container(self, tmp_path: pathlib.Path) -> None:
        assert self._read(tmp_path, "journaltitle = {Epidemiology}").container == "Epidemiology"

    def test_journaltitle_wins_over_its_alias(self, tmp_path: pathlib.Path) -> None:
        ref = self._read(tmp_path, "journal = {Epidemiol.}", "journaltitle = {Epidemiology}")
        assert ref.container == "Epidemiology"

    def test_a_blank_journaltitle_falls_through(self, tmp_path: pathlib.Path) -> None:
        ref = self._read(tmp_path, "journaltitle = {{ }}", "journal = {Epidemiology}")
        assert ref.container == "Epidemiology"

    def test_a_newspaper_section_is_not_part_of_the_journal(self, tmp_path: pathlib.Path) -> None:
        """Better BibTeX writes a newspaper's section into ``journalsubtitle``."""
        ref = self._read(tmp_path, "journaltitle = {The Guardian}", "journalsubtitle = {Science}")
        assert ref.container == "The Guardian"

    def test_booksubtitle_completes_the_book_title(self, tmp_path: pathlib.Path) -> None:
        ref = self._read(
            tmp_path, "booktitle = {AIDS Epidemiology}", "booksubtitle = {Methodological Issues}",
            kind="incollection",
        )
        assert ref.container == "AIDS Epidemiology: Methodological Issues"

    def test_subtitle_completes_the_title(self, tmp_path: pathlib.Path) -> None:
        ref = self._read(tmp_path, "title = {Causal Inference}", "subtitle = {What If}")
        assert ref.title == "Causal Inference: What If"

    def test_eid_is_an_article_s_number(self, tmp_path: pathlib.Path) -> None:
        assert self._read(tmp_path, "eid = {e1001234}").pages == "e1001234"

    def test_eid_is_a_chapter_s_number(self, tmp_path: pathlib.Path) -> None:
        assert self._read(tmp_path, "eid = {12}", kind="incollection").pages == "12"

    def test_pages_win_over_eid(self, tmp_path: pathlib.Path) -> None:
        assert self._read(tmp_path, "eid = {2}", "pages = {130--139}").pages == "130--139"

    def test_a_report_s_document_number_is_not_a_page(self, tmp_path: pathlib.Path) -> None:
        """ICH guidelines are exported with ``eid = {E9(R1)}``."""
        assert self._read(tmp_path, "eid = {E9(R1)}", kind="report").pages is None

    @pytest.mark.parametrize("issue", ["suppl 3", "Supplement_3", "S1", "3 Pt 1", "1-2", "4es"])
    def test_a_numbered_issue_is_read(self, tmp_path: pathlib.Path, issue: str) -> None:
        assert self._read(tmp_path, f"issue = {{{issue}}}").issue == issue

    def test_number_wins_over_issue(self, tmp_path: pathlib.Path) -> None:
        assert self._read(tmp_path, "issue = {suppl 3}", "number = {4}").issue == "4"

    @pytest.mark.parametrize("issue", ["Spring", "Spring 2010", "June 5", "ja"])
    def test_a_designation_is_not_a_number(self, tmp_path: pathlib.Path, issue: str) -> None:
        """"Spring 2010" and a registry's "2" can be the same issue."""
        assert self._read(tmp_path, f"issue = {{{issue}}}").issue is None

    @pytest.mark.parametrize(
        ("kind", "field"),
        [
            ("report", "institution"),
            ("techreport", "institution"),
            ("thesis", "institution"),
            ("phdthesis", "school"),
            ("mastersthesis", "school"),
        ],
    )
    def test_a_report_or_thesis_keeps_its_publisher_in_institution(
        self, tmp_path: pathlib.Path, kind: str, field: str
    ) -> None:
        ref = self._read(tmp_path, f"{field} = {{RAND Corporation}}", kind=kind)
        assert ref.publisher == "RAND Corporation"

    def test_a_report_s_own_publisher_wins(self, tmp_path: pathlib.Path) -> None:
        ref = self._read(
            tmp_path, "institution = {Epidemiology}", "publisher = {openRxiv}", kind="report"
        )
        assert ref.publisher == "openRxiv"

    def test_an_institution_is_no_publisher_on_other_types(self, tmp_path: pathlib.Path) -> None:
        assert self._read(tmp_path, "institution = {RAND Corporation}", kind="book").publisher is None

    def test_a_book_s_series_is_its_container(self, tmp_path: pathlib.Path) -> None:
        series = "series = {Statistics for Biology and Health}"
        assert self._read(tmp_path, series, kind="book").container == (
            "Statistics for Biology and Health"
        )
        assert self._read(tmp_path, series).container is None

    @pytest.mark.parametrize(
        ("entry_type", "expected"),
        [
            ("collection", "book"), ("mvbook", "book"), ("mvcollection", "book"),
            ("proceedings", "book"), ("mvproceedings", "book"), ("reference", "book"),
            ("mvreference", "book"), ("bookinbook", "chapter"), ("suppbook", "chapter"),
            ("suppcollection", "chapter"), ("inreference", "chapter"),
            ("suppperiodical", "article"), ("review", "article"), ("www", "webpage"), ("Collection", "book"),
            ("inproceedings", "article"), ("online", "webpage"), ("software", "other"),
        ],
    )
    def test_entry_types(self, tmp_path: pathlib.Path, entry_type: str, expected: str) -> None:
        """A ``@collection`` read as ``other`` is never looked up as a book."""
        assert self._read(tmp_path, "title = {T}", kind=entry_type).kind == expected

    @pytest.mark.parametrize(
        ("entry_type", "line", "expected"),
        [
            ("online", "pubstate = {prepublished}", "preprint"),
            ("online", "pubstate = {inpress}", "webpage"),
            ("online", "eprinttype = {arXiv}", "preprint"),
            ("online", "archiveprefix = {arXiv}", "preprint"),
            ("online", "eprinttype = {jstor}", "webpage"),
            ("article", "pubstate = {prepublished}", "article"),
        ],
    )
    def test_an_online_entry_marked_as_a_preprint_is_one(
        self, tmp_path: pathlib.Path, entry_type: str, line: str, expected: str
    ) -> None:
        assert self._read(tmp_path, line, kind=entry_type).kind == expected

    @pytest.mark.parametrize("registry_type", ["Collection", "proceedings"])
    def test_a_registry_s_use_of_the_same_word_is_left_alone(self, registry_type: str) -> None:
        """DataCite's ``Collection`` is a set of datasets, not an edited book."""
        assert normalize_kind(registry_type) == "other"


class TestCreators:
    def test_editor_is_used_when_there_is_no_author(self, refs: list[Reference]) -> None:
        """An edited volume with no ``author`` field is correct BibTeX, not empty authors."""
        ref = _by_key(refs, "editedvolume2015")
        assert ref.raw.get("creator_role") == "editor"
        assert [a.family for a in ref.authors] == ["Hidalgo"]

    def test_collective_author_is_one_creator_not_several(self, refs: list[Reference]) -> None:
        ref = _by_key(refs, "collectiveauthor2018")
        assert len(ref.authors) == 1
        assert ref.authors[0].collective
        assert "Collaborative Group" in ref.authors[0].literal

    def test_and_others_is_kept_as_a_truncation_marker(self, refs: list[Reference]) -> None:
        ref = _by_key(refs, "etal2020")
        assert len(ref.authors) == 3
        assert ref.authors[-1].et_al


class TestLocator:
    def test_line_numbers_point_at_each_entrys_opening_brace(self, refs: list[Reference]) -> None:
        by_key = {r.key: r.locator for r in refs}
        assert by_key["oneline1"] == "sample.bib:9"
        assert by_key["oneline2"] == "sample.bib:9"  # both entries open on the same line
        assert by_key["atsign2021"] == "sample.bib:10"
        assert by_key["lancetdoi2003"] == "sample.bib:16"
        assert by_key["dupkey2022"] == "sample.bib:62"  # the surviving, first block

    def test_entry_locator_agrees_with_read_bibtexs_own_locator(self, refs: list[Reference]) -> None:
        """entry_locator is a standalone re-lookup; it must find the same line
        read_bibtex already attached to each Reference.
        """
        for ref in refs:
            assert entry_locator(_FIXTURE, ref.key) == ref.locator

    def test_unknown_key_gets_a_placeholder_not_a_keyerror(self) -> None:
        assert entry_locator(_FIXTURE, "nonexistent-key") == "sample.bib:?"

    def test_a_parenthesised_block_is_located_like_a_braced_one(
        self, tmp_path: pathlib.Path
    ) -> None:
        """BibTeX lets ``(...)`` delimit a block as well as ``{...}``, and the
        parser reads both, so the locator must find both.

        ``paren2003`` holds a ``)`` inside a braced DOI and another inside a
        quoted value, and neither closes the block. Were either taken for the
        closing delimiter, the scan would resume inside the block and meet the
        quoted ``@article(after2021,`` text first, which would claim the real
        ``after2021`` entry's line.
        """
        path = tmp_path / "paren.bib"
        path.write_text(
            "@article{braced2020,\n"
            "  title = {Braced},\n"
            "}\n"
            "\n"
            "@article(paren2003,\n"
            "  doi = {10.1016/S0140-6736(03)14065-2},\n"
            '  note = "a ) here, then @article(after2021, as text",\n'
            ")\n"
            "@misc(fieldless2021)\n"
            "@article{after2021,\n"
            "  title = {After},\n"
            "}\n",
            encoding="utf-8",
        )
        assert {r.key: r.locator for r in read_bibtex(path)} == {
            "braced2020": "paren.bib:1",
            "paren2003": "paren.bib:5",
            "fieldless2021": "paren.bib:9",
            "after2021": "paren.bib:10",
        }

    def test_a_comment_is_skipped_whole_whatever_it_holds(self, tmp_path: pathlib.Path) -> None:
        """An entry quoted inside ``@comment`` must not claim the real entry's line.

        The braced comment opens with free text rather than a ``key,``, which
        is what an ordinary comment looks like. The parenthesised one holds a
        lone ``"``: comments are free text, so that quote opens no value and
        the ``)`` after it still closes the block.
        """
        path = tmp_path / "comment.bib"
        path.write_text(
            "@comment{exported from the group library; see @article{real2022, below}}\n"
            '@comment(note, a stray " quote, and @article(real2022, again)\n'
            "@article{real2022,\n"
            "  title = {Real},\n"
            "}\n",
            encoding="utf-8",
        )
        assert [r.locator for r in read_bibtex(path)] == ["comment.bib:3"]


class TestFailedBlocks:
    """bibtexparser's own recovery from two different defects, surfaced as warnings."""

    def test_duplicate_citekey_keeps_only_the_first_entry(self, refs: list[Reference]) -> None:
        matches = [r for r in refs if r.key == "dupkey2022"]
        assert len(matches) == 1
        assert matches[0].title == "The entry that should survive"

    @staticmethod
    def _messages() -> list[str]:
        with pytest.warns(RuntimeWarning) as caught:
            read_bibtex(_FIXTURE)
        return [str(w.message) for w in caught]

    def test_duplicate_citekey_raises_a_warning_naming_key_and_line(self) -> None:
        assert any(
            re.search(r"sample\.bib:68.*duplicate citekey 'dupkey2022'", m) for m in self._messages()
        )

    def test_unterminated_block_raises_a_warning_naming_its_line(self) -> None:
        assert any(re.search(r"sample\.bib:74.*block failed to parse", m) for m in self._messages())

    def test_the_fixture_raises_exactly_those_two_warnings(self) -> None:
        assert len(self._messages()) == 2

    def test_parse_bibtex_returns_the_left_out_blocks_as_data(self) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            references, unread = parse_bibtex(_FIXTURE)
        assert references
        assert [(u.locator, u.key) for u in unread] == [
            ("sample.bib:68", "dupkey2022"),
            ("sample.bib:74", None),
        ]

    def test_bibtexparser_prints_nothing_of_its_own(self, tmp_path: pathlib.Path) -> None:
        """Its abort message would otherwise reach stderr beside this tool's own.

        Run in a fresh interpreter because pytest installs logging handlers of
        its own, which keep Python's last-resort handler from ever printing.
        """
        path = tmp_path / "broken.bib"
        path.write_text("@article{bad,key2021,\n  title = {T}\n}\n", encoding="utf-8")
        script = (
            "import sys; from bibaudit.adapters.bibtex import parse_bibtex; "
            "print(len(parse_bibtex(sys.argv[1])[1]))"
        )
        done = subprocess.run(
            [sys.executable, "-c", script, str(path)], capture_output=True, text=True, check=True
        )
        assert done.stdout.strip() == "1"
        assert done.stderr == ""

    def test_unterminated_block_produces_no_reference(self, refs: list[Reference]) -> None:
        assert not any(r.key == "malformed2023" for r in refs)


class TestDuplicateReport:
    """Grouping probable accidental duplicates: shared DOI, reused key, near title."""

    def test_shared_doi_is_reported_regardless_of_case(self, refs: list[Reference]) -> None:
        """shareddoia2021/shareddoib2021 differ only in DOI case; normalize_doi
        folds both to the same key before grouping.
        """
        report = duplicate_report(refs)
        assert len(report["doi"]) == 1
        assert "shareddoia2021" in report["doi"][0]
        assert "shareddoib2021" in report["doi"][0]

    def test_entries_with_distinct_dois_produce_no_extra_groups(self, refs: list[Reference]) -> None:
        report = duplicate_report(refs)
        joined = " ".join(report["doi"])
        assert "lancetdoi2003" not in joined
        assert "urlonlydoi2019" not in joined

    def test_report_always_carries_all_three_categories(self, refs: list[Reference]) -> None:
        """Empty categories are still present as empty lists, not omitted."""
        assert duplicate_report(refs).keys() == {"doi", "key", "title"}

    def test_reused_citekey_across_merged_sources_is_reported(self) -> None:
        """read_bibtex on one file never returns two References sharing a key
        (bibtexparser drops the second block first, see TestFailedBlocks); this
        category exists for a caller that merges references from more than one
        file, where the same key can legitimately reappear.
        """
        merged = [
            Reference(key="shared", locator="a.bib:1", title="Paper A"),
            Reference(key="shared", locator="b.bib:9", title="Paper B"),
        ]
        report = duplicate_report(merged)
        assert len(report["key"]) == 1
        assert "a.bib:1" in report["key"][0]
        assert "b.bib:9" in report["key"][0]

    def test_near_identical_titles_are_reported(self) -> None:
        """One paper cited twice under two keys, once by hand and once from an export."""
        near = [
            Reference(key="a", locator="a.bib:1", title="Shift work and colorectal cancer risk"),
            Reference(key="b", locator="b.bib:2", title="Shift work and colorectal cancer risks"),
        ]
        assert len(duplicate_report(near)["title"]) == 1

    def test_dissimilar_titles_are_not_reported(self) -> None:
        different = [
            Reference(key="a", locator="a.bib:1", title="A study of pancreatic cancer"),
            Reference(key="b", locator="b.bib:2", title="An entirely unrelated paper on marine biology"),
        ]
        assert duplicate_report(different)["title"] == []
