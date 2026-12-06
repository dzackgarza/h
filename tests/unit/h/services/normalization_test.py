import http.server
import threading
from datetime import UTC, datetime
from unittest import mock
from unittest.mock import sentinel
from urllib.parse import quote

import pytest

from h.models import AnnotationNormalized
from h.services.normalization import (
    NormalizationService,
    _html_source_extract,
    factory,
)
from h.services.pdf_math import MathRecoveryError


class TestNormalize:
    def test_normalize_missing_backfills_only_quote_bearing_rows_without_one(
        self, svc, html_source_extract, factories, db_session
    ):
        html_source_extract.side_effect = lambda _uri, exact, *_context: exact
        missing = self.annotation(factories, "plain existing prose", "https://ex.com/a")
        existing = self.annotation(factories, "already normalized", "https://ex.com/b")
        factories.AnnotationNormalized(
            annotation=existing,
            normalized_quote="already normalized",
            method="identity",
        )
        factories.Annotation(target_uri="https://ex.com/reply", target_selectors=[])
        db_session.flush()

        assert svc.normalize_missing() == 1
        db_session.flush()

        assert missing.normalized.normalized_quote == "plain existing prose"
        assert missing.normalized.method == "identity"
        assert existing.normalized.method == "identity"

    def test_reconcile_missing_commits_recoverable_rows_and_reports_failures(
        self, svc, html_source_extract, factories, db_session
    ):
        failed = self.annotation(factories, "unrecoverable math", "https://ex.com/a")
        failed.created = datetime(2026, 1, 1, tzinfo=UTC)
        recovered = self.annotation(
            factories, "plain existing prose", "https://ex.com/b"
        )
        recovered.created = datetime(2026, 1, 2, tzinfo=UTC)
        db_session.flush()
        html_source_extract.side_effect = [
            MathRecoveryError("source unavailable"),
            "plain existing prose",
        ]

        result = svc.reconcile_missing()
        db_session.flush()

        assert result.normalized == 1
        assert result.failures == [(failed.id, "source unavailable")]
        assert failed.normalized is None
        assert recovered.normalized.method == "identity"

    def test_reconcile_repairs_invalid_existing_normalizations(
        self,
        svc,
        html_source_extract,
        clean_pdf_quote,
        factories,
        db_session,
    ):
        raw_html = self.annotation(
            factories, "the moduli M here", "https://ex.com/math"
        )
        factories.AnnotationNormalized(
            annotation=raw_html,
            normalized_quote="the moduli M here",
            method="raw",
        )
        pdf_identity = self.annotation(
            factories,
            "Let OK have field of fractions K",
            "https://ex.com/paper.pdf",
            page=1,
        )
        factories.AnnotationNormalized(
            annotation=pdf_identity,
            normalized_quote="Let OK have field of fractions K",
            method="identity",
        )
        valid_html_identity = self.annotation(
            factories, "ordinary prose", "https://ex.com/prose"
        )
        factories.AnnotationNormalized(
            annotation=valid_html_identity,
            normalized_quote="ordinary prose",
            method="identity",
        )
        db_session.flush()
        html_source_extract.return_value = r"the moduli $\mathcal M$ here"
        clean_pdf_quote.return_value = r"Let $O_K$ have field of fractions $K$"

        result = svc.reconcile_missing()
        db_session.flush()

        assert result.normalized == 2
        assert result.failures == []
        assert raw_html.normalized.normalized_quote == r"the moduli $\mathcal M$ here"
        assert raw_html.normalized.method == "html"
        assert (
            pdf_identity.normalized.normalized_quote
            == r"Let $O_K$ have field of fractions $K$"
        )
        assert pdf_identity.normalized.method == "ocr"
        assert valid_html_identity.normalized.method == "identity"

    def test_mathless_html_annotation_is_its_own_normalized_quote(
        self, svc, factories, db_session
    ):
        exact = "A higher category is modeled by a quasicategory"
        html = f"<html><body><main><p>{exact}</p></main></body></html>"
        uri = f"data:text/html,{quote(html)}"
        annotation = self.annotation(factories, exact, uri)

        row = svc.normalize(annotation)
        db_session.flush()

        assert row.normalized_quote == exact
        assert row.method == "identity"

    def test_html_annotation_recovers_math_from_the_page_source(
        self, svc, html_source_extract, factories, db_session
    ):
        html_source_extract.return_value = r"the moduli $\mathcal{M}$ here"
        annotation = self.annotation(factories, "the moduli M here", "https://ex.com/p")

        row = svc.normalize(annotation)
        db_session.flush()

        html_source_extract.assert_called_once_with(
            "https://ex.com/p", "the moduli M here", "", ""
        )
        assert row.normalized_quote == r"the moduli $\mathcal{M}$ here"
        assert row.method == "html"
        assert row in db_session

    def test_source_less_html_stores_the_captured_text_as_identity(
        self, svc, html_source_extract, factories, db_session
    ):
        # The extractor could not locate the selection (a client-rendered page, a
        # selection outside <main>, a whitespace mismatch). The client already sent the
        # exact text the reader dragged over, so it is stored verbatim rather than OCR'd.
        html_source_extract.return_value = ""
        exact = "plain prose the extractor could not locate"
        annotation = self.annotation(factories, exact, "https://ex.com/p")

        row = svc.normalize(annotation)
        db_session.flush()

        assert row.normalized_quote == exact
        assert row.method == "identity"

    def test_html_subprocess_failure_propagates_and_adds_no_row(
        self, svc, html_source_extract, factories, db_session
    ):
        html_source_extract.side_effect = MathRecoveryError(
            "html-normalize failed: fetch failed"
        )
        annotation = self.annotation(factories, "the moduli M here", "https://ex.com/p")

        with pytest.raises(MathRecoveryError, match="fetch failed"):
            svc.normalize(annotation)

        assert self.rows(db_session, annotation) == 0

    def test_pdf_annotation_is_ocred(self, svc, clean_pdf_quote, factories, db_session):
        clean_pdf_quote.return_value = r"2K $\sim$ 0"
        annotation = self.annotation(
            factories, "2K ∼ 0", "https://ex.com/paper.pdf", page=3
        )
        annotation.target_selectors[0].update(
            {"prefix": "They satisfy", "suffix": "and continue"}
        )

        row = svc.normalize(annotation)
        db_session.flush()

        clean_pdf_quote.assert_called_once_with(
            mock.ANY,  # Bound PDFMathRecovery instance.
            "https://ex.com/paper.pdf",
            3,
            "2K ∼ 0",
            prefix="They satisfy",
            suffix="and continue",
        )
        assert row.normalized_quote == r"2K $\sim$ 0"
        assert row.method == "ocr"
        assert row in db_session

    def test_every_pdf_annotation_is_ocred_even_if_selected_glyphs_look_like_prose(
        self, svc, clean_pdf_quote, factories, db_session
    ):
        exact = "Let OK be a DVR with field of fractions K and residue field k"
        clean_pdf_quote.return_value = (
            r"Let $O_K$ be a DVR with field of fractions $K$ and residue field $k$"
        )
        annotation = self.annotation(
            factories, exact, "https://ex.com/paper.pdf", page=3
        )

        row = svc.normalize(annotation)
        db_session.flush()

        clean_pdf_quote.assert_called_once_with(
            mock.ANY,  # Bound PDFMathRecovery instance.
            "https://ex.com/paper.pdf",
            3,
            exact,
            prefix="",
            suffix="",
        )
        assert (
            row.normalized_quote
            == r"Let $O_K$ be a DVR with field of fractions $K$ and residue field $k$"
        )
        assert row.method == "ocr"
        assert row in db_session

    def test_pdf_recovery_failure_propagates_and_adds_no_row(
        self, svc, clean_pdf_quote, factories, db_session
    ):
        clean_pdf_quote.side_effect = MathRecoveryError("OCR returned empty output")
        annotation = self.annotation(
            factories, "2K ∼ 0", "https://ex.com/paper.pdf", page=1
        )

        with pytest.raises(MathRecoveryError, match="empty output"):
            svc.normalize(annotation)

        assert self.rows(db_session, annotation) == 0

    def test_a_pdf_whose_url_cannot_be_resolved_raises(
        self, svc, factories, db_session
    ):
        annotation = self.annotation(factories, "2K ∼ 0", "urn:x-pdf:NOSUCHDOC", page=0)

        with pytest.raises(MathRecoveryError, match="resolve a fetchable PDF URL"):
            svc.normalize(annotation)

        assert self.rows(db_session, annotation) == 0

    def test_a_successful_recovery_logs_the_method_and_latency(
        self, svc, html_source_extract, factories, caplog
    ):
        html_source_extract.return_value = r"the moduli $\mathcal{M}$ here"
        annotation = self.annotation(factories, "the moduli M here", "https://ex.com/p")

        with caplog.at_level("INFO", logger="h.services.normalization"):
            svc.normalize(annotation)

        assert any(
            "via html" in r.message and "ms" in r.message for r in caplog.records
        )

    def test_a_failed_recovery_logs_the_reason(
        self, svc, clean_pdf_quote, factories, caplog
    ):
        clean_pdf_quote.side_effect = MathRecoveryError("OCR returned empty output")
        annotation = self.annotation(
            factories, "2K ∼ 0", "https://ex.com/paper.pdf", page=1
        )

        with caplog.at_level("WARNING", logger="h.services.normalization"):  # noqa: SIM117
            with pytest.raises(MathRecoveryError):
                svc.normalize(annotation)

        assert any(
            "failed" in r.message and "OCR returned empty output" in r.message
            for r in caplog.records
        )

    def test_a_quote_less_annotation_gets_no_row(self, svc, factories):
        # A reply carries no selection; there is nothing to recover, so no row (no raise).
        annotation = factories.Annotation(
            target_uri="https://ex.com/p", target_selectors=[]
        )

        assert svc.normalize(annotation) is None

    def annotation(self, factories, quote, uri, page=None):
        selectors = [{"type": "TextQuoteSelector", "exact": quote}]
        if page is not None:
            selectors.append({"type": "PageSelector", "index": page})
        return factories.Annotation(target_uri=uri, target_selectors=selectors)

    def rows(self, db_session, annotation) -> int:
        db_session.flush()
        return (
            db_session.query(AnnotationNormalized)
            .filter_by(annotation_id=annotation.id)
            .count()
        )

    @pytest.fixture
    def svc(self, db_session):
        return NormalizationService(db_session, mathpix_api_key="test-key")

    @pytest.fixture
    def html_source_extract(self, patch):
        return patch("h.services.normalization._html_source_extract")

    @pytest.fixture
    def clean_pdf_quote(self, patch):
        return patch("h.services.pdf_math.PDFMathRecovery.clean_pdf_quote")


class TestHtmlSourceExtractRealBoundary:
    """Exercise the actual Node extractor subprocess -- no wrapper is patched.

    These are the only tests that cross the ``subprocess.run`` boundary: argument
    marshalling, the exit-code protocol (0 + output = recovered, 0 + empty = legitimate
    miss, non-zero = hard failure -> ``MathRecoveryError``), and the real linkedom
    reconstruction against a real local HTTP server.

    What the extractor makes of real pages is proved where a reader meets it, in
    ``tests/functional/api/html_math_annotations_test.py``.
    """

    def test_recovers_math_from_a_real_page_over_real_http(self, page_url):
        result = _html_source_extract(page_url, "let x2 be a square")

        assert result == "let $x^{2}$ be a square"

    def test_mathless_selection_is_returned_unchanged(self, page_url):
        assert _html_source_extract(page_url, "this is prose") == "this is prose"

    def test_a_selection_not_on_the_page_is_a_miss_not_a_failure(self, page_url):
        assert _html_source_extract(page_url, "text not on the page") == ""

    def test_an_unfetchable_page_raises_instead_of_reporting_a_miss(self):
        # Exit-code 1 from the script (fetch failed) must surface as a recovery failure,
        # never be conflated with the empty-output "selection not found" signal.
        with pytest.raises(MathRecoveryError, match="html-normalize failed"):
            _html_source_extract("http://127.0.0.1:1/nowhere.html", "anything")

    def test_dollars_are_money_on_a_page_that_does_not_typeset_them(self, prices_url):
        # A page carrying no MathJax says nothing about `$`, so nothing between two of them
        # is mathematics: a quote about prices comes back as the reader read it.
        exact = "the book costs $5 and the sequel costs $10 today"

        assert _html_source_extract(prices_url, exact) == exact

    def test_dollars_are_math_on_a_page_that_says_they_are(self, mathjax_url):
        # The same characters on a page whose MathJax config declares `$` as an inline
        # delimiter -- which is how Stack Exchange, MathOverflow and most of the
        # mathematical web ship their TeX -- are the author's mathematics.
        recovered = _html_source_extract(mathjax_url, "we set x2+1 and then continue")

        assert recovered == "we set $x^2+1$ and then continue"

    def test_a_dollar_inside_code_is_never_math(self, mathjax_url):
        # Even where `$` is a delimiter, MathJax skips code -- and so must this, or a shell
        # snippet becomes a formula.
        exact = "run cd $HOME && ls $PATH now"

        assert _html_source_extract(mathjax_url, exact) == exact

    @pytest.fixture
    def page_url(self):
        yield from self.serve(
            b"<html><body><main><p>let "
            b'<span class="math inline">\\(x^{2}\\)</span>'
            b" be a square and this is prose.</p></main></body></html>"
        )

    @pytest.fixture
    def prices_url(self):
        yield from self.serve(
            b"<html><body><main><p>the book costs $5 and the sequel "
            b"costs $10 today</p></main></body></html>"
        )

    @pytest.fixture
    def mathjax_url(self):
        yield from self.serve(
            b"<html><head>"
            b'<script>MathJax = {tex: {inlineMath: [["$", "$"]]}};</script>'
            b'<script src="https://cdn.jsdelivr.net/npm/mathjax@3/es5/tex-chtml.js">'
            b"</script></head><body><main>"
            b"<p>we set $x^2+1$ and then continue</p>"
            b"<p>run <code>cd $HOME && ls $PATH</code> now</p>"
            b"</main></body></html>"
        )

    def serve(self, page: bytes):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(page)

            def log_message(self, *_args):
                """Keep test output quiet; assertions cover the behavior."""

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        yield f"http://127.0.0.1:{server.server_address[1]}/page.html"
        server.shutdown()
        thread.join()
        server.server_close()


class TestResolvePdfUrl:
    def test_http_uri_is_returned_directly(self, svc):
        assert svc._resolve_pdf_url("https://ex.com/a.pdf") == "https://ex.com/a.pdf"  # noqa: SLF001

    def test_a_non_pdf_urn_resolves_to_nothing(self, svc):
        assert svc._resolve_pdf_url("urn:x-something:else") is None  # noqa: SLF001

    def test_a_pdf_fingerprint_resolves_to_its_http_sibling(self, svc, factories):
        document = factories.Document()
        factories.DocumentURI(document=document, uri="urn:x-pdf:THEFINGERPRINT")
        factories.DocumentURI(document=document, uri="https://ex.com/source.pdf")

        resolved = svc._resolve_pdf_url("urn:x-pdf:THEFINGERPRINT")  # noqa: SLF001

        assert resolved == "https://ex.com/source.pdf"

    def test_an_unknown_fingerprint_resolves_to_nothing(self, svc):
        assert svc._resolve_pdf_url("urn:x-pdf:NOSUCHDOC") is None  # noqa: SLF001

    @pytest.fixture
    def svc(self, db_session):
        return NormalizationService(db_session, mathpix_api_key="test-key")


class TestFactory:
    def test_it(self):
        request = mock.Mock()
        request.registry.settings = {"mathpix.api_key": "test-key"}

        svc = factory(sentinel.context, request)

        assert isinstance(svc, NormalizationService)
        assert svc._session == request.db  # noqa: SLF001
