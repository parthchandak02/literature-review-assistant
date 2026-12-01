"""Tiered full-text retrieval for systematic review papers."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlparse, urlunparse

import aiohttp

from src.config.env_context import get_env
from src.search.pdf_parse import is_html_bytes, is_pdf_bytes, parse_pdf_bytes_async
from src.utils.ssl_context import tcp_connector_with_certifi

logger = logging.getLogger(__name__)


def _get_tier_timeout() -> int:
    """Read pdf_tier_timeout_seconds from settings.yaml; fall back to 20."""
    try:
        from src.config.loader import load_configs

        _, s = load_configs(settings_path="config/settings.yaml")
        return s.extraction.pdf_tier_timeout_seconds
    except Exception:
        return 20


# ---------------------------------------------------------------------------
# Constants for the full-text retrieval tiers
# ---------------------------------------------------------------------------
_SD_BASE = "https://api.elsevier.com/content/article/doi"
_UNPAYWALL_BASE = "https://api.unpaywall.org/v2"
_PMC_FETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
_PMC_SEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
_CORE_SEARCH_URL = "https://api.core.ac.uk/v3/search/outputs"
_CORE_OUTPUT_URL = "https://api.core.ac.uk/v3/outputs"
_EUROPEPMC_SEARCH_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
_EUROPEPMC_FULLTEXT_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/articles"
_EUROPEPMC_PDF_RENDER_URL = "https://europepmc.org/articles/{pmcid}?pdf=render"
_PMC_OA_URL = "https://www.ncbi.nlm.nih.gov/pmc/utils/oa/oa.fcgi"
_S2_PAPER_URL = "https://api.semanticscholar.org/graph/v1/paper/DOI:"
_ARXIV_PDF_BASE = "https://arxiv.org/pdf"
_BIORXIV_PDF_BASE = "https://www.biorxiv.org/content"
_MEDRXIV_PDF_BASE = "https://www.medrxiv.org/content"
_OPENALEX_WORKS_URL = "https://api.openalex.org/works"
_OPENALEX_CONTENT_BASE = "https://content.openalex.org/works"
_CROSSREF_WORKS_URL = "https://api.crossref.org/works"
_FT_TIMEOUT = _get_tier_timeout()
_EPMC_PDF_TIMEOUT = max(_FT_TIMEOUT, 90)
_DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.IGNORECASE)
_PUBMED_PMID_RE = re.compile(r"/(\d{5,9})(?:/|$)")
_IEEE_DOCUMENT_RE = re.compile(r"/document/(\d+)(?:/|$)")
_TRANSIENT_HTTP_STATUSES = {408, 425, 429, 500, 502, 503, 504}
_AUTH_OR_BOT_BLOCKED_STATUSES = {401, 403, 418, 429}


# ScienceDirect returns non-OA papers as <500 chars -- treat as miss.
_SD_MIN_CHARS = 500
# Maximum chars returned from a landing-page HTML resolution.
_LP_MAX_CHARS = 32_000


async def _parse_pdf_body(body: bytes, *, max_chars: int = _LP_MAX_CHARS) -> str:
    """Parse PDF bytes off the event loop via bounded thread pool."""
    return await parse_pdf_bytes_async(body, max_chars=max_chars)


# Elsevier/ScienceDirect DOI prefixes. Article API only works for these;
# non-Elsevier DOIs return 403/404. Skip to preserve API quota.
_ELSEVIER_PREFIXES = frozenset(
    {
        "10.1016",
        "10.1006",
        "10.1067",
        "10.1053",
        "10.1054",
        "10.1078",
        "10.4065",
        "10.1383",
        "10.1580",
        "10.1197",
        "10.1240",
        "10.1205",
        "10.3182",
        "10.3921",
        "10.1157",
        "10.1602",
        "10.2353",
        "10.1529",
        "10.3816",
        "10.1367",
    }
)


def _is_elsevier_doi(doi: str) -> bool:
    """True if DOI is likely Elsevier/ScienceDirect (Article API will work)."""
    if not doi:
        return False
    s = doi.strip().lower()
    if "doi.org/" in s:
        s = s.split("doi.org/")[-1]
    if "/" not in s:
        return False
    prefix = s.split("/")[0]
    return prefix in _ELSEVIER_PREFIXES


@dataclass
class FullTextResult:
    """Result from a full-text retrieval attempt."""

    text: str
    source: str  # "sciencedirect" | "unpaywall_text" | "pmc" | "abstract"
    pdf_bytes: bytes | None = None  # set only when Unpaywall returns a PDF


# ---------------------------------------------------------------------------
# Tier 1: ScienceDirect Article Retrieval API
# ---------------------------------------------------------------------------


def _append_diag(diagnostics: list[str] | None, tier: str, msg: str) -> None:
    """Append diagnostic message when diagnostics list is provided."""
    if diagnostics is not None:
        diagnostics.append(f"{tier}: {msg}")


async def _fetch_sciencedirect_pdf(
    doi: str,
    api_key: str,
    insttoken: str | None = None,
    ams_redirect: bool = True,
    diagnostics: list[str] | None = None,
) -> FullTextResult | None:
    """Fetch PDF from Article (Full Text) Retrieval API.

    Per Elsevier docs: request Accept: application/pdf. For subscribed content
    may need X-ELS-Insttoken. Use amsRedirect=true to get author-manuscript
    when not entitled to full PDF.
    Handles 303/307 redirects to the actual PDF URL.
    """
    if not doi or not api_key:
        return None
    url = f"{_SD_BASE}/{doi}"
    params = {"amsRedirect": "true"} if ams_redirect else {}
    headers = {
        "X-ELS-APIKey": api_key,
        "Accept": "application/pdf",
    }
    if insttoken:
        headers["X-ELS-Insttoken"] = insttoken
    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.get(
                url,
                params=params,
                timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
                allow_redirects=True,
            ) as resp:
                if resp.status in (303, 307):
                    redirect_url = resp.headers.get("Location")
                    if redirect_url and redirect_url.startswith("http"):
                        async with session.get(
                            redirect_url,
                            timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
                        ) as r2:
                            if r2.status == 200:
                                body = await r2.read()
                                if is_pdf_bytes(body):
                                    return FullTextResult(
                                        text="",
                                        source="sciencedirect_pdf",
                                        pdf_bytes=body,
                                    )
                    _append_diag(diagnostics, "ScienceDirect PDF", "redirect followed but no PDF")
                    return None
                if resp.status != 200:
                    _append_diag(diagnostics, "ScienceDirect PDF", f"HTTP {resp.status}")
                    logger.debug("ScienceDirect PDF: HTTP %d for doi=%s", resp.status, doi)
                    return None
                body = await resp.read()
        if is_pdf_bytes(body):
            return FullTextResult(text="", source="sciencedirect_pdf", pdf_bytes=body)
        if is_html_bytes(body):
            _append_diag(diagnostics, "ScienceDirect PDF", "HTML response (not PDF)")
        else:
            _append_diag(diagnostics, "ScienceDirect PDF", "response too small or not PDF")
        return None
    except Exception as exc:
        _append_diag(diagnostics, "ScienceDirect PDF", str(exc))
        logger.debug("ScienceDirect PDF fetch error for doi=%s: %s", doi, exc)
        return None


async def _fetch_sciencedirect(
    doi: str, api_key: str, insttoken: str | None = None, diagnostics: list[str] | None = None
) -> FullTextResult | None:
    """Fetch full text from ScienceDirect using the Article (Full Text) Retrieval API.

    Workflow per Elsevier docs: try PDF first (Accept: application/pdf), then
    fall back to JSON originalText. PDF may work for OA or with insttoken;
    amsRedirect=true requests author-manuscript when not entitled to full PDF.
    """
    if not doi or not api_key:
        return None

    # Try PDF first (API key only; insttoken if available)
    result = await _fetch_sciencedirect_pdf(doi, api_key, insttoken, ams_redirect=True, diagnostics=diagnostics)
    if result:
        return result

    # Fall back to JSON originalText (Elsevier OA papers)
    url = f"{_SD_BASE}/{doi}"
    headers = {"X-ELS-APIKey": api_key, "Accept": "application/json"}
    if insttoken:
        headers["X-ELS-Insttoken"] = insttoken
    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT)) as resp:
                if resp.status != 200:
                    _append_diag(diagnostics, "ScienceDirect JSON", f"HTTP {resp.status}")
                    logger.debug("ScienceDirect: HTTP %d for doi=%s", resp.status, doi)
                    return None
                payload = await resp.json(content_type=None)
        orig = payload.get("full-text-retrieval-response", {}).get("originalText", "")
        if isinstance(orig, str) and len(orig) >= _SD_MIN_CHARS:
            pmc_pdf = await _fetch_pmc_pdf_by_doi(doi, diagnostics=diagnostics)
            if pmc_pdf:
                return pmc_pdf
            return FullTextResult(text=orig, source="sciencedirect")
        _append_diag(diagnostics, "ScienceDirect JSON", f"originalText < {_SD_MIN_CHARS} chars")
        return None
    except Exception as exc:
        _append_diag(diagnostics, "ScienceDirect JSON", str(exc))
        logger.debug("ScienceDirect fetch error for doi=%s: %s", doi, exc)
        return None


# ---------------------------------------------------------------------------
# Tier 2: Unpaywall open-access PDF
# ---------------------------------------------------------------------------


async def _fetch_unpaywall(doi: str, diagnostics: list[str] | None = None) -> FullTextResult | None:
    """Fetch open-access PDF bytes via Unpaywall.

    Returns None when: DOI missing, no OA PDF found, or network error.
    The pdf_bytes field is populated; callers pass it to extract_tables_from_pdf.
    """
    if not doi:
        return None
    bare_doi = _normalize_doi(doi)
    if not bare_doi:
        return None
    _uw_email = (
        (get_env("CROSSREF_EMAIL") or "").strip() or (get_env("PUBMED_EMAIL") or "").strip() or "litreview@app.local"
    )
    meta_url = f"{_UNPAYWALL_BASE}/{bare_doi}?email={_uw_email}"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(meta_url, timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT)) as resp:
                if resp.status != 200:
                    _append_diag(diagnostics, "Unpaywall", f"HTTP {resp.status}")
                    return None
                meta = await resp.json(content_type=None)

            # Collect candidate PDF URLs: best first, then oa_locations (some hosts less strict)
            candidates: list[str] = []
            best = meta.get("best_oa_location") or {}
            for key in ("url_for_pdf", "url"):
                u = best.get(key) or ""
                if u.startswith("http") and u not in candidates:
                    candidates.append(u)
            for loc in meta.get("oa_locations", []):
                for key in ("url_for_pdf", "url"):
                    u = loc.get(key) or ""
                    if u.startswith("http") and u not in candidates:
                        candidates.append(u)
            if not candidates:
                _append_diag(diagnostics, "Unpaywall", "no OA location")
                return None

            # Browser-like headers reduce 403 from publishers (JAMA, MDPI, etc.) that block scripts
            pdf_headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "application/pdf,*/*",
            }
            last_err = ""
            for pdf_url in candidates:
                try:
                    async with session.get(
                        pdf_url, timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT), headers=pdf_headers
                    ) as presp:
                        if presp.status != 200:
                            last_err = f"PDF fetch HTTP {presp.status}"
                            continue
                        ct = presp.headers.get("Content-Type", "")
                        pdf_bytes = await presp.read()
                        if not pdf_bytes:
                            last_err = "no PDF bytes"
                            continue
                        if is_pdf_bytes(pdf_bytes):
                            return FullTextResult(
                                text="",
                                source="unpaywall_pdf",
                                pdf_bytes=pdf_bytes,
                            )
                        # HTML landing pages are publisher paywalls / article wrappers,
                        # not actual article text.  Skip and let the landing-page
                        # resolver (Tier 6) handle them via citation_pdf_url meta.
                        if "text/html" in ct.lower() or "html" in ct.lower():
                            last_err = "HTML landing page skipped (not article text)"
                            continue
                        # XML / plain-text OA full-text (e.g. PubMed OA XML) is usable.
                        text = pdf_bytes.decode("utf-8", errors="replace")
                        if len(text) >= _SD_MIN_CHARS:
                            return FullTextResult(text=text, source="unpaywall_text")
                        last_err = "text response < 500 chars"
                except Exception as e:
                    last_err = str(e)
            _append_diag(diagnostics, "Unpaywall", last_err or "all locations failed")
            return None
    except Exception as exc:
        _append_diag(diagnostics, "Unpaywall", str(exc))
        logger.debug("Unpaywall fetch error for doi=%s: %s", doi, exc)
        return None


# ---------------------------------------------------------------------------
# Tier 2a: Semantic Scholar (openAccessPdf URL, optional API key)
# ---------------------------------------------------------------------------


async def _fetch_semanticscholar(doi: str, diagnostics: list[str] | None = None) -> FullTextResult | None:
    """Fetch full text from Semantic Scholar openAccessPdf URL.

    Gets PDF URL from S2 API, fetches and returns pdf_bytes for caller to parse.
    """
    if not doi:
        return None
    bare_doi = _normalize_doi(doi)
    if not bare_doi:
        return None
    s2_key = (get_env("SEMANTIC_SCHOLAR_API_KEY") or "").strip()
    headers: dict[str, str] = {}
    if s2_key:
        headers["x-api-key"] = s2_key
    try:
        async with aiohttp.ClientSession() as session:
            url = f"{_S2_PAPER_URL}{quote(bare_doi)}"
            async with session.get(
                url,
                params={"fields": "openAccessPdf"},
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
            ) as resp:
                if resp.status != 200:
                    _append_diag(diagnostics, "SemanticScholar", f"API HTTP {resp.status}")
                    return None
                payload = await resp.json(content_type=None)
            oa = payload.get("openAccessPdf") or {}
            pdf_url = oa.get("url")
            if not pdf_url or not str(pdf_url).startswith("http"):
                _append_diag(diagnostics, "SemanticScholar", "no openAccessPdf URL")
                return None

            pdf_headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "application/pdf,*/*",
            }
            async with session.get(
                pdf_url,
                headers=pdf_headers,
                timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
            ) as presp:
                if presp.status != 200:
                    _append_diag(diagnostics, "SemanticScholar", f"PDF fetch HTTP {presp.status}")
                    return None
                pdf_bytes = await presp.read()
            if not is_pdf_bytes(pdf_bytes):
                _append_diag(diagnostics, "SemanticScholar", "response is not a PDF")
                return None
            return FullTextResult(text="", source="semanticscholar_pdf", pdf_bytes=pdf_bytes)
    except Exception as exc:
        _append_diag(diagnostics, "SemanticScholar", str(exc))
        logger.debug("Semantic Scholar fetch error for doi=%s: %s", doi, exc)
        return None


# ---------------------------------------------------------------------------
# Tier 2b: CORE (institutional repos, ~43M hosted full texts)
# ---------------------------------------------------------------------------


_DOI_PREFIXES = (
    "https://dx.doi.org/",
    "http://dx.doi.org/",
    "https://doi.org/",
    "http://doi.org/",
    "doi:",
)


def _normalize_doi(doi: str) -> str:
    """Return bare DOI (e.g. 10.1016/j.test.2024.01.001) for API queries.

    Strips resolver URLs and a leading ``doi:`` label, matching search
    deduplication so Unpaywall / S2 / CORE / Crossref get a bare token.
    """
    text = (doi or "").strip().lower()
    changed = True
    while text and changed:
        changed = False
        for prefix in _DOI_PREFIXES:
            if text.startswith(prefix):
                text = text[len(prefix) :].strip()
                changed = True
                break
    return text


async def _fetch_core(doi: str, api_key: str, diagnostics: list[str] | None = None) -> FullTextResult | None:
    """Fetch full text from CORE (institutional repos, different coverage than Unpaywall).

    Search by DOI, get output with full_text or download PDF. Requires CORE_API_KEY.
    """
    if not doi or not api_key:
        return None
    bare_doi = _normalize_doi(doi)
    if not bare_doi:
        return None
    try:
        headers = {"Authorization": f"Bearer {api_key}"}
        async with aiohttp.ClientSession() as session:
            # Search by DOI
            async with session.get(
                _CORE_SEARCH_URL,
                params={"q": f'doi:"{bare_doi}"', "limit": 1},
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
            ) as resp:
                if resp.status != 200:
                    _append_diag(diagnostics, "CORE", f"search HTTP {resp.status}")
                    return None
                data = await resp.json(content_type=None)
            results = data.get("results") or []
            if not results:
                _append_diag(diagnostics, "CORE", "no output for DOI")
                return None
            out_id = results[0].get("id")
            if not out_id:
                _append_diag(diagnostics, "CORE", "no output id")
                return None

            # Get output (includes full_text, download_url)
            async with session.get(
                f"{_CORE_OUTPUT_URL}/{out_id}",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
            ) as oresp:
                if oresp.status != 200:
                    _append_diag(diagnostics, "CORE", f"output HTTP {oresp.status}")
                    return None
                output = await oresp.json(content_type=None)

            full_text = output.get("full_text") or output.get("fullText") or ""
            if isinstance(full_text, str) and len(full_text) >= _SD_MIN_CHARS:
                return FullTextResult(text=full_text, source="core")

            # Try PDF download via CORE API if full_text not available
            async with session.get(
                f"{_CORE_OUTPUT_URL}/{out_id}/download",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
            ) as dresp:
                if dresp.status == 200:
                    body = await dresp.read()
                    if is_pdf_bytes(body):
                        return FullTextResult(text="", source="core_pdf", pdf_bytes=body)
            _append_diag(diagnostics, "CORE", "no full text or PDF")
            return None
    except Exception as exc:
        _append_diag(diagnostics, "CORE", str(exc))
        logger.debug("CORE fetch error for doi=%s: %s", doi, exc)
        return None


# ---------------------------------------------------------------------------
# Tier 2c: Europe PMC (OA subset, 6.5M articles, no auth)
# ---------------------------------------------------------------------------


async def _fetch_europepmc(
    doi: str, pmid: str | None = None, diagnostics: list[str] | None = None
) -> FullTextResult | None:
    """Fetch full text from Europe PMC Open Access subset via fullTextXML.

    Resolves DOI/PMID to PMCID via search, then fetches fullTextXML.
    """
    if not doi and not pmid:
        return None
    bare_doi = _normalize_doi(doi) if doi else ""
    query = f"DOI:{bare_doi}" if bare_doi else f"EXT_ID:{pmid}"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                _EUROPEPMC_SEARCH_URL,
                params={"query": query, "format": "json", "resultType": "core", "pageSize": 1},
                timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
            ) as resp:
                if resp.status != 200:
                    _append_diag(diagnostics, "EuropePMC", f"search HTTP {resp.status}")
                    return None
                data = await resp.json(content_type=None)
            hits = data.get("resultList", {}).get("result") or []
            if not hits:
                _append_diag(diagnostics, "EuropePMC", "no result for DOI/PMID")
                return None
            hit = hits[0] if isinstance(hits[0], dict) else {}
            pmcid = hit.get("pmcid") or hit.get("id")
            if not pmcid:
                _append_diag(diagnostics, "EuropePMC", "no pmcid in result")
                return None
            pmcid_str = _normalize_pmcid(str(pmcid))

        pdf_result = await _fetch_europepmc_pdf_render(pmcid_str, diagnostics=diagnostics)
        if pdf_result:
            return pdf_result

        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"{_EUROPEPMC_FULLTEXT_URL}/{pmcid_str}/fullTextXML",
                timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
            ) as ft_resp:
                if ft_resp.status != 200:
                    _append_diag(diagnostics, "EuropePMC", f"fullTextXML HTTP {ft_resp.status}")
                    return None
                xml_bytes = await ft_resp.read()
        xml_text = xml_bytes.decode("utf-8", errors="replace")
        plain = re.sub(r"<[^>]+>", " ", xml_text)
        plain = re.sub(r"\s{2,}", " ", plain).strip()
        if len(plain) >= _SD_MIN_CHARS:
            return FullTextResult(text=plain, source="europepmc")
        _append_diag(diagnostics, "EuropePMC", "parsed text < 500 chars")
        return None
    except Exception as exc:
        _append_diag(diagnostics, "EuropePMC", str(exc))
        logger.debug("Europe PMC fetch error for doi=%s: %s", doi, exc)
        return None


# ---------------------------------------------------------------------------
# Tier 1b: arXiv PDF (for papers from arXiv connector)
# ---------------------------------------------------------------------------


def _extract_arxiv_id(url: str | None) -> str | None:
    """Extract arXiv ID from URL like https://arxiv.org/abs/2401.12345 or .../2401.12345v1."""
    if not url or "arxiv.org" not in url:
        return None
    # Match /abs/XXYY.NNNNN or /abs/XXYY.NNNNNvN
    m = re.search(r"arxiv\.org/abs/([\d]+\.[\d]+(?:v\d+)?)", url, re.IGNORECASE)
    return m.group(1) if m else None


async def _fetch_arxiv(
    url: str | None,
    diagnostics: list[str] | None = None,
) -> FullTextResult | None:
    """Fetch PDF from arXiv when paper URL is an arXiv abs link.

    URL format: https://arxiv.org/abs/2401.12345
    PDF URL: https://arxiv.org/pdf/2401.12345.pdf
    """
    arxiv_id = _extract_arxiv_id(url)
    if not arxiv_id:
        return None
    pdf_url = f"{_ARXIV_PDF_BASE}/{arxiv_id}.pdf"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                pdf_url,
                timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
            ) as resp:
                if resp.status != 200:
                    _append_diag(diagnostics, "arXiv", f"PDF fetch HTTP {resp.status}")
                    return None
                body = await resp.read()
        if not is_pdf_bytes(body):
            _append_diag(diagnostics, "arXiv", "response is not a PDF")
            return None
        # Parse PDF up to the standard full-text budget so downstream screening and extraction see the whole paper
        text = await _parse_pdf_body(body, max_chars=_LP_MAX_CHARS)
        if len(text.strip()) >= _SD_MIN_CHARS:
            return FullTextResult(text=text, source="arxiv_pdf", pdf_bytes=body)
        # Fallback: return PDF bytes only (caller can parse)
        return FullTextResult(text="", source="arxiv_pdf", pdf_bytes=body)
    except Exception as exc:
        _append_diag(diagnostics, "arXiv", str(exc))
        logger.debug("arXiv fetch error for url=%s: %s", url, exc)
        return None


# ---------------------------------------------------------------------------
# Tier 2b: bioRxiv/medRxiv PDF (DOIs 10.1101/...)
# ---------------------------------------------------------------------------


def _is_biorxiv_medrxiv_doi(doi: str | None) -> bool:
    """True if DOI is from bioRxiv or medRxiv (both use 10.1101 prefix)."""
    if not doi:
        return False
    s = doi.strip().lower().split("doi.org/")[-1] if "doi.org/" in doi else doi.strip().lower()
    return s.startswith("10.1101/")


async def _fetch_biorxiv_medrxiv(
    doi: str,
    diagnostics: list[str] | None = None,
) -> FullTextResult | None:
    """Fetch PDF from bioRxiv or medRxiv when DOI starts with 10.1101/.

    Try biorxiv first, then medrxiv. Try v1, v2, v3 for revisions if v1 404s.
    """
    if not _is_biorxiv_medrxiv_doi(doi):
        return None
    bare = _normalize_doi(doi)
    for base in (_BIORXIV_PDF_BASE, _MEDRXIV_PDF_BASE):
        for ver in ("v1", "v2", "v3"):
            pdf_url = f"{base}/{bare}{ver}.full.pdf"
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        pdf_url,
                        timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
                    ) as resp:
                        if resp.status != 200:
                            continue
                        body = await resp.read()
                if not is_pdf_bytes(body):
                    continue
                text = await _parse_pdf_body(body, max_chars=_LP_MAX_CHARS)
                if len(text.strip()) >= _SD_MIN_CHARS:
                    return FullTextResult(
                        text=text,
                        source="biorxiv_medrxiv_pdf",
                        pdf_bytes=body,
                    )
                return FullTextResult(text="", source="biorxiv_medrxiv_pdf", pdf_bytes=body)
            except Exception:
                continue
    _append_diag(diagnostics, "biorxiv_medrxiv", "PDF not found (tried both servers, v1-v3)")
    return None


# ---------------------------------------------------------------------------
# Tier 2c: OpenAlex Content (paid $0.01/file; ~60M OA works)
# ---------------------------------------------------------------------------


async def _fetch_openalex_content(
    doi: str,
    diagnostics: list[str] | None = None,
) -> FullTextResult | None:
    """Fetch PDF from OpenAlex Content API (cached PDFs for OA works).

    Resolves DOI to work via the OpenAlex works API, then:
    1. Tries the content_urls.pdf field (OpenAlex CDN -- requires OPENALEX_API_KEY).
    2. Falls back to open_access.oa_url (direct publisher OA PDF, no key needed).
    Requires OPENALEX_API_KEY to be set for the CDN path.
    """
    api_key = (get_env("OPENALEX_API_KEY") or "").strip()
    if not api_key:
        _append_diag(diagnostics, "OpenAlex", "OPENALEX_API_KEY not set")
        return None
    bare = _normalize_doi(doi)
    if not bare:
        return None
    try:
        # Correct URL format: works/https://doi.org/{doi}  (not works/DOI:{doi})
        work_url = f"{_OPENALEX_WORKS_URL}/https://doi.org/{quote(bare)}"
        async with aiohttp.ClientSession() as session:
            async with session.get(
                work_url,
                params={
                    "mailto": get_env("PUBMED_EMAIL") or get_env("NCBI_EMAIL") or "unknown@example.com",
                    "api_key": api_key,
                },
                timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
            ) as resp:
                if resp.status != 200:
                    _append_diag(diagnostics, "OpenAlex", f"works API HTTP {resp.status}")
                    return None
                data = await resp.json(content_type=None)

        # Build ordered list of PDF URLs to try.
        # 1. OpenAlex CDN (content_urls.pdf) -- authoritative cached copy.
        # 2. open_access.oa_url -- direct OA PDF from publisher/repo.
        pdf_candidates: list[tuple[str, dict[str, str]]] = []
        content_urls = data.get("content_urls") or {}
        cdn_pdf = content_urls.get("pdf") if isinstance(content_urls, dict) else None
        if cdn_pdf and cdn_pdf.startswith("http"):
            pdf_candidates.append((cdn_pdf, {"api_key": api_key}))
        oa_url = (data.get("open_access") or {}).get("oa_url") or ""
        if oa_url and oa_url.startswith("http") and oa_url not in (cdn_pdf or ""):
            pdf_candidates.append((oa_url, {}))

        if not pdf_candidates:
            _append_diag(diagnostics, "OpenAlex", "no content_urls.pdf or oa_url")
            return None

        for pdf_url, extra_params in pdf_candidates:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        pdf_url,
                        params=extra_params if extra_params else None,
                        headers={
                            "User-Agent": (
                                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                            ),
                            "Accept": "application/pdf,*/*",
                        },
                        timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
                        allow_redirects=True,
                    ) as resp:
                        if resp.status != 200:
                            _append_diag(diagnostics, "OpenAlex", f"PDF HTTP {resp.status} for {pdf_url[:50]}")
                            continue
                        body = await resp.read()
                if not is_pdf_bytes(body):
                    continue
                text = await _parse_pdf_body(body, max_chars=_LP_MAX_CHARS)
                if len(text.strip()) >= _SD_MIN_CHARS:
                    logger.info("OpenAlex Content: PDF fetched from %s", pdf_url[:70])
                    return FullTextResult(text=text, source="openalex_content", pdf_bytes=body)
                return FullTextResult(text="", source="openalex_content", pdf_bytes=body)
            except Exception as _exc:
                _append_diag(diagnostics, "OpenAlex", f"fetch error: {_exc!s:.60}")
                continue
        return None
    except Exception as exc:
        _append_diag(diagnostics, "OpenAlex", str(exc))
        logger.debug("OpenAlex Content fetch error for doi=%s: %s", doi, exc)
        return None


# ---------------------------------------------------------------------------
# Tier 4: PubMed Central full text
# ---------------------------------------------------------------------------

_EPMC_PDF_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/pdf,*/*",
}


def _normalize_pmcid(pmcid: str | None) -> str:
    s = str(pmcid or "").strip()
    if not s:
        return ""
    return s if s.upper().startswith("PMC") else f"PMC{s}"


async def _resolve_pmcid(
    session: aiohttp.ClientSession,
    doi: str,
    pmid: str | None = None,
    diagnostics: list[str] | None = None,
) -> str | None:
    """Resolve DOI or PMID to PMCID via NCBI esearch."""
    if not doi and not pmid:
        return None
    search_params = {
        "db": "pmc",
        "term": f"{doi}[DOI]" if doi else f"{pmid}[PMID]",
        "retmode": "json",
        "retmax": "1",
    }
    async with session.get(
        _PMC_SEARCH_URL,
        params=search_params,
        timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
    ) as resp:
        if resp.status != 200:
            _append_diag(diagnostics, "PMC", f"esearch HTTP {resp.status}")
            return None
        data = await resp.json(content_type=None)
    ids = data.get("esearchresult", {}).get("idlist", [])
    if not ids:
        _append_diag(diagnostics, "PMC", "no PMCID for DOI")
        return None
    return _normalize_pmcid(str(ids[0]))


async def _fetch_europepmc_pdf_render(
    pmcid: str,
    diagnostics: list[str] | None = None,
) -> FullTextResult | None:
    """Fetch open-access PMC PDF via Europe PMC render endpoint."""
    pmcid_norm = _normalize_pmcid(pmcid)
    if not pmcid_norm:
        return None
    pdf_url = _EUROPEPMC_PDF_RENDER_URL.format(pmcid=pmcid_norm)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                pdf_url,
                headers=_EPMC_PDF_HEADERS,
                timeout=aiohttp.ClientTimeout(total=_EPMC_PDF_TIMEOUT),
                allow_redirects=True,
            ) as resp:
                if resp.status != 200:
                    _append_diag(diagnostics, "EuropePMC PDF", f"HTTP {resp.status}")
                    return None
                body = await resp.read()
        if not is_pdf_bytes(body):
            _append_diag(
                diagnostics,
                "EuropePMC PDF",
                "response is not a PDF" if not is_html_bytes(body) else "HTML response",
            )
            return None
        text = await _parse_pdf_body(body, max_chars=_LP_MAX_CHARS)
        logger.info("EuropePMC: PDF retrieved for %s", pmcid_norm)
        return FullTextResult(text=text, pdf_bytes=body, source="europepmc_pdf")
    except Exception as exc:
        _append_diag(diagnostics, "EuropePMC PDF", str(exc))
        logger.debug("EuropePMC PDF fetch error for %s: %s", pmcid, exc)
        return None


async def _fetch_pmc_pdf_by_doi(
    doi: str,
    pmid: str | None = None,
    diagnostics: list[str] | None = None,
) -> FullTextResult | None:
    """Resolve PMCID and return PDF only (no XML text fallback)."""
    if not doi and not pmid:
        return None
    bare_doi = _normalize_doi(doi) if doi else ""
    try:
        async with aiohttp.ClientSession() as session:
            pmcid = await _resolve_pmcid(session, bare_doi, pmid, diagnostics=diagnostics)
        if not pmcid:
            return None
        return await _fetch_europepmc_pdf_render(pmcid, diagnostics=diagnostics)
    except Exception as exc:
        _append_diag(diagnostics, "PMC PDF", str(exc))
        return None


async def _fetch_pmc(doi: str, pmid: str | None = None, diagnostics: list[str] | None = None) -> FullTextResult | None:
    """Fetch full text from PubMed Central via NCBI E-utilities.

    Strategy:
      1. Resolve DOI/PMID -> PMCID via esearch.
      2. Try Europe PMC PDF render (reliable OA PDF for most PMC records).
      3. Try legacy NCBI PMC /pdf/ URL (often returns HTML for bots).
      4. Fallback: fetch XML via efetch and strip tags (text-only, no pdf_bytes).
    Returns None when: no PMC record, parse error, or network error.
    """
    if not doi and not pmid:
        return None
    bare_doi = _normalize_doi(doi) if doi else ""
    pmcid: str | None = None
    try:
        async with aiohttp.ClientSession() as session:
            pmcid = await _resolve_pmcid(session, bare_doi, pmid, diagnostics=diagnostics)
            if not pmcid:
                return None

            render_result = await _fetch_europepmc_pdf_render(pmcid, diagnostics=diagnostics)
            if render_result:
                return render_result

            # Legacy NCBI PMC PDF URL (kept as secondary attempt).
            pdf_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/pdf/"
            try:
                async with session.get(
                    pdf_url,
                    headers=_EPMC_PDF_HEADERS,
                    timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
                    allow_redirects=True,
                ) as presp:
                    if presp.status == 200:
                        pbody = await presp.read()
                        if is_pdf_bytes(pbody):
                            text = await _parse_pdf_body(pbody, max_chars=_LP_MAX_CHARS)
                            logger.info("PMC: PDF retrieved for %s", pmcid)
                            return FullTextResult(text=text, pdf_bytes=pbody, source="pmc_pdf")
            except Exception as pdf_exc:
                logger.debug("PMC PDF attempt failed for %s: %s", pmcid, pdf_exc)

            # Fallback: fetch full text XML (text-only, no pdf_bytes)
            fetch_params = {
                "db": "pmc",
                "id": pmcid.removeprefix("PMC"),
                "rettype": "xml",
                "retmode": "xml",
            }
            async with session.get(
                _PMC_FETCH_URL,
                params=fetch_params,
                timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
            ) as fresp:
                if fresp.status != 200:
                    _append_diag(diagnostics, "PMC", f"efetch HTTP {fresp.status}")
                    return None
                xml_bytes = await fresp.read()

        xml_text = xml_bytes.decode("utf-8", errors="replace")
        # Strip XML tags -- good enough for LLM consumption
        plain = re.sub(r"<[^>]+>", " ", xml_text)
        plain = re.sub(r"\s{2,}", " ", plain).strip()
        if len(plain) >= _SD_MIN_CHARS:
            return FullTextResult(text=plain, source="pmc")
        _append_diag(diagnostics, "PMC", "parsed text < 500 chars")
        return None
    except Exception as exc:
        _append_diag(diagnostics, "PMC", str(exc))
        logger.debug("PMC fetch error for doi=%s pmid=%s: %s", doi, pmid, exc)
        return None


# ---------------------------------------------------------------------------
# Tier 5: Crossref link discovery (fallback; many links paywalled)
# ---------------------------------------------------------------------------


async def _fetch_crossref_links(
    doi: str,
    diagnostics: list[str] | None = None,
) -> FullTextResult | None:
    """Try PDF URLs from Crossref works API link array.

    Prefer content-type: application/pdf and intended-application: text-mining.
    Many links are paywalled; worth trying as last-resort fallback.
    """
    if not doi:
        return None
    bare = _normalize_doi(doi)
    if not bare:
        return None
    try:
        url = f"{_CROSSREF_WORKS_URL}/{quote(bare)}"
        email = get_env("CROSSREF_EMAIL") or get_env("PUBMED_EMAIL") or "unknown@example.com"
        async with aiohttp.ClientSession() as session:
            async with session.get(
                url,
                params={"mailto": email},
                timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
            ) as resp:
                if resp.status != 200:
                    _append_diag(diagnostics, "Crossref", f"works API HTTP {resp.status}")
                    return None
                data = await resp.json(content_type=None)
        message = data.get("message", {})
        links = message.get("link", [])
        pdf_urls: list[tuple[str, int]] = []  # (url, priority: 0=pdf+text-mining, 1=pdf only)
        for link in links:
            ct = (link.get("content-type") or "").lower()
            app = (link.get("intended-application") or "").lower()
            u = link.get("URL", "").strip()
            if not u or "application/pdf" not in ct:
                continue
            priority = 0 if "text-mining" in app else 1
            pdf_urls.append((u, priority))
        pdf_urls.sort(key=lambda x: x[1])
        for pdf_url, _ in pdf_urls:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        pdf_url,
                        timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
                    ) as resp:
                        if resp.status != 200:
                            continue
                        body = await resp.read()
                if not is_pdf_bytes(body):
                    continue
                text = await _parse_pdf_body(body, max_chars=_LP_MAX_CHARS)
                if len(text.strip()) >= _SD_MIN_CHARS:
                    return FullTextResult(text=text, source="crossref_link", pdf_bytes=body)
                return FullTextResult(text="", source="crossref_link", pdf_bytes=body)
            except Exception:
                continue
        _append_diag(diagnostics, "Crossref", "no PDF link or all fetches failed")
        return None
    except Exception as exc:
        _append_diag(diagnostics, "Crossref", str(exc))
        logger.debug("Crossref links fetch error for doi=%s: %s", doi, exc)
        return None


@dataclass(frozen=True)
class _DomainPolicy:
    mode: str
    max_attempts: int
    retry_statuses: frozenset[int]


_DEFAULT_POLICY = _DomainPolicy(
    mode="direct_pdf_allowed",
    max_attempts=3,
    retry_statuses=frozenset(_TRANSIENT_HTTP_STATUSES),
)
_DOMAIN_POLICIES: dict[str, _DomainPolicy] = {
    # Common bot-protected hosts where repeated direct retries are usually futile.
    "bmj.com": _DomainPolicy(mode="likely_bot_blocked", max_attempts=1, retry_statuses=frozenset()),
    "mdpi.com": _DomainPolicy(mode="likely_bot_blocked", max_attempts=1, retry_statuses=frozenset()),
    "ieeexplore.ieee.org": _DomainPolicy(mode="likely_bot_blocked", max_attempts=1, retry_statuses=frozenset()),
    # Prefer metadata extraction over direct PDF assumptions.
    "sciencedirect.com": _DomainPolicy(mode="landing_required", max_attempts=1, retry_statuses=frozenset()),
}


def _domain_policy_for_url(url: str | None) -> _DomainPolicy:
    if not url:
        return _DEFAULT_POLICY
    host = urlparse(url).netloc.lower()
    for suffix, policy in _DOMAIN_POLICIES.items():
        if host.endswith(suffix):
            return policy
    return _DEFAULT_POLICY


def _host_without_www(netloc: str) -> str:
    """Drop a leading www. label. Do not use str.lstrip, which treats the argument as a character set."""
    host = netloc.lower()
    if host.startswith("www."):
        return host[4:]
    return host


def _url_match_tokens(url: str | None) -> set[str]:
    """Generate normalized URL tokens for matching metadata/link variants."""
    if not url:
        return set()
    p = urlparse(url.strip())
    host = _host_without_www(p.netloc)
    path = p.path.lower()
    base = f"{host}{path.rstrip('/')}" if path else host
    tokens = {base}
    if path and path.endswith("/"):
        tokens.add(f"{host}{path[:-1]}")
    if p.query:
        params = parse_qsl(p.query, keep_blank_values=True)
        if params:
            normalized_q = urlencode(sorted(params))
            tokens.add(f"{base}?{normalized_q}")
    return {t for t in tokens if t}


def _status_from_diag(diagnostics: list[str] | None, tier: str) -> int | None:
    """Return latest HTTP status captured for a given tier diagnostics prefix."""
    if not diagnostics:
        return None
    prefix = f"{tier}: HTTP "
    for line in reversed(diagnostics):
        if line.startswith(prefix):
            status_txt = line[len(prefix) :].strip().split(" ", 1)[0]
            if status_txt.isdigit():
                return int(status_txt)
    return None


def _extract_doi_from_text(value: str | None) -> str:
    """Extract bare DOI from free text or URL string."""
    if not value:
        return ""
    decoded = value.replace("%2F", "/").replace("%2f", "/")
    m = _DOI_RE.search(decoded)
    if not m:
        return ""
    doi = m.group(0).strip().rstrip(".,);")
    return doi


def _extract_pmid_from_pubmed_url(url: str | None) -> str | None:
    """Extract PMID from pubmed.ncbi.nlm.nih.gov URLs."""
    if not url:
        return None
    parsed = urlparse(url.strip())
    if "pubmed.ncbi.nlm.nih.gov" not in parsed.netloc.lower():
        return None
    match = _PUBMED_PMID_RE.search(parsed.path)
    return match.group(1) if match else None


def _ieee_document_pdf_url(url: str | None) -> str | None:
    """Build IEEE stamp PDF endpoint from document URLs."""
    if not url:
        return None
    parsed = urlparse(url.strip())
    if "ieeexplore.ieee.org" not in parsed.netloc.lower():
        return None
    match = _IEEE_DOCUMENT_RE.search(parsed.path)
    if not match:
        return None
    return f"https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber={match.group(1)}"


def _norm_url_for_match(url: str | None) -> str:
    """Normalize URL for lightweight matching across metadata providers."""
    if not url:
        return ""
    p = urlparse(url.strip())
    host = _host_without_www(p.netloc)
    path = p.path.rstrip("/").lower()
    return f"{host}{path}"


async def _resolve_doi_from_url_crossref(url: str, diagnostics: list[str] | None = None) -> str:
    """Resolve DOI from landing-page URL using Crossref works search."""
    if not url or not url.startswith("http"):
        return ""
    query_tokens = _url_match_tokens(url)
    if not query_tokens:
        return ""
    try:
        email = get_env("CROSSREF_EMAIL") or get_env("PUBMED_EMAIL") or "unknown@example.com"
        async with aiohttp.ClientSession(connector=tcp_connector_with_certifi()) as session:
            # Capture redirect-normalized final URL for better matching against Crossref
            # resource/link records when the user-provided URL is a pre-redirect form.
            try:
                async with session.get(
                    url,
                    headers=_LP_BROWSER_HEADERS,
                    timeout=aiohttp.ClientTimeout(total=8),
                    allow_redirects=True,
                ) as preq:
                    query_tokens.update(_url_match_tokens(str(preq.url)))
            except Exception:
                pass
            async with session.get(
                _CROSSREF_WORKS_URL,
                params={"query.bibliographic": url, "rows": "6", "mailto": email},
                timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
            ) as resp:
                if resp.status != 200:
                    _append_diag(diagnostics, "DOIResolve", f"Crossref HTTP {resp.status}")
                    return ""
                data = await resp.json(content_type=None)
        for item in (data.get("message", {}) or {}).get("items", []):
            doi = _extract_doi_from_text(item.get("DOI"))
            if not doi:
                continue
            resource_url = (((item.get("resource") or {}).get("primary") or {}).get("URL")) or ""
            if _url_match_tokens(resource_url).intersection(query_tokens):
                _append_diag(diagnostics, "DOIResolve", f"Crossref exact URL match -> {doi}")
                return doi
            for link in item.get("link", []):
                if _url_match_tokens(link.get("URL")).intersection(query_tokens):
                    _append_diag(diagnostics, "DOIResolve", f"Crossref link URL match -> {doi}")
                    return doi
        _append_diag(diagnostics, "DOIResolve", "Crossref query returned no URL-matched DOI")
        return ""
    except Exception as exc:
        _append_diag(diagnostics, "DOIResolve", str(exc)[:80])
        return ""


# ---------------------------------------------------------------------------
# Tier 0 helper: direct PDF fetch for known-pattern OA publisher URLs
# ---------------------------------------------------------------------------


async def _fetch_url_direct(
    pdf_url: str,
    referer_url: str | None = None,
    diagnostics: list[str] | None = None,
) -> FullTextResult | None:
    """Fetch a URL that is expected to serve a PDF directly.

    Used for publisher-pattern URLs (MDPI /pdf, Frontiers /pdf, etc.) where we
    already know the exact PDF endpoint without any HTML parsing.  Returns None
    when the response is not a PDF or the fetch fails.
    """
    pdf_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "application/pdf,*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if referer_url and referer_url.startswith("http"):
        pdf_headers["Referer"] = referer_url
    policy = _domain_policy_for_url(pdf_url)
    try:
        async with aiohttp.ClientSession(connector=tcp_connector_with_certifi()) as session:
            body = b""
            for attempt in range(1, policy.max_attempts + 1):
                async with session.get(
                    pdf_url,
                    headers=pdf_headers,
                    timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
                    allow_redirects=True,
                ) as resp:
                    if resp.status != 200:
                        _append_diag(diagnostics, "PublisherDirect", f"HTTP {resp.status} for {pdf_url[:60]}")
                        if resp.status in _AUTH_OR_BOT_BLOCKED_STATUSES:
                            _append_diag(diagnostics, "Policy", f"{policy.mode} blocked at status {resp.status}")
                        if resp.status in policy.retry_statuses and attempt < policy.max_attempts:
                            _retry_after = min(int(resp.headers.get("Retry-After", "3")), 10)
                            await asyncio.sleep(_retry_after)
                            continue
                        return None
                    body = await resp.read()
                    break
        if not is_pdf_bytes(body):
            _append_diag(diagnostics, "PublisherDirect", "not a PDF")
            return None
        text = await _parse_pdf_body(body, max_chars=_LP_MAX_CHARS)
        logger.info("PublisherDirect: PDF fetched from %s", pdf_url[:80])
        return FullTextResult(
            text=text if text else "",
            source="publisher_direct_pdf",
            pdf_bytes=body,
        )
    except Exception as exc:
        _append_diag(diagnostics, "PublisherDirect", str(exc)[:80])
        logger.debug("PublisherDirect fetch error for %s: %s", pdf_url[:60], exc)
        return None


# ---------------------------------------------------------------------------
# Tier 6: Landing-page HTML resolver
# ---------------------------------------------------------------------------

_PDF_HREF_RE = re.compile(
    r"(/pdf|pdfft|\.pdf(?:[?#]|$)|/download|article/download|article/view/[^\"'#]+/pdf)",
    re.IGNORECASE,
)

_JSONLD_SCRIPT_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)

_LP_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


class _PDFLinkParser(HTMLParser):
    """Minimal HTML parser to extract PDF link candidates from scholarly landing pages.

    Checks:
    - <meta name="citation_pdf_url" content="...">
    - <link rel="alternate" type="application/pdf" href="...">
    - <a href="..."> matching .pdf / /pdf / /download / OJS-style patterns
    """

    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.candidates: list[str] = []
        self._seen: set[str] = set()

    def _add(self, href: str | None) -> None:
        if not href:
            return
        resolved = urljoin(self.base_url, href.strip())
        if resolved.startswith("http") and resolved not in self._seen:
            self._seen.add(resolved)
            self.candidates.append(resolved)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        d = dict(attrs)
        if tag == "meta":
            name = (d.get("name") or "").lower()
            if name == "citation_pdf_url":
                self._add(d.get("content"))
        elif tag == "link":
            rel = (d.get("rel") or "").lower()
            type_ = (d.get("type") or "").lower()
            if "alternate" in rel and "application/pdf" in type_:
                self._add(d.get("href"))
        elif tag == "a":
            href = d.get("href") or ""
            if _is_pdf_like_href(href):
                self._add(href)


def _is_pdf_like_href(href: str) -> bool:
    """Return True if an anchor href looks like a direct or near-direct PDF link."""
    if not href or href.startswith("#") or href.startswith("javascript"):
        return False
    return bool(_PDF_HREF_RE.search(href))


def _extract_jsonld_pdf_urls(html_text: str, base_url: str) -> list[str]:
    """Extract PDF content URLs from JSON-LD / schema.org script blocks."""
    results: list[str] = []
    for match in _JSONLD_SCRIPT_RE.finditer(html_text):
        try:
            data = json.loads(match.group(1))
            items: list[object] = data if isinstance(data, list) else [data]
            for item in items:
                if not isinstance(item, dict):
                    continue
                for field in ("contentUrl", "url"):
                    v = item.get(field, "")
                    if isinstance(v, str) and "pdf" in v.lower():
                        resolved = urljoin(base_url, v)
                        if resolved.startswith("http"):
                            results.append(resolved)
                for enc in item.get("encoding", []):
                    if not isinstance(enc, dict):
                        continue
                    ct = (enc.get("encodingFormat") or "").lower()
                    v = enc.get("contentUrl") or enc.get("url") or ""
                    if "pdf" in ct or ("pdf" in v.lower()):
                        resolved = urljoin(base_url, v)
                        if resolved.startswith("http"):
                            results.append(resolved)
        except Exception:
            continue
    return results


def _publisher_direct_pdf_url(url: str) -> str | None:
    """Return a direct PDF URL for known OA publisher URL patterns, or None.

    This is applied to the *post-redirect* final_url (e.g. after doi.org resolves
    to the actual publisher domain), so detection is reliable even when paper.url
    is a doi.org link.  Only covers publishers with stable, predictable PDF URL
    conventions -- all are confirmed open-access.

    Patterns:
      MDPI:            mdpi.com/{j}/{v}/{i}/{n}         -> .../pdf
      Frontiers:       frontiersin.org/articles/{doi}/full  -> .../pdf
                       frontiersin.org/articles/{doi}        -> .../pdf
      BioMed Central:  *.biomedcentral.com/articles/{doi}   -> .../pdf
      SpringerOpen:    *.springeropen.com/articles/{doi}     -> .../pdf
      JMIR:            jmir.org/...                          -> .../PDF
      PLoS:            journals.plos.org/...?id={doi}        -> add type=printable
      PeerJ:           peerj.com/articles/{id}               -> .../pdf
    """
    if not url or not url.startswith("http"):
        return None
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.rstrip("/")

    # MDPI: https://www.mdpi.com/{journal-id}/{vol}/{iss}/{article-num}
    if "mdpi.com" in host and not path.endswith("/pdf"):
        return urlunparse(parsed._replace(path=path + "/pdf", query="", fragment=""))

    # Frontiers: https://www.frontiersin.org/articles/{doi}/full  OR  .../articles/{doi}
    if "frontiersin.org" in host:
        if path.endswith("/full"):
            return urlunparse(parsed._replace(path=path[:-5] + "/pdf", query="", fragment=""))
        if "/articles/" in path and not path.endswith("/pdf"):
            return urlunparse(parsed._replace(path=path + "/pdf", query="", fragment=""))

    # BioMed Central and SpringerOpen: https://xxx.biomedcentral.com/articles/{doi}
    if ("biomedcentral.com" in host or "springeropen.com" in host) and "/articles/" in path:
        if not path.endswith("/pdf"):
            return urlunparse(parsed._replace(path=path + "/pdf", query="", fragment=""))

    # JMIR: https://www.jmir.org/{year}/{n}/e{id}  ->  .../PDF
    if "jmir.org" in host and not path.endswith("/PDF"):
        return urlunparse(parsed._replace(path=path + "/PDF", query="", fragment=""))

    # PLoS: https://journals.plos.org/plosone/article?id={doi}  ->  add type=printable
    if "journals.plos.org" in host and "type=printable" not in parsed.query:
        params = dict(parse_qsl(parsed.query))
        params["type"] = "printable"
        return urlunparse(parsed._replace(query=urlencode(params), fragment=""))

    # PeerJ: https://peerj.com/articles/{id}
    if "peerj.com" in host and "/articles/" in path and not path.endswith(".pdf"):
        return urlunparse(parsed._replace(path=path + ".pdf", query="", fragment=""))

    # JoVE: https://app.jove.com/t/{id}/{slug}  ->  .../pdf/{id}/{slug}
    # Tier 0 will fast-fail (Cloudflare + auth), falling through to Tier 0.5.
    if "app.jove.com" in host and path.startswith("/t/"):
        return urlunparse(parsed._replace(path="/pdf" + path[2:], query="", fragment=""))

    # ScienceDirect: strip /abs from abstract page URL to get the full article URL.
    # The pdfft endpoint requires a dynamic md5 we cannot derive; stripping /abs gives
    # Tier 0.5 the best URL for citation_pdf_url extraction.
    if "sciencedirect.com" in host and "/abs/pii/" in path:
        return urlunparse(parsed._replace(path=path.replace("/abs/pii/", "/pii/", 1), query="", fragment=""))

    # BMJ journals: article page to direct full PDF.
    # Example: /content/82/Suppl_1/1660.1 -> /content/82/Suppl_1/1660.1.full.pdf
    if host.endswith("bmj.com") and path.startswith("/content/"):
        if path.endswith(".full.pdf"):
            return None
        if path.endswith(".full"):
            return urlunparse(parsed._replace(path=path + ".pdf", query="", fragment=""))
        if path and "." in path.rsplit("/", 1)[-1]:
            return urlunparse(parsed._replace(path=path + ".full.pdf", query="", fragment=""))

    return None


async def _resolve_landing_page(
    url: str,
    diagnostics: list[str] | None = None,
) -> FullTextResult | None:
    """Fetch an article landing page and extract the public PDF or text.

    Checks scholarly HTML metadata signals:
    - <meta name="citation_pdf_url"> (HighWire/OJS standard)
    - <link rel="alternate" type="application/pdf">
    - JSON-LD schema.org contentUrl / encoding
    - Common download anchors (.pdf, /pdf, /download, OJS article/download)

    Returns None when no accessible PDF or long-text is found (e.g. paywalled).
    Never returns raw publisher boilerplate HTML as article text.
    """
    if not url or not url.startswith("http"):
        return None
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                url,
                headers=_LP_BROWSER_HEADERS,
                timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
                allow_redirects=True,
            ) as resp:
                if resp.status != 200:
                    _append_diag(diagnostics, "LandingPage", f"HTTP {resp.status}")
                    return None
                content_type = resp.headers.get("Content-Type", "").lower()
                body = await resp.read()
                final_url = str(resp.url)

        # The landing URL itself served a PDF directly (check content-type and magic bytes).
        if is_pdf_bytes(body):
            text = await _parse_pdf_body(body, max_chars=_LP_MAX_CHARS)
            if len(text.strip()) >= _SD_MIN_CHARS:
                return FullTextResult(text=text, source="landing_page_pdf", pdf_bytes=body)
            return FullTextResult(text="", source="landing_page_pdf", pdf_bytes=body)

        if "text/html" not in content_type and "html" not in content_type:
            _append_diag(diagnostics, "LandingPage", f"non-HTML content-type: {content_type}")
            return None

        html_text = body.decode("utf-8", errors="replace")

        # Publisher-specific direct PDF URL: prepend before HTML parsing so it
        # is attempted first.  Operates on final_url (post-redirect) so MDPI /
        # Frontiers are detected even when the original URL was a doi.org link.
        pub_pdf = _publisher_direct_pdf_url(final_url)
        candidates: list[str] = [pub_pdf] if pub_pdf else []

        # Extract PDF candidates from HTML metadata and download anchors.
        parser = _PDFLinkParser(final_url)
        parser.feed(html_text)
        for c in parser.candidates:
            if c not in candidates:
                candidates.append(c)

        # Also scan JSON-LD blocks for schema.org contentUrl.
        for c in _extract_jsonld_pdf_urls(html_text, final_url):
            if c not in candidates:
                candidates.append(c)

        if not candidates:
            _append_diag(diagnostics, "LandingPage", "no PDF signals in HTML")
            return None

        pdf_headers = {
            "User-Agent": _LP_BROWSER_HEADERS["User-Agent"],
            "Accept": "application/pdf,*/*",
        }
        async with aiohttp.ClientSession() as session:
            for pdf_url in candidates[:5]:  # cap attempts at 5 per page
                try:
                    async with session.get(
                        pdf_url,
                        headers=pdf_headers,
                        timeout=aiohttp.ClientTimeout(total=_FT_TIMEOUT),
                        allow_redirects=True,
                    ) as presp:
                        if presp.status != 200:
                            continue
                        pbody = await presp.read()
                    if not is_pdf_bytes(pbody):
                        continue
                    text = await _parse_pdf_body(pbody, max_chars=_LP_MAX_CHARS)
                    logger.info(
                        "LandingPage: PDF resolved at %s for page %s",
                        pdf_url[:80],
                        url[:60],
                    )
                    return FullTextResult(
                        text=text[:_LP_MAX_CHARS] if text else "",
                        source="landing_page_pdf",
                        pdf_bytes=pbody,
                    )
                except Exception:
                    continue

        _append_diag(diagnostics, "LandingPage", "all candidates failed")
        return None
    except Exception as exc:
        _append_diag(diagnostics, "LandingPage", str(exc))
        logger.debug("LandingPage resolver error for url=%s: %s", url, exc)
        return None


# ---------------------------------------------------------------------------
# Tier 0.5 helper: generic citation_pdf_url meta extraction
# ---------------------------------------------------------------------------

_CITATION_PDF_META_RE = re.compile(
    r'<meta[^>]+name=["\']citation_pdf_url["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_CITATION_PDF_META_RE2 = re.compile(
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']citation_pdf_url["\']',
    re.IGNORECASE,
)

_QUICK_LP_TIMEOUT = 8  # seconds -- short; this is a speculative fast-path


async def _quick_citation_pdf_url(
    url: str,
    diagnostics: list[str] | None = None,
) -> str | None:
    """Fetch the landing page and extract the citation_pdf_url meta tag value.

    This is the HighWire/OJS/Scholix scholarly metadata standard used by Wiley,
    Springer, Nature, Sage, Taylor & Francis, OJS journals, JoVE, and others.
    Extracts ONLY the citation_pdf_url meta -- no JSON-LD scan, no anchor scan --
    keeping this helper fast (one HTTP GET, regex only).

    Returns the absolute PDF URL string, or None when not found.
    """
    if not url or not url.startswith("http"):
        return None
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                url,
                headers=_LP_BROWSER_HEADERS,
                timeout=aiohttp.ClientTimeout(total=_QUICK_LP_TIMEOUT),
                allow_redirects=True,
            ) as resp:
                if resp.status != 200:
                    _append_diag(diagnostics, "QuickCitPDF", f"HTTP {resp.status} for {url[:60]}")
                    return None
                ct = resp.headers.get("Content-Type", "").lower()
                if "html" not in ct:
                    return None
                # Read only first 32 KB -- meta tags are always in <head>
                chunk = await resp.content.read(32768)
        html_head = chunk.decode("utf-8", errors="replace")
        for pat in (_CITATION_PDF_META_RE, _CITATION_PDF_META_RE2):
            m = pat.search(html_head)
            if m:
                candidate = m.group(1).strip()
                if candidate.startswith("http"):
                    _append_diag(diagnostics, "QuickCitPDF", f"found {candidate[:80]}")
                    return candidate
                # Resolve relative URL
                resolved = urljoin(url, candidate)
                if resolved.startswith("http"):
                    _append_diag(diagnostics, "QuickCitPDF", f"found (relative) {resolved[:80]}")
                    return resolved
        _append_diag(diagnostics, "QuickCitPDF", "no citation_pdf_url meta found")
        return None
    except Exception as exc:
        _append_diag(diagnostics, "QuickCitPDF", str(exc)[:80])
        logger.debug("_quick_citation_pdf_url error for url=%s: %s", url, exc)
        return None


# ---------------------------------------------------------------------------
# Public: tiered full-text retrieval
# ---------------------------------------------------------------------------


async def _race_first_success(
    coroutines: list,
    timeout: float,
) -> FullTextResult | None:
    """Race coroutines in parallel; return the first non-None result; cancel the rest.

    Python equivalent of Promise.race for full-text retrieval. Fires all coroutines
    simultaneously and returns as soon as any one produces a non-None result. All
    pending coroutines are cancelled immediately on first success or on timeout.

    Args:
        coroutines: List of awaitable coroutines (already created, not tasks).
        timeout: Maximum seconds to wait for any success across all coroutines.

    Returns:
        First FullTextResult that is non-None, or None if all fail or timeout.
    """
    if not coroutines:
        return None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    tasks: set[asyncio.Task] = {asyncio.create_task(c) for c in coroutines}
    found: FullTextResult | None = None
    try:
        while tasks:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            done, tasks = await asyncio.wait(
                tasks,
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                try:
                    r = task.result()
                    if r is not None:
                        found = r
                        return found
                except Exception as exc:
                    logger.warning("_race_first_success task failed: %s", exc)
        return None
    finally:
        for t in tasks:
            t.cancel()
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2.0)
            except TimeoutError:
                logger.warning("_race_first_success: cancelled tasks did not finish within 2s; abandoning")


async def fetch_full_text(
    doi: str | None = None,
    url: str | None = None,
    pmid: str | None = None,
    scopus_api_key: str | None = None,
    scopus_insttoken: str | None = None,
    use_sciencedirect: bool = True,
    use_unpaywall: bool = True,
    use_pmc: bool = True,
    use_core: bool = True,
    use_europepmc: bool = True,
    use_semanticscholar: bool = True,
    use_arxiv_pdf: bool = True,
    use_biorxiv_medrxiv: bool = True,
    use_openalex_content: bool = False,
    use_crossref_links: bool = True,
    use_landing_page: bool = True,
    use_institutional_session: bool = True,
    use_manual_ingest: bool = True,
    diagnostics: list[str] | None = None,
) -> FullTextResult:
    """Retrieve full text using a tiered resolver with parallel open-access racing.

    Priority groups:
      Group A (sequential, instant): Publisher-direct URL construction.
      Group B (parallel race, OA sources): Unpaywall, arXiv, Semantic Scholar,
          bioRxiv/medRxiv, CORE, OpenAlex Content, EuropePMC, citation_pdf_url.
          Returns on first success; all others are cancelled immediately.
      Group C (sequential, auth/slow): ScienceDirect, institutional session PDF,
          manual operator PDFs, PMC, Crossref, landing page.
      Fallback: abstract text.

    Args:
        doi: Paper DOI (preferred identifier for all tiers).
        url: Paper URL (used as DOI source if doi missing and url is DOI-like).
        pmid: PubMed ID (fallback for PMC lookup when DOI is absent).
        scopus_api_key: Elsevier API key. Falls back to SCOPUS_API_KEY env var.
        scopus_insttoken: Institutional token for ScienceDirect PDF. Falls back to
            SCOPUS_INSTTOKEN env var. Contact Elsevier support to request one.
        use_sciencedirect: Enable Group C ScienceDirect (Elsevier DOIs only).
        use_unpaywall: Enable Group B Unpaywall.
        use_pmc: Enable Group C PMC.
        use_institutional_session: Enable ScienceDirect PDF via browser session cookie.
        use_manual_ingest: Enable operator PDF drop folder (FULLTEXT_MANUAL_PDF_DIR).

    Returns:
        FullTextResult with text (and optionally pdf_bytes for PDF sources).
    """
    key = scopus_api_key or (get_env("SCOPUS_API_KEY") or "")
    insttoken = (scopus_insttoken or (get_env("SCOPUS_INSTTOKEN") or "")).strip() or None
    effective_doi = _normalize_doi(doi) if doi else ""
    if not effective_doi and url:
        effective_doi = _extract_doi_from_text(url)
    if not effective_doi and url:
        effective_doi = await _resolve_doi_from_url_crossref(url, diagnostics=diagnostics)
    effective_pmid = (pmid or "").strip() or _extract_pmid_from_pubmed_url(url)
    t = _get_tier_timeout()

    # -----------------------------------------------------------------------
    # Group A: Publisher-direct PDF URL (instant URL construction, no API round-trip).
    # Applies to MDPI, Frontiers, BioMedCentral, SpringerOpen, JMIR, PLoS, PeerJ.
    # Tried first to avoid wasting a race slot on a trivially fast hit.
    # -----------------------------------------------------------------------
    if url:
        policy = _domain_policy_for_url(url)
        direct_pdf_url = _publisher_direct_pdf_url(url)
        if direct_pdf_url and policy.mode == "direct_pdf_allowed":
            result = await _fetch_url_direct(direct_pdf_url, referer_url=url, diagnostics=diagnostics)
            if result:
                logger.info(
                    "fetch_full_text: Group A PublisherDirect success for url=%s source=%s",
                    url[:60],
                    result.source,
                )
                return result
        elif direct_pdf_url and diagnostics is not None:
            _append_diag(diagnostics, "Policy", f"skipped Group A direct PDF due to mode={policy.mode}")

        ieee_pdf_url = _ieee_document_pdf_url(url)
        if ieee_pdf_url:
            result = await _fetch_url_direct(ieee_pdf_url, referer_url=url, diagnostics=diagnostics)
            if result:
                logger.info("fetch_full_text: Group A IEEE stamp success for url=%s", url[:60])
                return result
            _append_diag(diagnostics, "IEEE", "stamp PDF endpoint unavailable or blocked")

    # -----------------------------------------------------------------------
    # Group B: Race all open-access HTTP sources in parallel.
    # Returns the first successful result; all pending coroutines are cancelled.
    # Timeout `t` (pdf_tier_timeout_seconds from settings) caps the entire race.
    # Parallel racing gives ~t-second total wait instead of n*t worst-case.
    # -----------------------------------------------------------------------
    oa_coros: list = []

    # Tier 0.5: Generic citation_pdf_url meta extraction from publisher landing page.
    # Covers JoVE, OJS journals, Wiley, Springer, Nature, Sage, Taylor & Francis, and
    # any publisher using the HighWire/Scholix meta standard.
    if url and use_landing_page:
        _tier05_url = url

        async def _tier05_coro(_u: str = _tier05_url) -> FullTextResult | None:
            _cit_pdf = await _quick_citation_pdf_url(_u, diagnostics=diagnostics)
            if _cit_pdf:
                return await _fetch_url_direct(_cit_pdf, referer_url=_u, diagnostics=diagnostics)
            return None

        oa_coros.append(_tier05_coro())

    # Tier 1: Unpaywall (OA first, no API key, no quota)
    if use_unpaywall and effective_doi:
        oa_coros.append(_fetch_unpaywall(effective_doi, diagnostics=diagnostics))

    # Tier 1b: arXiv PDF (for papers from arXiv connector)
    if use_arxiv_pdf and url:
        oa_coros.append(_fetch_arxiv(url, diagnostics=diagnostics))

    # Tier 2a: Semantic Scholar (openAccessPdf, optional API key)
    if use_semanticscholar and effective_doi:
        oa_coros.append(_fetch_semanticscholar(effective_doi, diagnostics=diagnostics))

    # Tier 2b: bioRxiv/medRxiv (DOIs 10.1101/...; life sciences preprints)
    if use_biorxiv_medrxiv and effective_doi:
        oa_coros.append(_fetch_biorxiv_medrxiv(effective_doi, diagnostics=diagnostics))

    # Tier 2c: CORE (institutional repos; ~43M hosted; requires CORE_API_KEY)
    _core_key = (get_env("CORE_API_KEY") or "").strip()
    if use_core and _core_key and effective_doi:
        oa_coros.append(_fetch_core(effective_doi, _core_key, diagnostics=diagnostics))
    elif use_core and not _core_key:
        _append_diag(diagnostics, "CORE", "SKIPPED: CORE_API_KEY not set in env")

    # Tier 2d: OpenAlex Content (paid $0.01/file; ~60M OA works; opt-in)
    if use_openalex_content and effective_doi:
        oa_coros.append(_fetch_openalex_content(effective_doi, diagnostics=diagnostics))
    elif not use_openalex_content:
        _append_diag(diagnostics, "OpenAlexContent", "SKIPPED: use_openalex_content=False")

    # Tier 2e: Europe PMC (OA subset, no auth)
    if use_europepmc and (effective_doi or effective_pmid):
        oa_coros.append(_fetch_europepmc(effective_doi, effective_pmid, diagnostics=diagnostics))

    if oa_coros:
        result = await _race_first_success(oa_coros, timeout=float(t))
        if result:
            logger.info(
                "fetch_full_text: Group B (OA race) success for doi=%s source=%s",
                effective_doi,
                result.source,
            )
            _append_diag(diagnostics, "GroupB", f"SUCCESS via {result.source}")
            return result
        _append_diag(diagnostics, "GroupB", f"all {len(oa_coros)} OA tiers missed (timeout={t}s)")

    # -----------------------------------------------------------------------
    # Group C: Auth-required or inherently slow sources (sequential).
    # Only reached when all open-access sources in Group B return nothing.
    # -----------------------------------------------------------------------

    # Tier 3: ScienceDirect (Elsevier DOIs only; skip non-Elsevier to save quota)
    if use_sciencedirect and effective_doi and key:
        if not _is_elsevier_doi(effective_doi):
            _append_diag(diagnostics, "ScienceDirect", "skipped (non-Elsevier DOI)")
        else:
            result = await _fetch_sciencedirect(effective_doi, key, insttoken, diagnostics=diagnostics)
            if result:
                logger.info(
                    "fetch_full_text: tier 3 ScienceDirect success for doi=%s",
                    effective_doi,
                )
                return result

    # Tier 3b: ScienceDirect PDF via institutional browser session cookie
    if use_institutional_session and effective_doi and _is_elsevier_doi(effective_doi):
        from src.fulltext.institutional import fetch_sciencedirect_pdf_via_session

        pdf_bytes = await fetch_sciencedirect_pdf_via_session(effective_doi, api_key=key)
        if pdf_bytes:
            logger.info(
                "fetch_full_text: tier 3b institutional session PDF for doi=%s",
                effective_doi,
            )
            _append_diag(diagnostics, "InstitutionalSession", "SUCCESS sciencedirect_session_pdf")
            return FullTextResult(text="", source="sciencedirect_session_pdf", pdf_bytes=pdf_bytes)
        _append_diag(diagnostics, "InstitutionalSession", "miss (no cookie, PII, or PDF)")

    # Tier 3c: operator manual PDF drop folder (DOI must appear in filename)
    if use_manual_ingest and effective_doi:
        from src.fulltext.manual_ingest import load_manual_pdf_bytes, manual_pdf_directory

        manual_pdf = load_manual_pdf_bytes(effective_doi)
        if manual_pdf:
            logger.info("fetch_full_text: tier 3c manual PDF for doi=%s", effective_doi)
            _append_diag(diagnostics, "ManualIngest", "SUCCESS manual_pdf")
            return FullTextResult(text="", source="manual_pdf", pdf_bytes=manual_pdf)
        manual_dir = manual_pdf_directory()
        if manual_dir:
            _append_diag(diagnostics, "ManualIngest", f"miss in {manual_dir}")

    # Tier 4: PMC (NCBI E-utilities; NIH-funded OA papers)
    if use_pmc and (effective_doi or effective_pmid):
        result = await _fetch_pmc(effective_doi, effective_pmid, diagnostics=diagnostics)
        if result:
            logger.info(
                "fetch_full_text: tier 4 PMC success for doi=%s (%d chars)",
                effective_doi,
                len(result.text),
            )
            return result

    # Tier 5: Crossref link discovery (fallback; many results are paywalled)
    if use_crossref_links and effective_doi:
        result = await _fetch_crossref_links(effective_doi, diagnostics=diagnostics)
        if result:
            logger.info(
                "fetch_full_text: tier 5 Crossref link success for doi=%s source=%s",
                effective_doi,
                result.source,
            )
            return result

    # Tier 6: Landing-page HTML resolver -- public scholarly pages that expose
    # PDFs via citation_pdf_url meta, link[type=application/pdf], JSON-LD, or
    # common download anchors (OJS article/download, etc.).
    if use_landing_page and (url or effective_doi):
        lp_url = url if url else f"https://doi.org/{quote(effective_doi)}"
        result = await _resolve_landing_page(lp_url, diagnostics=diagnostics)
        if result:
            logger.info(
                "fetch_full_text: tier 6 LandingPage success for url=%s source=%s",
                lp_url[:60],
                result.source,
            )
            return result

    logger.debug(
        "fetch_full_text: all tiers missed for doi=%s -- using abstract fallback",
        effective_doi,
    )
    if diagnostics is not None:
        _append_diag(diagnostics, "SUMMARY", f"ALL_TIERS_EXHAUSTED doi={effective_doi or 'none'}")
    return FullTextResult(text="", source="abstract")


# Public alias for landing-page resolution (used by PDFRetriever fallback path).
resolve_landing_page = _resolve_landing_page
