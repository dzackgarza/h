"""Recover an annotation's display-ready quote synchronously, at intake.

In the create path -- inside the request transaction -- an annotation's flattened text-layer
quote is turned into a quote with the rendered math recovered and stored in
``annotation_normalized``; every view then reads that stored field (the API joins it), and
the raw capture is used only for anchoring. The annotation row is never touched.

Recovery is routed by document kind. An HTML page carries its mathematics in the source --
arXiv LaTeXML, Pandoc ``<span class="math">``, KaTeX markup, or the delimited TeX a MathJax
page (Stack Exchange, MathOverflow) writes straight into its text -- so the bundled Node
extractor recovers the exact authored TeX (``method='html'``). When the extractor cannot
locate the selection, the client's own captured ``textContent`` is the quote and is stored
verbatim (``method='identity'``); an HTML selection is never OCR'd, because the client
already sent the text and OCR of a render adds nothing. A PDF region carries no text layer,
so it -- and only it -- is OCR'd with Mathpix (``method='ocr'``).

``method`` is never ``raw``: a genuine failure (a page fetch/parse error, or an
unrecoverable PDF region) raises ``MathRecoveryError``, which rolls the create back so no
annotation -- and no raw quote -- is ever persisted.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from sqlalchemy import func, or_, orm, select

from h.models import Annotation, AnnotationNormalized
from h.models.document import DocumentURI
from h.services.pdf_math import (
    MathRecoveryError,
    PDFMathRecovery,
    recovery_timeout,
)

log = logging.getLogger(__name__)

_HTML_NORMALIZE = (
    Path(__file__).resolve().parents[1] / "scripts" / "html-normalize" / "index.mjs"
)


@dataclass(frozen=True)
class ReconciliationResult:
    normalized: int
    failures: list[tuple[str, str]]


@dataclass(frozen=True)
class RecoveryPaths:
    """How this deployment's stored annotations were recovered.

    ``counts`` is the path distribution; ``needs_reconciliation`` is every annotation whose
    stored recovery the current contract would no longer produce -- exactly what
    ``reconcile_missing`` repairs, so the report cannot drift from the repair.
    """

    counts: dict[str, int]
    needs_reconciliation: list[str]

    @property
    def ocr_share(self) -> float:
        """The share of recoveries that took the paid third-party path.

        Source recovery is free and OCR is a call per annotation, so this is the number
        that moves when a page shape stops being recoverable from its own source -- the
        symptom of that regression, before anyone reads any code.
        """
        total = sum(self.counts.values())
        if not total:
            return 0.0
        return self.counts.get("ocr", 0) / total


def _node_path() -> str:
    """Absolute path of the ``node`` executable, or a loud recovery failure.

    Node runs both recovery scripts; a deployment without it cannot normalize anything,
    so its absence is a ``MathRecoveryError`` (rolling the create back), never a silent
    skip.
    """
    node = shutil.which("node")
    if not node:
        msg = "node executable not found; HTML math recovery is unavailable"
        raise MathRecoveryError(msg)
    return node


def _selectors(annotation: Annotation) -> list[dict]:
    """Return the annotation's target selectors as a list (legacy ``Column`` typing)."""
    return cast("list[dict]", annotation.target_selectors or [])


def _page_index(annotation: Annotation) -> int | None:
    """Read the 0-based page from a ``PageSelector``, or ``None`` for a non-PDF annotation.

    This is what routes an annotation to PDF OCR rather than HTML math recovery.
    """
    for selector in _selectors(annotation):
        if isinstance(selector, dict) and selector.get("type") == "PageSelector":
            index = selector.get("index")
            if isinstance(index, int):
                return index
    return None


def _quote_context(annotation: Annotation) -> tuple[str, str]:
    for selector in _selectors(annotation):
        if isinstance(selector, dict) and selector.get("type") == "TextQuoteSelector":
            return (selector.get("prefix", ""), selector.get("suffix", ""))
    return ("", "")


def _html_source_extract(
    uri: str, exact: str, prefix: str = "", suffix: str = ""
) -> str:
    r"""Extract the selection's math from the page's own source via the Node script.

    Returns the reconstructed quote (exact authored TeX in ``$..$`` / ``$$..$$``), or ``""``
    when the page exposes no recoverable math source for the selection -- the signal for the
    caller to fall back to OCR. Raises ``MathRecoveryError`` on a hard failure (page fetch,
    parse, a crashed script, or a timeout).

    ``prefix`` and ``suffix`` are the context the client captured either side of the
    selection. They are what locates a selection made over nothing but a formula, which
    carries no prose of its own to match.
    """
    try:
        result = subprocess.run(  # noqa: S603 - fixed script path, args are data
            [_node_path(), str(_HTML_NORMALIZE), uri, exact, prefix, suffix],
            capture_output=True,
            text=True,
            timeout=recovery_timeout(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        msg = f"html-normalize subprocess failed: {exc}"
        raise MathRecoveryError(msg) from exc
    if result.returncode != 0:
        reason = result.stderr.strip()[:500] or f"exit {result.returncode}"
        msg = f"html-normalize failed: {reason}"
        raise MathRecoveryError(msg)
    return result.stdout.strip()


class NormalizationService:
    def __init__(self, session: orm.Session, *, mathpix_api_key: str) -> None:
        self._session = session
        self._pdf_recovery = PDFMathRecovery(api_key=mathpix_api_key)

    def normalize(self, annotation: Annotation) -> AnnotationNormalized | None:
        """Recover ``annotation``'s display quote and add its normalized row to the session.

        Returns the row, or ``None`` for a quote-less annotation (a reply): there is nothing
        to recover, so no row is created. For a quote-bearing annotation the recovery is
        synchronous and fail-hard -- any genuine failure raises ``MathRecoveryError`` and no
        row is added, so the caller's transaction rolls back and nothing persists.
        """
        quote = annotation.quote
        if not quote:
            return None

        started = time.perf_counter()
        try:
            recovered, method = self._recover(annotation, quote)
        except MathRecoveryError as exc:
            # The outcome of every recovery is logged for observability; a failure is the
            # loud half of that (it also rolls the create back, so nothing persists).
            log.warning(
                "math normalization failed for annotation %s after %.0fms: %s",
                annotation.id,
                (time.perf_counter() - started) * 1000,
                exc,
            )
            raise

        latency_ms = (time.perf_counter() - started) * 1000
        log.info(
            "normalized annotation %s via %s in %.0fms",
            annotation.id,
            method,
            latency_ms,
        )
        row = AnnotationNormalized(
            annotation=annotation, normalized_quote=recovered, method=method
        )
        self._session.add(row)
        return row

    def normalize_missing(self, limit: int | None = None) -> int:
        """Normalize existing quote-bearing annotations that have no normalized row.

        This is the reconciliation path for annotations created before synchronous
        normalization moved into ``h``. A recovery failure is not downgraded or skipped: it
        aborts the caller's transaction with the same ``MathRecoveryError`` as a new create.
        """
        normalized = 0
        for annotation in self._missing_annotations(limit):
            if self.normalize(annotation) is not None:
                normalized += 1
        return normalized

    def reconcile_missing(self, limit: int | None = None) -> ReconciliationResult:
        """Normalize missing rows, and repair rows produced by invalid old methods."""
        normalized = 0
        failures = []
        for annotation in self._reconciliation_candidates(limit):
            try:
                with self._session.begin_nested():
                    row = self._reconcile(annotation)
            except MathRecoveryError as exc:
                failures.append((annotation.id, str(exc)))
            else:
                if row is not None:
                    normalized += 1
        return ReconciliationResult(normalized=normalized, failures=failures)

    def recovery_paths(self) -> RecoveryPaths:
        """Report how stored annotations were recovered, and which need repairing."""
        rows = self._session.execute(
            select(
                AnnotationNormalized.method, func.count(AnnotationNormalized.id)
            ).group_by(AnnotationNormalized.method)
        ).all()
        counts: dict[str, int] = {str(method): int(count) for method, count in rows}
        # The repair path streams its candidates because it can walk the whole table and
        # mutate as it goes. A report only reads, and holding a streamed cursor open over
        # that scan deadlocks against concurrent writers, so it takes the same rows in one
        # go -- through the same statement and the same skip, so the two cannot drift.
        needing = [
            annotation.id
            for annotation in self._session.scalars(self._reconciliation_statement())
            if not self._is_valid_identity(annotation)
        ]
        return RecoveryPaths(counts=counts, needs_reconciliation=needing)

    def _reconcile(self, annotation: Annotation) -> AnnotationNormalized | None:
        if annotation.normalized is None:
            return self.normalize(annotation)

        quote = annotation.quote
        if not quote:
            return None
        recovered, method = self._recover(annotation, quote)
        annotation.normalized.normalized_quote = recovered
        annotation.normalized.method = method
        return annotation.normalized

    @staticmethod
    def _reconciliation_statement():
        """Annotations whose stored recovery this version would not produce.

        Either no normalized row at all, or one carrying a method the current recovery
        never writes. `identity` is listed because it is invalid for a PDF, which
        `_is_valid_identity` then decides per row -- it cannot be expressed here.
        """
        return (
            select(Annotation)
            .outerjoin(AnnotationNormalized)
            # The caller reads `annotation.normalized` for every row it gets back; without
            # this that is one query per row, which on a whole-table walk is both slow and
            # a long window for a concurrent writer to collide with.
            .options(orm.contains_eager(Annotation.normalized))
            .where(
                or_(
                    AnnotationNormalized.id.is_(None),
                    AnnotationNormalized.method.in_(("raw", "identity")),
                )
            )
            .order_by(Annotation.created)
        )

    @staticmethod
    def _is_valid_identity(annotation: Annotation) -> bool:
        """Whether this row's `identity` is the recovery the current version would produce.

        `identity` is what an HTML selection with no mathematics recovers to, and is
        invalid for a PDF region, which always goes through OCR.
        """
        normalized = annotation.normalized
        return (
            normalized is not None
            and normalized.method == "identity"
            and _page_index(annotation) is None
        )

    def _reconciliation_candidates(self, limit: int | None):
        statement = self._reconciliation_statement()
        count = 0
        # Stream in batches: the candidate set (every annotation without a valid row) can
        # exceed memory if fetched eagerly, and a SQL LIMIT cannot be used because the
        # identity-method skip below filters after the query.
        for annotation in self._session.scalars(
            statement.execution_options(yield_per=100)
        ):
            if self._is_valid_identity(annotation):
                continue
            yield annotation
            count += 1
            if limit is not None and count >= limit:
                return

    def _missing_annotations(self, limit: int | None):
        statement = (
            select(Annotation)
            .outerjoin(AnnotationNormalized)
            .where(AnnotationNormalized.id.is_(None))
            .order_by(Annotation.created)
        )
        if limit is not None:
            statement = statement.limit(limit)
        return self._session.scalars(statement)

    def _recover(self, annotation: Annotation, quote: str) -> tuple[str, str]:
        """Recover ``(normalized_quote, method)`` for a quote-bearing annotation, or raise."""
        uri = annotation.target_uri or ""
        page = _page_index(annotation)
        if page is not None:  # PDF annotation
            return (self._recover_pdf(annotation, uri, page, quote), "ocr")
        prefix, suffix = _quote_context(annotation)
        return self._recover_html(uri, quote, prefix, suffix)

    def _recover_pdf(
        self, annotation: Annotation, uri: str, page: int, quote: str
    ) -> str:
        """OCR a PDF region into LaTeX, or raise if the PDF URL can't be resolved."""
        url = self._resolve_pdf_url(uri)
        if not url:
            msg = f"could not resolve a fetchable PDF URL for {uri!r}"
            raise MathRecoveryError(msg)
        prefix, suffix = _quote_context(annotation)
        return self._pdf_recovery.clean_pdf_quote(
            url,
            page,
            quote,
            prefix=prefix,
            suffix=suffix,
        )

    def _recover_html(
        self, uri: str, quote: str, prefix: str = "", suffix: str = ""
    ) -> tuple[str, str]:
        """Reconstruct HTML math from the page source, or keep the captured text as-is.

        HTML mathematics lives in the page source -- MathJax delimiters, KaTeX/MathML
        markup, LaTeXML ``alttext`` -- so the extractor recovers the authored TeX when it
        can locate the selection. When it cannot (a client-rendered page whose fetched
        source differs from what the reader saw, a selection outside ``<main>``, or a
        whitespace mismatch), the client already sent the exact ``textContent`` the reader
        dragged over: that captured text *is* the quote, so it is stored verbatim
        (``identity``). A source-less HTML selection is never OCR'd -- the client's own
        capture is the ground truth, and OCR of a raster render is only how a PDF region,
        which carries no text layer, is recovered.
        """
        if not uri:
            # Guard before spawning the extractor: with no page URI there is nothing to
            # fetch, so failing here beats a doomed extractor launch.
            msg = "annotation has no target URI to recover HTML math from"
            raise MathRecoveryError(msg)
        source = _html_source_extract(uri, quote, prefix, suffix)
        if source:
            if source == quote:
                return (quote, "identity")
            return (source, "html")
        return (quote, "identity")

    def _resolve_pdf_url(self, uri: str) -> str | None:
        """Resolve a PDF annotation's document to a fetchable http(s) URL, or ``None``.

        An http URI is itself fetchable; a ``urn:x-pdf:`` fingerprint (what a locally-opened
        PDF anchors to) is resolved to a sibling http URL via the ``document_uri`` table -- a
        PDF downloaded from the web keeps its source URL alongside the fingerprint.
        """
        if uri.startswith(("http://", "https://")):
            return uri
        if not uri.startswith("urn:x-pdf:"):
            return None
        sibling = orm.aliased(DocumentURI)
        return self._session.scalars(
            select(sibling._uri)  # noqa: SLF001 - the ORM-mapped uri column
            .join(DocumentURI, DocumentURI.document_id == sibling.document_id)
            .where(DocumentURI._uri == uri, sibling._uri.like("http%"))  # noqa: SLF001
            .limit(1)
        ).first()


def factory(_context, request) -> NormalizationService:
    return NormalizationService(
        request.db, mathpix_api_key=request.registry.settings["mathpix.api_key"]
    )
