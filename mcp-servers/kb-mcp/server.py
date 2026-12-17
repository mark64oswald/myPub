"""
server.py — myPub KB MCP server (Phase 4.1 skeleton).

Exposes three tools over stdio:
    - search_chapters(query, mode='interactive', limit=10)
    - compare_concept_across_authors(concept_name, limit_per_author=2)
    - find_prerequisites(concept_name, max_depth=5)

Implementation notes
--------------------
* Uses the standalone fastmcp package (`from fastmcp import FastMCP`),
  pinned in pyproject as fastmcp>=3.0,<4. Not the legacy
  `mcp.server.fastmcp` form.
* Holds one long-lived DuckDB connection. Stdio MCP is single-client; a
  pool buys nothing for read-mostly traffic.
* Pre-loads the sentence-transformers model at startup. The cold-start
  is paid once during MCP boot rather than on the first tool call.
* search_chapters fan-out is FTS + VSS + a graph signal over
  concept_relation. Three modalities are merged via reciprocal rank
  fusion as a placeholder until the real ranking engine lands in
  Prompt 4.5.
* find_prerequisites uses a recursive CTE rather than a DuckPGQ
  variable-length quantifier. Reason: this DuckPGQ build doesn't bind
  the edge variable inside `->{m,n}` quantifiers, so edge-property
  filters (e.g. `relation_type = 'REQUIRES'`) fail to bind. The
  property graph is still declared on connect (it's part of the
  catalog contract) but read traversals use SQL.
"""

from __future__ import annotations

import functools
import logging
import math
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

import duckdb
from fastmcp import FastMCP

# Make sibling modules importable when this file is run as a script.
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from db import PROJECT_ROOT, open_catalog  # noqa: E402
from resolution import EntityResolver  # noqa: E402
import ranking  # noqa: E402
import discovery  # noqa: E402

LOG = logging.getLogger("mypub-kb")

EXCERPT_CHARS = 240
EXCERPT_FETCH_CHARS = 1200     # pulled from DB; cleaned + truncated to EXCERPT_CHARS
RRF_K = 60                     # reciprocal-rank-fusion smoothing constant
PER_MODALITY_LIMIT = 20        # candidates pulled from each modality before merge
SCORING_POOL_MULTIPLIER = 5    # ranker sees limit * this many candidates before truncation
WRITER_GRACE_SECONDS = 0.05    # OS lock-release breathing room (Topology A)


def _resolve_output_root(output_root: Optional[str]) -> str:
    """Turn a generator's ``output_root`` argument into an absolute path.

    The server may be launched from any project (e.g. via the myPub
    Claude Code plugin), so the process cwd is not a reliable anchor.

    * absolute path → used as-is (``~`` is expanded)
    * relative path → resolved against the myPub repo root, which keeps
      the historical ``data/generated-packages`` behaviour
    * ``None`` / empty → ``$MYPUB_OUTPUT`` if set, else
      ``<myPub>/data/generated-packages``
    """
    if not output_root:
        output_root = os.environ.get("MYPUB_OUTPUT") or str(
            PROJECT_ROOT / "data" / "generated-packages"
        )
    path = Path(output_root).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return str(path)


# Patterns that mark a leading boilerplate line in book chapter content.
# ePub-to-text extraction typically dumps the chapter heading at the top of
# c.content as one or two short lines, then the actual body. The chapter
# title is already in chapter.title, so showing it again in the excerpt is
# noise that pushes real content out of the 240-char window.
_HEADING_LINE_RE = re.compile(
    r"^(?:Chapter|Section|Part|Appendix|Preface|Foreword|Introduction|Epilogue)"
    r"\s*\d*(?:[.:]\d+)*[.:]?\s*$",
    re.IGNORECASE,
)
_DIGIT_OR_ROMAN_LINE_RE = re.compile(r"^\s*(?:\d+|[IVXLCDM]+)[.:]?\s*$")
_EARLY_RELEASE_PREAMBLE_RE = re.compile(
    r"^a\s+note\s+for\s+early\s+release\s+readers", re.IGNORECASE,
)
# Markdown horizontal-rule / leading section dashes that the doc_section
# sectionizer leaves at the start of section content, e.g. "--\n\n### Heading".
_LEADING_MD_HR_RE = re.compile(r"^-{2,}\s*$")


def _clean_excerpt(content: Optional[str], *, max_chars: int = EXCERPT_CHARS) -> str:
    """Strip leading chapter-heading boilerplate and return a readable excerpt.

    Common patterns we trim:
      "Chapter 2.\\nFundamentals of Events…"   → drop the first two lines
      "Preface\\nDomain-Driven Design in PHP…" → drop the first two lines
      "II\\nFrom Circuits to Networks…"        → drop digit/roman + title
      "Chapter 1.\\nTitle\\nA Note for Early Release Readers…"
                                              → also strip the early-release blurb

    If the cleaning would leave less than half the target excerpt length,
    fall back to the raw prefix so we never return a useless sliver.
    """
    if not content:
        return ""
    lines = content.splitlines()
    # Drop leading blank lines + markdown horizontal-rule markers ("--", "---").
    while lines and (not lines[0].strip() or _LEADING_MD_HR_RE.match(lines[0].strip())):
        lines.pop(0)
    if not lines:
        return ""

    # Strip "Chapter N." / "Preface" / digit / roman heading line.
    if (_HEADING_LINE_RE.match(lines[0].strip())
            or _DIGIT_OR_ROMAN_LINE_RE.match(lines[0])):
        lines.pop(0)
        # The heading is usually followed by the chapter title on its own
        # line — short, no terminal period. Drop one such line.
        if lines and lines[0].strip() and len(lines[0]) < 100 \
                and not lines[0].rstrip().endswith("."):
            lines.pop(0)

    # Strip the "A Note for Early Release Readers" preamble — it's always 3-6
    # lines of disclaimer before the real content starts.
    if lines and _EARLY_RELEASE_PREAMBLE_RE.match(lines[0].strip()):
        lines.pop(0)
        # Drop until we find a blank line or a sentence-ending line, capping at
        # 8 dropped lines so we don't accidentally consume an entire chapter.
        dropped = 0
        while lines and dropped < 8 and lines[0].strip() \
                and not lines[0].rstrip().endswith("."):
            lines.pop(0)
            dropped += 1
        # Drop one more if the preamble closes with a period.
        if lines and lines[0].rstrip().endswith(".") and dropped < 8:
            lines.pop(0)

    text = "\n".join(lines).lstrip()
    # Fallback only if cleaning ate everything substantive — a short but
    # non-trivial cleaned excerpt is still better than the raw prefix with
    # heading boilerplate.
    if len(text) < 40:
        return content.lstrip()[:max_chars]
    return text[:max_chars]


# "(for <name>)" personalization suffix added to book titles by the ePub
# vendor (e.g., "Building Event-Driven Microservices (for Mark Oswald)").
# Strip from titles at query time so responses don't carry the watermark.
_PERSONALIZATION_RE = re.compile(r"\s*\(for [^)]+\)\s*$")


def _clean_book_title(title: Optional[str]) -> Optional[str]:
    """Strip the trailing '(for <name>)' personalization watermark."""
    if title is None:
        return None
    return _PERSONALIZATION_RE.sub("", title).strip() or title


# Phase 1 splitter bug: ePub TOC entries that point at the same xhtml file
# with different anchor fragments all get the FULL file's content, so 94.8%
# of chapters share their content with at least one sibling. Until the
# splitter is reworked to honor fragments (tracked as Phase 1 follow-up),
# we collapse duplicate-content chapters at retrieval time. Keys on
# (book_title, excerpt[:160]) — the cleaned excerpts of duplicate chapters
# match exactly because the underlying content is byte-identical.
def _dedupe_by_content(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse chapter results that share book + content prefix.

    Doc_section rows are passed through unchanged (the sectionizer doesn't
    have this bug). For chapters, the most representative row per
    (book_title, excerpt[:160]) cluster is kept; other rows are dropped.

    Tie-break order (most → least important):
      1. **Higher title_coverage** — if 5 chapters share the same content
         (Phase 1 splitter bug), prefer the one whose chapter_title most
         closely matches the query. This way "What Is Terraform State?"
         beats "Limitations with Terraform's Backends" for a Terraform
         state-locking query, even though they share the dup'd content.
      2. **Higher rrf_score** — tie-broken on retrieval rank.

    Without the title_coverage tie-break, the kept representative was
    arbitrary (first-seen wins) and Pattern A's title-boost benefit was
    randomized — a chapter with title_cov=0.67 might get dropped in
    favor of a sibling with title_cov=0.33 just because of bucket
    iteration order.
    """
    seen_chapter_keys: dict[tuple[Any, str], int] = {}
    out: list[dict[str, Any]] = []
    for r in results:
        if r.get("kind") != "chapter":
            out.append(r)
            continue
        excerpt = (r.get("excerpt") or "")[:160]
        key = (r.get("book_title"), excerpt)
        existing_idx = seen_chapter_keys.get(key)
        if existing_idx is None:
            seen_chapter_keys[key] = len(out)
            out.append(r)
            continue
        existing = out[existing_idx]
        new_tc = float(r.get("title_coverage") or 0.0)
        old_tc = float(existing.get("title_coverage") or 0.0)
        # Primary tie-break: title coverage. Secondary: RRF score.
        if new_tc > old_tc or (
            new_tc == old_tc
            and (r.get("rrf_score") or 0.0) > (existing.get("rrf_score") or 0.0)
        ):
            out[existing_idx] = r
    return out

# ---------------------------------------------------------------------------
# Connection + model lifecycle
# ---------------------------------------------------------------------------

_CONN = None
_RESOLVER: EntityResolver | None = None
_MODEL = None  # sentence-transformers model, shared by resolver and search
_CATALOG_PATH: Path | None = None  # cached so writer-context can reopen


def _load_model() -> None:
    """Load the sentence-transformers model once per process."""
    global _MODEL
    if _MODEL is None:
        # pylint: disable=import-outside-toplevel
        from sentence_transformers import SentenceTransformer
        LOG.info("loading sentence-transformers model …")
        _MODEL = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")


def _bootstrap() -> None:
    """Open the catalog, pre-warm the embedding model, build the resolver.

    Idempotent across partial state: if the model is already loaded but the
    connection was torn down (after a tool call released it, or a
    writer-context exception path left ``_CONN=None``), reopen the
    connection without paying the cold-start cost on the embedding model.
    """
    global _CONN, _RESOLVER, _CATALOG_PATH
    if _CONN is not None:
        return

    catalog_env = os.environ.get("MYPUB_CATALOG")
    _CATALOG_PATH = Path(catalog_env) if catalog_env else None
    LOG.info("opening catalog (%s)", _CATALOG_PATH or "default")
    # Explicit read-only at the call site: server.py only issues SELECTs.
    # Holding an RW lock blocks every other process (other Claude Code
    # sessions, test suite, refresh scripts) — see db.py module docstring.
    try:
        _CONN = open_catalog(_CATALOG_PATH, read_only=True)
    except duckdb.IOException as e:
        if "lock" in str(e).lower():
            raise RuntimeError(
                "the myPub catalog is locked by a writer (refresh, "
                "extraction or alignment job); retry when it finishes"
            ) from e
        raise

    _load_model()
    _RESOLVER = EntityResolver(_CONN, model=_MODEL)
    LOG.info("kb-mcp catalog open")


# Every Claude Code session (and sub-agent) that has the myPub plugin
# starts its own kb-mcp process. Even a read-only DuckDB handle blocks the
# catalog's single writer, so a server that held its connection for its
# whole lifetime locked out refresh/extraction/alignment jobs as long as
# any session was open. Instead, each tool call opens the catalog on
# demand (via _bootstrap) and _release_catalog closes it when the
# outermost call returns. Set MYPUB_KB_HOLD_CATALOG=1 to keep the old
# hold-open behaviour (faster repeat queries, single-session use only).
_CALL_LOCK = threading.Lock()
_CALL_DEPTH = 0


def _close_catalog() -> None:
    global _CONN, _RESOLVER
    if _CONN is not None:
        try:
            _CONN.close()
        except Exception as e:  # pragma: no cover - best-effort cleanup
            LOG.warning("catalog close failed: %s", e)
    _CONN = None
    _RESOLVER = None


def _release_catalog(fn):
    """Close the catalog after the outermost tool call returns.

    Tools call each other (e.g. generators pass ``search_chapters`` as
    ``search_fn``) and FastMCP may run sync tools on worker threads, so a
    shared depth counter decides when the last call has finished.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        global _CALL_DEPTH
        with _CALL_LOCK:
            _CALL_DEPTH += 1
        try:
            return fn(*args, **kwargs)
        finally:
            with _CALL_LOCK:
                _CALL_DEPTH -= 1
                if _CALL_DEPTH == 0 and not os.environ.get("MYPUB_KB_HOLD_CATALOG"):
                    _close_catalog()

    return wrapper


@contextmanager
def _temporarily_open_writer() -> "Iterator[Any]":
    """Close the long-lived RO connection, yield a transient RW one, reopen RO.

    Topology A from ~/Developer/notes/duckdb-concurrent-access.md adapted to
    kb-mcp's single-process lifecycle. DuckDB rejects opening a second
    connection with a different ``read_only`` setting in the same process
    while the first is still open, so we must close-before-write.

    Used exclusively by the auto-discovery integration (and any future
    in-process writers). Multiple-Claude-Code-session caveat: while the RW
    connection is held, any *other* kb-mcp process holding RO on the same
    catalog will be locked out for the duration. In single-session use this
    is invisible; for multi-session setups, prefer routing inline ingestion
    through scripts/refresh_docs.py (Topology B + auto-stop) instead.

    Exception safety: the RO connection is GUARANTEED to be restored on exit
    regardless of where a failure occurs (RW open, body, CHECKPOINT, RW
    close). If the RW open itself fails, ``RuntimeError`` propagates after
    the RO connection is reopened, so callers see a real error instead of a
    silently-broken server. If the RO reopen fails, ``_CONN`` stays None and
    the next ``_bootstrap()`` call will rebuild it.
    """
    global _CONN, _RESOLVER
    assert _CONN is not None and _MODEL is not None, "_bootstrap() must run first"

    _CONN.close()
    _CONN = None
    _RESOLVER = None
    time.sleep(WRITER_GRACE_SECONDS)

    rw_conn = None
    try:
        try:
            rw_conn = open_catalog(_CATALOG_PATH, read_only=False)
        except Exception as e:
            raise RuntimeError(
                f"failed to open RW connection for inline writer: {e}"
            ) from e
        yield rw_conn
    finally:
        if rw_conn is not None:
            try:
                rw_conn.execute("CHECKPOINT")
            except Exception as e:  # pragma: no cover - best-effort cleanup
                LOG.warning("CHECKPOINT failed during writer close: %s", e)
            try:
                rw_conn.close()
            except Exception as e:  # pragma: no cover - best-effort cleanup
                LOG.warning("RW close failed: %s", e)
        time.sleep(WRITER_GRACE_SECONDS)
        try:
            _CONN = open_catalog(_CATALOG_PATH, read_only=True)
            _RESOLVER = EntityResolver(_CONN, model=_MODEL)
        except Exception as e:
            # Leave _CONN/_RESOLVER as None; next _bootstrap() will rebuild.
            LOG.error("failed to reopen RO connection after writer: %s", e)
            _CONN = None
            _RESOLVER = None


def _embed(query: str) -> list[float]:
    """Embed a free-text query as a 384-dim float32 list."""
    assert _MODEL is not None
    vec = _MODEL.encode([query], convert_to_numpy=True)[0]
    return vec.astype("float32").tolist()


# Tokens preserved as ALL-CAPS in the original query that are likely
# technical acronyms (e.g., CQRS, FHIR, HL7, EHR, REST, JSON, SQL). When
# present, candidates that do NOT contain the acronym verbatim are highly
# unlikely to be on-topic — even if they BM25-match other tokens. This
# strips the long tail of "MLflow page mentions 'model' + 'projection'
# but has nothing to do with CQRS" results.
# Starts with an uppercase letter, followed by 1-5 uppercase letters or
# digits — catches CQRS, FHIR, REST, JSON, but also HL7, OAuth2, K8s.
_ACRONYM_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,5}\b")
# Common short uppercase tokens that aren't technical acronyms.
_ACRONYM_BLOCKLIST = {"AND", "OR", "OF", "TO", "IN", "AT", "BY", "IS",
                      "IT", "AS", "ON", "AN", "DO", "BE", "GO", "I", "A",
                      "THE", "FOR", "NEW", "THIS", "WITH"}


# Common stop words excluded from query-token-coverage matching.
_QUERY_TOKEN_STOPWORDS = frozenset({
    "a", "an", "and", "as", "at", "be", "by", "do", "for", "from",
    "how", "in", "is", "it", "its", "of", "on", "or", "that", "the",
    "this", "to", "vs", "what", "when", "where", "why", "with", "your",
})
_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]+")


def _query_significant_tokens(query: str) -> list[str]:
    """Significant tokens for title-coverage matching: drop short tokens
    and common stop words; preserve order; lowercase."""
    out: list[str] = []
    for tok in _TOKEN_RE.findall(query):
        if len(tok) < 2:
            continue
        low = tok.lower()
        if low in _QUERY_TOKEN_STOPWORDS:
            continue
        out.append(low)
    return out


def _full_significant_title_match(query: str, title: Optional[str]) -> bool:
    """True iff the title contains EVERY significant query token AND the
    query has ≥2 such tokens.

    The 2-token minimum guards against generic single-word queries (e.g.,
    'data', 'introduction') matching every chapter that happens to use
    that word as its title — coverage of 1.0 there is meaningless. With
    ≥2 tokens, full coverage is a strong "this chapter is the topic"
    signal that should win regardless of FTS strength.

    URL-shaped headings always return False (filesystem-artifact substrings
    don't earn this signal).
    """
    if not title:
        return False
    title_stripped = title.strip()
    if title_stripped.lower().startswith(("http://", "https://", "www.")):
        return False
    tokens = _query_significant_tokens(query)
    if len(tokens) < 2:
        return False
    title_lower = title_stripped.lower()
    return all(t in title_lower for t in tokens)


def _doc_title(page_name: Optional[str], heading: Optional[str]) -> Optional[str]:
    """Page title + section heading, the "title" of a doc section.

    Whole-site docs split a page into many sections whose headings are
    local ("Parameters", "Limitations"); the page name says what the page
    is about. Without it, release notes — whose headings repeat product
    names — out-cover the guide a query is actually looking for.
    """
    if heading and heading.strip().lower().startswith(("http://", "https://", "www.")):
        heading = None
    parts = [p for p in (page_name, heading) if p]
    return " / ".join(parts) or None


def _token_in_title(token: str, title_lower: str) -> bool:
    """Substring match with a light plural fold: "pipelines" also matches a
    title that says "pipeline", "expectations" one that says "expectation"."""
    if token in title_lower:
        return True
    if len(token) > 4 and token.endswith("s"):
        return token[:-1] in title_lower
    return False


# Title document frequencies, cached per catalog for the life of the
# process. A stale count only nudges a weight, so no invalidation.
_TITLE_DF_CACHE: dict[str, int] = {}
_TITLE_DF_CATALOG: Optional[str] = None
_TITLE_N: Optional[int] = None


def _title_corpus_size() -> int:
    """Number of titled units: chapters plus doc sections."""
    global _TITLE_N
    _sync_title_df_cache()
    if _TITLE_N is None:
        row = _CONN.execute(
            "SELECT (SELECT count(*) FROM chapter) + (SELECT count(*) FROM doc_section)"
        ).fetchone()
        _TITLE_N = int(row[0] or 0)
    return _TITLE_N


def _sync_title_df_cache() -> None:
    global _TITLE_DF_CATALOG, _TITLE_N
    key = str(_CATALOG_PATH)
    if _TITLE_DF_CATALOG != key:
        _TITLE_DF_CACHE.clear()
        _TITLE_N = None
        _TITLE_DF_CATALOG = key


def _title_df(token: str) -> int:
    """How many chapter titles and doc-section titles (page name + heading)
    contain ``token`` (with the same plural fold as matching)."""
    _sync_title_df_cache()
    if token in _TITLE_DF_CACHE:
        return _TITLE_DF_CACHE[token]
    stem = token[:-1] if len(token) > 4 and token.endswith("s") else token
    pat = f"%{stem}%"
    row = _CONN.execute(
        """
        SELECT (SELECT count(*) FROM chapter WHERE lower(title) LIKE ?)
             + (SELECT count(*)
                  FROM doc_section s
                  JOIN doc_snapshot sn ON s.snapshot_id = sn.snapshot_id
                  JOIN doc_source  src ON sn.doc_source_id = src.doc_source_id
                 WHERE lower(coalesce(src.name, '') || ' ' || coalesce(s.heading_text, ''))
                       LIKE ?)
        """,
        [pat, pat],
    ).fetchone()
    df = int(row[0] or 0)
    _TITLE_DF_CACHE[token] = df
    return df


def _token_weights(tokens: list[str]) -> dict[str, float]:
    """IDF weight per query token, measured over titles in the catalog.

    A query like "Lakeflow pipelines expectations drop invalid records" is
    mostly product name: "lakeflow" and "pipelines" sit in thousands of
    page titles (release notes repeat them), "expectations" in a handful.
    Plain coverage gives a release-notes page titled "Lakeflow pipelines
    release notes" 2/6, the same as the expectations guide. IDF weighting
    lets the rare word carry the title match.

    Tokens that occur in no title get weight 0. Uniform weights (1.0)
    when no catalog is open or it is empty.
    """
    if not tokens:
        return {}
    if _CONN is None:
        return {t: 1.0 for t in tokens}
    try:
        n = _title_corpus_size()
        if n <= 0:
            return {t: 1.0 for t in tokens}
        # A token no title contains can't tell titles apart; weighting it
        # would only shrink every coverage, so it gets weight 0.
        return {t: (math.log(1.0 + n / (1.0 + df)) if df > 0 else 0.0)
                for t in tokens for df in (_title_df(t),)}
    except duckdb.Error as e:  # pragma: no cover - defensive
        LOG.warning("title idf lookup failed, using uniform weights: %s", e)
        return {t: 1.0 for t in tokens}


def _title_token_coverage(query: str, title: Optional[str]) -> float:
    """IDF-weighted fraction of significant query tokens that appear in the title.

    Strong signal for ranking: a chapter titled "What Is Terraform State?"
    covers 2 of 3 tokens of "Terraform state locking", while a tangential
    doc_section with heading "Delta Lake bench" covers none. Title coverage
    rewards results that are ABOUT the topic over results that just
    BM25-match individual tokens of generic content.

    Each token counts by its title IDF (see ``_token_weights``), so a title
    that matches the rare, specific word outranks one that only matches the
    common product name. With no catalog open the weights are uniform and
    this is the plain fraction.

    URL-shaped "titles" return 0.0: the doc_section sectionizer falls back
    to GitHub URLs when the source markdown lacks clean headings, and
    URL-path substrings (e.g., "/terraform/README.md") shouldn't earn a
    title-match boost — they're filesystem artifacts, not meaningful
    section labels.

    Returns 0.0 if title is None/empty or if the query has no significant
    tokens.
    """
    if not title:
        return 0.0
    title_stripped = title.strip()
    if title_stripped.lower().startswith(("http://", "https://", "www.")):
        return 0.0
    tokens = _query_significant_tokens(query)
    if not tokens:
        return 0.0
    title_lower = title_stripped.lower()
    weights = _token_weights(tokens)
    total = sum(weights.values())
    if total <= 0:
        return 0.0
    hits = sum(w for t, w in weights.items() if _token_in_title(t, title_lower))
    return hits / total


# A token is "rare" enough to seed the title modality when at most this
# share of titled units contain it.
TITLE_SEED_MAX_DF_SHARE = 0.01


def _title_seed_token(query: str) -> Optional[str]:
    """The rarest significant query token that occurs in some title, if it
    is rare enough to be discriminating; else None."""
    if _CONN is None:
        return None
    tokens = list(dict.fromkeys(_query_significant_tokens(query)))
    if len(tokens) < 2:
        return None
    n = _title_corpus_size()
    if n <= 0:
        return None
    dfs = [(_title_df(t), t) for t in tokens if len(t) >= 4]
    dfs = [(df, t) for df, t in dfs if 0 < df <= max(1, n * TITLE_SEED_MAX_DF_SHARE)]
    if not dfs:
        return None
    return min(dfs)[1]


def _title_doc_section_search(query: str, limit: int) -> list[dict[str, Any]]:
    """Title modality for doc sections: sections whose page name or heading
    contains the query's rarest word, ordered by weighted title coverage.

    FTS and vectors score the body, so a guide whose title names the rare
    concept can sit below rank 50 when the query is mostly a product name
    that hundreds of pages repeat. This modality puts it in the candidate
    pool; the ranker's title-coverage boost then decides.
    """
    seed = _title_seed_token(query)
    if seed is None:
        return []
    stem = seed[:-1] if len(seed) > 4 and seed.endswith("s") else seed
    rows = _CONN.execute(
        """
        SELECT s.doc_section_id, src.name, s.heading_text,
               substring(s.content, 1, ?) AS raw_prefix
          FROM doc_section s
          JOIN doc_snapshot sn ON s.snapshot_id = sn.snapshot_id
          JOIN doc_source  src ON sn.doc_source_id = src.doc_source_id
         WHERE lower(coalesce(src.name, '') || ' ' || coalesce(s.heading_text, ''))
               LIKE ?
         LIMIT 2000
        """,
        [EXCERPT_FETCH_CHARS, f"%{stem}%"],
    ).fetchall()
    scored = sorted(
        ((_title_token_coverage(query, _doc_title(r[1], r[2])), r) for r in rows),
        key=lambda x: x[0], reverse=True,
    )
    out = []
    for cov, r in scored[:limit]:
        out.append({
            "kind": "doc_section",
            "result_id": int(r[0]),
            "doc_section_id": int(r[0]),
            "chapter_id": None,
            "score": cov,
            "doc_source_name": r[1],
            "heading_text": r[2],
            "excerpt": _clean_excerpt(r[3]),
            "title_coverage": cov,
            "full_title_match": _full_significant_title_match(query, r[2]),
        })
    return out


def _title_chapter_search(query: str, limit: int) -> list[dict[str, Any]]:
    """Title modality for book chapters (same seed as the doc-section one)."""
    seed = _title_seed_token(query)
    if seed is None:
        return []
    stem = seed[:-1] if len(seed) > 4 and seed.endswith("s") else seed
    rows = _CONN.execute(
        """
        SELECT c.chapter_id, b.title, c.title, substring(c.content, 1, ?)
          FROM chapter c
          JOIN book b ON c.book_id = b.book_id
         WHERE lower(c.title) LIKE ?
         LIMIT 2000
        """,
        [EXCERPT_FETCH_CHARS, f"%{stem}%"],
    ).fetchall()
    scored = sorted(
        ((_title_token_coverage(query, r[2]), r) for r in rows),
        key=lambda x: x[0], reverse=True,
    )
    return [
        {
            "chapter_id": r[0],
            "score": cov,
            "book_title": _clean_book_title(r[1]),
            "chapter_title": r[2],
            "excerpt": _clean_excerpt(r[3]),
            "title_coverage": cov,
            "full_title_match": _full_significant_title_match(query, r[2]),
        }
        for cov, r in scored[:limit]
    ]


def _required_acronyms(query: str) -> list[str]:
    """Return uppercase technical-acronym tokens from the query.

    Empty list when the query has no all-caps technical tokens — most
    natural-language queries fall here, so the post-filter is a no-op.
    """
    out = []
    for tok in _ACRONYM_RE.findall(query):
        if tok in _ACRONYM_BLOCKLIST:
            continue
        out.append(tok)
    # Dedup while preserving order.
    seen = set()
    return [t for t in out if not (t in seen or seen.add(t))]


def _acronym_filter_clauses(
    acronyms: list[str], col: str,
    *, fts_schema: Optional[str] = None, fts_id_col: Optional[str] = None,
) -> tuple[str, list[str]]:
    """Build the SQL fragment that requires each acronym to be present.

    Two modes:
      * ``fts_schema``+``fts_id_col`` set → use the FTS index for the check
        (``AND fts_main_X.match_bm25(id, ?) IS NOT NULL``). 20x faster than
        ILIKE on a large content column because the index already tokenizes.
      * Otherwise → fall back to ``AND col ILIKE '%X%'``. Used when no FTS
        index is available for the table being filtered.

    Returns (sql_fragment, parameters) — empty when ``acronyms`` is empty.
    """
    if not acronyms:
        return "", []
    if fts_schema and fts_id_col:
        fragment = " ".join(
            f" AND {fts_schema}.match_bm25({fts_id_col}, ?) IS NOT NULL"
            for _ in acronyms
        )
        return fragment, list(acronyms)
    fragment = " ".join(f" AND {col} ILIKE ?" for _ in acronyms)
    params = [f"%{a}%" for a in acronyms]
    return fragment, params


# ---------------------------------------------------------------------------
# Modality queries
# ---------------------------------------------------------------------------


def _fts_chapter_search(query: str, limit: int) -> list[dict[str, Any]]:
    """BM25 search over chapter.content via the fts_main_chapter schema."""
    acro_clause, acro_params = _acronym_filter_clauses(
        _required_acronyms(query), "c.content",
        fts_schema="fts_main_chapter", fts_id_col="c.chapter_id",
    )
    rows = _CONN.execute(
        f"""
        SELECT c.chapter_id,
               fts_main_chapter.match_bm25(c.chapter_id, ?) AS score,
               b.title AS book_title,
               c.title AS chapter_title,
               substring(c.content, 1, ?) AS raw_prefix
          FROM chapter c
          JOIN book b ON c.book_id = b.book_id
         WHERE fts_main_chapter.match_bm25(c.chapter_id, ?) IS NOT NULL
           {acro_clause}
         ORDER BY score DESC
         LIMIT ?
        """,
        [query, EXCERPT_FETCH_CHARS, query, *acro_params, limit],
    ).fetchall()
    return [
        {
            "chapter_id": r[0],
            "score": float(r[1]),
            "book_title": _clean_book_title(r[2]),
            "chapter_title": r[3],
            "excerpt": _clean_excerpt(r[4]),
            "title_coverage": _title_token_coverage(query, r[3]),
            "full_title_match": _full_significant_title_match(query, r[3]),
        }
        for r in rows
    ]


def _vss_chapter_search(
    qvec: list[float], limit: int, *, query: str = "",
) -> list[dict[str, Any]]:
    """Cosine-distance search over chapter_embedding (HNSW-accelerated).

    ``query`` is the original free-text — used to extract acronym tokens
    that we then require in the candidate's content (post-filter, since
    embedding-only similarity will surface MLflow for 'CQRS' even though
    MLflow has no 'CQRS' string).
    """
    acro_clause, acro_params = _acronym_filter_clauses(
        _required_acronyms(query), "c.content",
        fts_schema="fts_main_chapter", fts_id_col="c.chapter_id",
    )
    rows = _CONN.execute(
        f"""
        SELECT c.chapter_id,
               array_cosine_distance(e.embedding, ?::FLOAT[384]) AS distance,
               b.title AS book_title,
               c.title AS chapter_title,
               substring(c.content, 1, ?) AS raw_prefix
          FROM chapter_embedding e
          JOIN chapter c USING (chapter_id)
          JOIN book    b ON c.book_id = b.book_id
         WHERE 1=1
           {acro_clause}
         ORDER BY distance ASC
         LIMIT ?
        """,
        [qvec, EXCERPT_FETCH_CHARS, *acro_params, limit],
    ).fetchall()
    return [
        {
            "chapter_id": r[0],
            # Convert distance → similarity for a uniform "higher is better" view.
            "score": 1.0 - float(r[1]),
            "book_title": _clean_book_title(r[2]),
            "chapter_title": r[3],
            "excerpt": _clean_excerpt(r[4]),
            "title_coverage": _title_token_coverage(query, r[3]),
            "full_title_match": _full_significant_title_match(query, r[3]),
        }
        for r in rows
    ]


def _query_concept_ids(query: str) -> list[int]:
    """Map a free-text query to concept_ids via lookup-only resolution.

    Tries the whole query first, then each whitespace-delimited token. No
    embedding stage, no concept creation — read-only. Order-preserving
    deduplication so the most specific match (the full phrase) ranks first.
    """
    assert _RESOLVER is not None
    seen: set[int] = set()
    out: list[int] = []
    candidates = [query] + [t for t in query.split() if t.strip()]
    for cand in candidates:
        cid = _RESOLVER.resolve_lookup_only(cand)
        if cid is not None and cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


def _graph_chapter_search(query: str, limit: int) -> list[dict[str, Any]]:
    """Graph signal: chapters that mention concepts named in the query.

    Uses concept_relation as the chapter↔concept link, filtered to
    source_type='chapter'. Ranking is concept-mention count: a chapter
    that touches multiple query concepts beats one that touches only
    one. Returns at most `limit` chapters.
    """
    cids = _query_concept_ids(query)
    if not cids:
        return []
    acro_clause, acro_params = _acronym_filter_clauses(
        _required_acronyms(query), "c.content",
        fts_schema="fts_main_chapter", fts_id_col="c.chapter_id",
    )

    placeholders = ",".join(["?"] * len(cids))
    rows = _CONN.execute(
        f"""
        WITH chapter_hits AS (
          SELECT cr.source_id AS chapter_id,
                 COUNT(DISTINCT
                   CASE WHEN cr.from_concept_id IN ({placeholders})
                        THEN cr.from_concept_id
                        WHEN cr.to_concept_id   IN ({placeholders})
                        THEN cr.to_concept_id
                   END
                 ) AS concept_hits,
                 COUNT(*) AS mention_count
            FROM concept_relation cr
           WHERE cr.source_type = 'chapter'
             AND (cr.from_concept_id IN ({placeholders})
                  OR cr.to_concept_id IN ({placeholders}))
          GROUP BY cr.source_id
        )
        SELECT h.chapter_id,
               h.concept_hits,
               h.mention_count,
               b.title AS book_title,
               c.title AS chapter_title,
               substring(c.content, 1, ?) AS raw_prefix
          FROM chapter_hits h
          JOIN chapter c ON c.chapter_id = h.chapter_id
          JOIN book    b ON c.book_id    = b.book_id
         WHERE 1=1
           {acro_clause}
         ORDER BY h.concept_hits DESC, h.mention_count DESC
         LIMIT ?
        """,
        [*cids, *cids, *cids, *cids, EXCERPT_FETCH_CHARS, *acro_params, limit],
    ).fetchall()
    return [
        {
            "chapter_id": r[0],
            "concept_hits": int(r[1]),
            "mention_count": int(r[2]),
            "book_title": _clean_book_title(r[3]),
            "chapter_title": r[4],
            "excerpt": _clean_excerpt(r[5]),
            # A normalized score for the merge step. Real scoring lands in 4.5.
            "score": float(r[1]) + 0.1 * float(r[2]),
            "title_coverage": _title_token_coverage(query, r[4]),
            "full_title_match": _full_significant_title_match(query, r[4]),
        }
        for r in rows
    ]


def _fts_doc_section_search(query: str, limit: int) -> list[dict[str, Any]]:
    """BM25 search over doc_section.content via fts_main_doc_section.

    Schema mirrors the chapter version but result rows carry kind='doc_section'
    and a doc_section_id (chapter_id is None) so the unified merger can hold
    both kinds. ``fts_main_doc_section`` only exists once Phase 4.4 has
    refreshed at least one source; if it's absent (greenfield catalog), we
    return an empty list rather than erroring.
    """
    if not _doc_section_fts_index_exists():
        return []
    acro_clause, acro_params = _acronym_filter_clauses(
        _required_acronyms(query), "s.content",
        fts_schema="fts_main_doc_section", fts_id_col="s.doc_section_id",
    )
    rows = _CONN.execute(
        f"""
        SELECT s.doc_section_id,
               fts_main_doc_section.match_bm25(s.doc_section_id, ?) AS score,
               src.name AS doc_source_name,
               s.heading_text,
               substring(s.content, 1, ?) AS raw_prefix
          FROM doc_section s
          JOIN doc_snapshot sn ON s.snapshot_id = sn.snapshot_id
          JOIN doc_source   src ON sn.doc_source_id = src.doc_source_id
         WHERE fts_main_doc_section.match_bm25(s.doc_section_id, ?) IS NOT NULL
           {acro_clause}
         ORDER BY score DESC
         LIMIT ?
        """,
        [query, EXCERPT_FETCH_CHARS, query, *acro_params, limit],
    ).fetchall()
    return [
        {
            "kind": "doc_section",
            "result_id": int(r[0]),
            "doc_section_id": int(r[0]),
            "chapter_id": None,
            "score": float(r[1]),
            "doc_source_name": r[2],
            "heading_text": r[3],
            "excerpt": _clean_excerpt(r[4]),
            "title_coverage": _title_token_coverage(query, _doc_title(r[2], r[3])),
            "full_title_match": _full_significant_title_match(query, r[3]),
        }
        for r in rows
    ]


def _vss_doc_section_search(
    qvec: list[float], limit: int, *, query: str = "",
) -> list[dict[str, Any]]:
    """Cosine-distance search over doc_section_embedding.

    ``query`` is the original free-text — used for acronym post-filter so
    semantic matches that don't contain required tokens (e.g., 'CQRS')
    don't surface."""
    acro_clause, acro_params = _acronym_filter_clauses(
        _required_acronyms(query), "s.content",
        fts_schema="fts_main_doc_section", fts_id_col="s.doc_section_id",
    )
    rows = _CONN.execute(
        f"""
        SELECT s.doc_section_id,
               array_cosine_distance(e.embedding, ?::FLOAT[384]) AS distance,
               src.name AS doc_source_name,
               s.heading_text,
               substring(s.content, 1, ?) AS raw_prefix
          FROM doc_section_embedding e
          JOIN doc_section s     USING (doc_section_id)
          JOIN doc_snapshot sn   ON s.snapshot_id = sn.snapshot_id
          JOIN doc_source   src  ON sn.doc_source_id = src.doc_source_id
         WHERE 1=1
           {acro_clause}
         ORDER BY distance ASC
         LIMIT ?
        """,
        [qvec, EXCERPT_FETCH_CHARS, *acro_params, limit],
    ).fetchall()
    return [
        {
            "kind": "doc_section",
            "result_id": int(r[0]),
            "doc_section_id": int(r[0]),
            "chapter_id": None,
            "score": 1.0 - float(r[1]),  # convert distance → similarity
            "doc_source_name": r[2],
            "heading_text": r[3],
            "excerpt": _clean_excerpt(r[4]),
            "title_coverage": _title_token_coverage(query, _doc_title(r[2], r[3])),
            "full_title_match": _full_significant_title_match(query, r[3]),
        }
        for r in rows
    ]


def _graph_doc_section_search(query: str, limit: int) -> list[dict[str, Any]]:
    """Concept-graph signal: doc_sections that mention concepts named in the query."""
    cids = _query_concept_ids(query)
    if not cids:
        return []
    acro_clause, acro_params = _acronym_filter_clauses(
        _required_acronyms(query), "s.content",
        fts_schema="fts_main_doc_section", fts_id_col="s.doc_section_id",
    )

    placeholders = ",".join(["?"] * len(cids))
    rows = _CONN.execute(
        f"""
        WITH section_hits AS (
          SELECT cr.source_id AS doc_section_id,
                 COUNT(DISTINCT
                   CASE WHEN cr.from_concept_id IN ({placeholders})
                        THEN cr.from_concept_id
                        WHEN cr.to_concept_id   IN ({placeholders})
                        THEN cr.to_concept_id
                   END
                 ) AS concept_hits,
                 COUNT(*) AS mention_count
            FROM concept_relation cr
           WHERE cr.source_type = 'doc_section'
             AND (cr.from_concept_id IN ({placeholders})
                  OR cr.to_concept_id IN ({placeholders}))
          GROUP BY cr.source_id
        )
        SELECT h.doc_section_id, h.concept_hits, h.mention_count,
               src.name AS doc_source_name, s.heading_text,
               substring(s.content, 1, ?) AS raw_prefix
          FROM section_hits h
          JOIN doc_section  s    ON s.doc_section_id = h.doc_section_id
          JOIN doc_snapshot sn   ON s.snapshot_id = sn.snapshot_id
          JOIN doc_source   src  ON sn.doc_source_id = src.doc_source_id
         WHERE 1=1
           {acro_clause}
         ORDER BY h.concept_hits DESC, h.mention_count DESC
         LIMIT ?
        """,
        [*cids, *cids, *cids, *cids, EXCERPT_FETCH_CHARS, *acro_params, limit],
    ).fetchall()
    return [
        {
            "kind": "doc_section",
            "result_id": int(r[0]),
            "doc_section_id": int(r[0]),
            "chapter_id": None,
            "concept_hits": int(r[1]),
            "mention_count": int(r[2]),
            "doc_source_name": r[3],
            "heading_text": r[4],
            "excerpt": _clean_excerpt(r[5]),
            "score": float(r[1]) + 0.1 * float(r[2]),
            "title_coverage": _title_token_coverage(query, _doc_title(r[3], r[4])),
            "full_title_match": _full_significant_title_match(query, r[4]),
        }
        for r in rows
    ]


def _api_url_patterns() -> tuple[str, ...]:
    return tuple(ranking._PAGE_KINDS["api_reference"]["url"])


def _api_doc_section_search(query: str, limit: int) -> list[dict[str, Any]]:
    """API-reference modality: BM25 restricted to API reference pages, only
    for queries that ask about an API ("REST API", "endpoint", "request").

    Guides outnumber API pages and share their vocabulary, so a question
    like "install cluster libraries with the REST API" fills every general
    modality with guides and the matching endpoint page never reaches the
    ranker. This bucket gives the API pages their own seats in the pool;
    the ranker still decides the order.
    """
    if "api_reference" not in ranking.query_intents(query):
        return []
    if not _doc_section_fts_index_exists():
        return []
    pats = _api_url_patterns()
    if not pats:
        return []
    like = " OR ".join(["lower(src.identifier) LIKE ?"] * len(pats))
    rows = _CONN.execute(
        f"""
        SELECT s.doc_section_id,
               fts_main_doc_section.match_bm25(s.doc_section_id, ?) AS score,
               src.name AS doc_source_name,
               s.heading_text,
               substring(s.content, 1, ?) AS raw_prefix
          FROM doc_section s
          JOIN doc_snapshot sn ON s.snapshot_id = sn.snapshot_id
          JOIN doc_source   src ON sn.doc_source_id = src.doc_source_id
         WHERE ({like})
           AND fts_main_doc_section.match_bm25(s.doc_section_id, ?) IS NOT NULL
         ORDER BY score DESC
         LIMIT ?
        """,
        [query, EXCERPT_FETCH_CHARS, *[f"%{p}%" for p in pats], query, limit],
    ).fetchall()
    return [
        {
            "kind": "doc_section",
            "result_id": int(r[0]),
            "doc_section_id": int(r[0]),
            "chapter_id": None,
            "score": float(r[1]),
            "doc_source_name": r[2],
            "heading_text": r[3],
            "excerpt": _clean_excerpt(r[4]),
            "title_coverage": _title_token_coverage(query, _doc_title(r[2], r[3])),
            "full_title_match": _full_significant_title_match(query, r[3]),
        }
        for r in rows
    ]


def _doc_section_fts_index_exists() -> bool:
    """True if the doc_section FTS index has been built (any refresh ran)."""
    row = _CONN.execute(
        "SELECT 1 FROM information_schema.schemata "
        " WHERE schema_name = 'fts_main_doc_section' LIMIT 1"
    ).fetchone()
    return row is not None


def _normalize_chapter_row(row: dict[str, Any]) -> dict[str, Any]:
    """Add unified (kind, result_id) keys to a chapter modality result row."""
    out = dict(row)
    out.setdefault("kind", "chapter")
    out.setdefault("result_id", row["chapter_id"])
    out.setdefault("doc_section_id", None)
    return out


def _rrf_merge(
    buckets: dict[str, list[dict[str, Any]]], limit: int
) -> list[dict[str, Any]]:
    """Merge per-modality result lists with reciprocal rank fusion.

    Keys on (kind, result_id) so chapter and doc_section results compete in
    the same ranked list. Modalities contribute 1/(k + rank) equally. The
    fusion formula is a placeholder until the real scoring engine lands in
    Prompt 4.5.
    """
    fused: dict[tuple[str, int], dict[str, Any]] = {}
    for modality, results in buckets.items():
        for rank, row in enumerate(results):
            kind = row.get("kind", "chapter")
            rid = row.get("result_id", row.get("chapter_id") or row.get("doc_section_id"))
            if rid is None:
                continue
            key = (kind, int(rid))
            contribution = 1.0 / (RRF_K + rank + 1)
            entry = fused.get(key)
            if entry is None:
                entry = {
                    "kind": kind,
                    "result_id": int(rid),
                    "chapter_id": row.get("chapter_id"),
                    "doc_section_id": row.get("doc_section_id"),
                    "book_title": row.get("book_title"),
                    "chapter_title": row.get("chapter_title"),
                    "doc_source_name": row.get("doc_source_name"),
                    "heading_text": row.get("heading_text"),
                    "excerpt": row.get("excerpt"),
                    "title_coverage": float(row.get("title_coverage") or 0.0),
                    "full_title_match": bool(row.get("full_title_match")),
                    "rrf_score": 0.0,
                    "modalities": [],
                    "modality_scores": {},
                }
                fused[key] = entry
            else:
                # Same result hit by multiple modalities — keep the highest
                # title_coverage observed (any modality might compute it).
                tc = float(row.get("title_coverage") or 0.0)
                if tc > entry["title_coverage"]:
                    entry["title_coverage"] = tc
                # full_title_match is OR'd across modalities (any modality
                # spotting a full match means the result has one).
                if row.get("full_title_match"):
                    entry["full_title_match"] = True
            entry["rrf_score"] += contribution
            entry["modalities"].append(modality)
            entry["modality_scores"][modality] = row.get("score")

    merged = sorted(fused.values(), key=lambda e: e["rrf_score"], reverse=True)
    return merged[:limit]


# ---------------------------------------------------------------------------
# FastMCP wiring
# ---------------------------------------------------------------------------

mcp = FastMCP(
    "mypub-kb",
    instructions=(
        "myPub knowledge base: hybrid retrieval over ~540 technical eBooks. "
        "search_chapters fans out BM25, vector, and concept-graph queries; "
        "compare_concept_across_authors and find_prerequisites read the "
        "concept graph directly."
    ),
)


DEFAULT_INTERACTIVE_PROFILE = "balanced_interactive"


# Below this BM25 the FTS hit is too weak to be confident — typically just
# one or two generic shared tokens. Calibrated against observed scores:
# strong topical matches land at BM25 5+, medium at 3–5, weak at <2.5.
THIN_BM25_THRESHOLD = 2.5


def _max_bm25(*buckets: list[dict[str, Any]]) -> float:
    """Return the highest score across one or more FTS modality buckets."""
    best = 0.0
    for b in buckets:
        for r in b:
            s = r.get("score") or 0.0
            if s > best:
                best = float(s)
    return best


def _has_unknown_library_terms(
    query: str, prelim_response: dict[str, Any],
) -> bool:
    """True if the query contains library-shaped tokens that the corpus
    doesn't recognize.

    Pattern B fix: graph signal alone isn't a reliable "we know this topic"
    indicator. ``_query_concept_ids`` falls back to per-token resolution,
    so generic tokens in a novel-library query (LangGraph, Marimo, Terraform)
    will resolve common words like "state", "machine", "workflow" and
    surface tangential graph hits — suppressing thin-retrieval and
    blocking discovery.

    The reliable signal is ``ConceptGapDetector``: it identifies tokens
    that LOOK like library names (capitalized, or contain digits / dots /
    hyphens / underscores) AND don't resolve to any concept AND don't
    appear in retrieval results. Cheap — just regex + a resolver lookup
    per candidate token, no network calls.
    """
    assert _RESOLVER is not None
    detector = discovery.ConceptGapDetector(_RESOLVER)
    return bool(detector.detect(query, prelim_response))


def _is_thin_retrieval(
    fts_chapter: list[dict[str, Any]], fts_section: list[dict[str, Any]],
    graph_chapter: list[dict[str, Any]], graph_section: list[dict[str, Any]],
) -> bool:
    """True when keyword + concept-graph signals are too weak to confidently
    answer — triggers auto-discovery.

    Two cases qualify as thin:

      1. **All buckets empty** — corpus literally returned nothing on FTS or
         the concept graph for any of the query terms.
      2. **Quality-thin** — both graph buckets are empty AND the strongest
         FTS BM25 across chapter + doc_section is below
         ``THIN_BM25_THRESHOLD``. This catches the case where novel terms
         (LangGraph, Marimo, Terraform) get tangential matches because BM25
         finds any chapter mentioning a single shared token. Without this
         check, ANY weak match suppresses discovery and the system
         confidently presents an irrelevant primary result.

    Graph signal carrying real concept hits is treated as enough evidence
    to NOT trigger discovery, regardless of FTS strength — the corpus
    knows about a related concept; further probing would just create
    duplicates.

    VSS deliberately excluded — HNSW always returns nearest-neighbor noise
    even for queries with no real corpus match. Letting VSS suppress
    discovery would mean the gap detector never fires on a fresh KB.
    """
    if not fts_chapter and not fts_section and not graph_chapter and not graph_section:
        return True
    # Case 2: graph is silent on this topic AND FTS is weak.
    if not graph_chapter and not graph_section:
        if _max_bm25(fts_chapter, fts_section) < THIN_BM25_THRESHOLD:
            return True
    return False


def _run_modality_fanout(query: str, qvec: list[float]):
    """Helper: fan out to all nine modality functions and normalize chapter rows.

    Extracted from search_chapters so the auto-discovery re-retrieval path
    can call it again without copy-pasting the per-modality call list.
    """
    fts_chapter = [_normalize_chapter_row(r)
                   for r in _fts_chapter_search(query, PER_MODALITY_LIMIT)]
    vss_chapter = [_normalize_chapter_row(r)
                   for r in _vss_chapter_search(qvec, PER_MODALITY_LIMIT, query=query)]
    graph_chapter = [_normalize_chapter_row(r)
                     for r in _graph_chapter_search(query, PER_MODALITY_LIMIT)]
    fts_section = _fts_doc_section_search(query, PER_MODALITY_LIMIT)
    vss_section = _vss_doc_section_search(qvec, PER_MODALITY_LIMIT, query=query)
    graph_section = _graph_doc_section_search(query, PER_MODALITY_LIMIT)
    title_chapter = [_normalize_chapter_row(r)
                     for r in _title_chapter_search(query, PER_MODALITY_LIMIT)]
    title_section = _title_doc_section_search(query, PER_MODALITY_LIMIT)
    api_section = _api_doc_section_search(query, PER_MODALITY_LIMIT)
    return (fts_chapter, vss_chapter, graph_chapter,
            fts_section, vss_section, graph_section,
            title_chapter, title_section, api_section)


def _scored_to_dict(s: "ranking.ScoredResult") -> dict[str, Any]:
    """Flatten a ScoredResult into a JSON-friendly dict for the MCP envelope."""
    return {
        "kind": s.result.get("kind"),
        "result_id": s.result.get("result_id"),
        "chapter_id": s.result.get("chapter_id"),
        "doc_section_id": s.result.get("doc_section_id"),
        "book_title": s.result.get("book_title"),
        "chapter_title": s.result.get("chapter_title"),
        "doc_source_name": s.result.get("doc_source_name"),
        "heading_text": s.result.get("heading_text"),
        "excerpt": s.result.get("excerpt"),
        "rrf_score": s.result.get("rrf_score"),
        "modalities": s.result.get("modalities"),
        "modality_scores": s.result.get("modality_scores"),
        "title_coverage": s.result.get("title_coverage"),
        "full_title_match": s.result.get("full_title_match"),
        "combined_score": s.combined,
        "components": {
            "recency": s.components.recency,
            "doc_alignment": s.components.doc_alignment,
            "relevance": s.components.relevance,
            "corroboration": s.components.corroboration,
            "authority": s.components.authority,
        },
    }


@mcp.tool
@_release_catalog
def search_chapters(
    query: str, mode: str = "interactive", limit: int = 10,
    weight_profile: str = DEFAULT_INTERACTIVE_PROFILE,
    auto_discover: bool = True,
    selection_strategy: Optional[str] = None,
) -> dict[str, Any]:
    """Hybrid search across book chapters and live doc sections.

    Args:
        query: Free-text search query.
        mode: 'interactive' returns the §8.1 {primary, corroborations,
            conflicts} shape with per-modality buckets and full component
            scores. 'generation' returns the §8.2 selection-strategy shape:
            a curated ``selected`` list plus ``dropped`` provenance for §8.6.
        limit: Maximum number of results to return after scoring.
            Corroborations and conflicts each cap at 5 in interactive mode.
        weight_profile: Name of a profile in ranking.WEIGHT_PROFILES.
            Defaults to ``currency_critical_interactive``. Use
            ``foundational_interactive`` for queries about timeless concepts
            where authority and corroboration matter more than recency.
        selection_strategy: Generation-mode only. One of
            ``recent_doc_anchored`` (drops chapters contradicted by current
            docs), ``consensus_synthesis`` (keeps corroborated material),
            ``authority_pick`` (top-1 by authority component). When omitted
            in generation mode, returns the unfiltered combined-score-sorted
            ranking — useful for downstream pipelines that pick their own
            strategy. Ignored in interactive mode.

    Returns:
        Dict per the §8.1 spec for interactive mode, or a
        ``{query, mode, weight_profile, selection_strategy, results, dropped}``
        shape for generation mode.
    """
    _bootstrap()
    if mode not in ("interactive", "generation"):
        raise ValueError(
            f"mode must be 'interactive' or 'generation', got {mode!r}"
        )
    if selection_strategy is not None:
        if mode != "generation":
            raise ValueError(
                "selection_strategy is only valid when mode='generation'"
            )
        if selection_strategy not in ranking.SELECTION_STRATEGIES:
            raise ValueError(
                f"selection_strategy must be one of "
                f"{list(ranking.SELECTION_STRATEGIES)}; got {selection_strategy!r}"
            )
    if limit <= 0:
        raise ValueError("limit must be positive")
    if weight_profile not in ranking.WEIGHT_PROFILES:
        raise ValueError(
            f"weight_profile must be one of {sorted(ranking.WEIGHT_PROFILES)}; "
            f"got {weight_profile!r}"
        )

    qvec = _embed(query)
    (fts_chapter, vss_chapter, graph_chapter,
     fts_section, vss_section, graph_section,
     title_chapter, title_section, api_section) = _run_modality_fanout(query, qvec)

    # Auto-discovery fires under two conditions (Phase 4.5b + Pattern B):
    #   (a) Retrieval is thin — FTS + graph too weak to confidently answer
    #       (corpus genuinely doesn't have the topic).
    #   (b) The query has library-shaped tokens the corpus doesn't recognize
    #       (LangGraph, Marimo, Terraform) — even when retrieval found
    #       tangential matches on generic tokens like "state" / "workflow".
    #
    # Both feed the same orchestrator; ConceptGapDetector inside it will
    # decide which terms are worth probing.
    discovery_outcomes: list[dict[str, Any]] = []
    prelim = {"results": fts_chapter + fts_section + vss_chapter + vss_section}
    if auto_discover and (
        _is_thin_retrieval(fts_chapter, fts_section, graph_chapter, graph_section)
        or _has_unknown_library_terms(query, prelim)
    ):
        discovery_outcomes = _run_auto_discovery(query, prelim)
        if any(o.get("decision") == "ingested" for o in discovery_outcomes):
            # Refresh fan-out against the freshly-ingested data. _CONN was
            # already swapped back to RO inside the writer context, so the
            # new doc_section rows are visible.
            (fts_chapter, vss_chapter, graph_chapter,
             fts_section, vss_section, graph_section,
             title_chapter, title_section, api_section) = _run_modality_fanout(query, qvec)

    # Merge across all nine buckets — RRF keys on (kind, result_id) so
    # chapter and doc_section rows can co-occur in the merged ranking.
    # We collect a wider pool than ``limit`` so the five-factor ranker can
    # promote a candidate that ranks lower on RRF but higher on combined
    # score (e.g., a recent, well-corroborated, high-authority result that
    # didn't quite win the keyword fight). Final truncation to ``limit``
    # happens AFTER scoring.
    scoring_pool = max(limit, limit * SCORING_POOL_MULTIPLIER)
    merged = _rrf_merge(
        {
            "fts_chapter": fts_chapter, "vss_chapter": vss_chapter,
            "graph_chapter": graph_chapter,
            "fts_doc_section": fts_section, "vss_doc_section": vss_section,
            "graph_doc_section": graph_section,
            "title_chapter": title_chapter, "title_doc_section": title_section,
            "api_doc_section": api_section,
        },
        limit=scoring_pool,
    )
    # Collapse chapter rows that share book + content prefix (Phase 1 splitter
    # bug — see _dedupe_by_content). Doc_section rows pass through unchanged.
    merged = _dedupe_by_content(merged)

    # Phase 4.5: feed the merged set through the ranking engine. RRF score
    # becomes the relevance component; recency / doc_alignment / corroboration
    # / authority are looked up per-result and combined under the chosen
    # weight profile.
    weights = ranking.WEIGHT_PROFILES[weight_profile]
    intents = ranking.query_intents(query)
    years = ranking.query_years(query)
    for r in merged:
        r["query_intents"] = intents
        r["query_years"] = years

    if mode == "generation":
        gen_ranker = ranking.GenerationRanker(_CONN, weights, top_k=limit)
        if selection_strategy is None:
            # No strategy specified — return the combined-score-sorted view
            # so downstream callers can pick their own filter. Same shape as
            # before to keep API compatibility for the no-strategy case.
            scored = []
            for r in merged:
                comps = ranking.compute_components_for_result(_CONN, r)
                scored.append(ranking.ScoredResult(
                    result=r, components=comps, combined=comps.combine(weights),
                ))
            scored.sort(key=ranking.rank_key, reverse=True)
            return {
                "query": query,
                "mode": mode,
                "weight_profile": weight_profile,
                "selection_strategy": None,
                "results": [_scored_to_dict(s) for s in scored[:limit]],
                "dropped": [],
            }

        # Strategy specified — let GenerationRanker apply the §8.3 selector
        # and surface dropped-source provenance for §8.6 auditability.
        gen_output = gen_ranker.select(merged, strategy=selection_strategy)
        return {
            "query": query,
            "mode": mode,
            "weight_profile": weight_profile,
            "selection_strategy": gen_output.strategy,
            "results": [_scored_to_dict(s) for s in gen_output.selected],
            "dropped": [
                {**_scored_to_dict(s), "drop_reason": reason}
                for s, reason in gen_output.dropped
            ],
        }

    # Interactive mode (§8.1): primary + corroborations + conflicts.
    interactive = ranking.InteractiveRanker(_CONN, weights).rank(merged)
    return {
        "query": query,
        "mode": mode,
        "weight_profile": weight_profile,
        "primary": _scored_to_dict(interactive.primary) if interactive.primary else None,
        "corroborations": [_scored_to_dict(s) for s in interactive.corroborations],
        "conflicts": [_scored_to_dict(s) for s in interactive.conflicts],
        "all_scored": [_scored_to_dict(s) for s in interactive.all_scored[:limit]],
        "by_modality": {
            "fts_chapter": fts_chapter[:limit],
            "vss_chapter": vss_chapter[:limit],
            "graph_chapter": graph_chapter[:limit],
            "fts_doc_section": fts_section[:limit],
            "vss_doc_section": vss_section[:limit],
            "graph_doc_section": graph_section[:limit],
        },
        "discovery": discovery_outcomes,
    }


def _run_auto_discovery(
    query: str, search_response: dict[str, Any],
) -> list[dict[str, Any]]:
    """Run AutoDiscoveryOrchestrator inside a Topology A writer context.

    Returns one summary dict per attempted query term so callers can surface
    what was probed, what got ingested, and what needs user disambiguation.
    Best-effort: if the RW writer can't open (another process holds it, disk
    error, etc.), logs the failure and returns an empty list so the search
    still completes against the existing corpus.
    """
    assert _RESOLVER is not None
    summaries: list[dict[str, Any]] = []
    try:
        with _temporarily_open_writer() as rw_conn:
            # The orchestrator needs an RW connection (for the InlineIngester) and
            # a resolver (for the gap detector). Build a fresh resolver against the
            # writer connection — the module-level _RESOLVER is None right now
            # (cleared by _temporarily_open_writer entry).
            rw_resolver = EntityResolver(rw_conn, model=_MODEL)
            orchestrator = discovery.AutoDiscoveryOrchestrator(
                rw_conn, rw_resolver, embedder=_MODEL,
            )
            outcomes = orchestrator.run(query, search_response)
    except RuntimeError as e:
        LOG.warning("auto-discovery skipped (writer unavailable): %s", e)
        # _bootstrap will rebuild _CONN on the next call if the RO reopen
        # also failed inside the context manager.
        _bootstrap()
        return []
    for out in outcomes:
        summaries.append({
            "query_term": out.query_term,
            "decision": out.decision,
            "source": out.source,
            "doc_source_id": out.doc_source_id,
            "chosen_match": (
                {"name": out.chosen_match.name,
                 "identifier": out.chosen_match.identifier,
                 "description": out.chosen_match.description,
                 "score": out.chosen_match.score}
                if out.chosen_match else None
            ),
            "candidates": [
                {"name": m.name, "identifier": m.identifier,
                 "description": m.description, "score": m.score}
                for m in out.candidates
            ],
            "note": out.note,
        })
    return summaries


@mcp.tool
@_release_catalog
def disambiguate_discovery(
    source: str, identifier: str,
    display_name: Optional[str] = None,
    query_term: Optional[str] = None,
) -> dict[str, Any]:
    """Complete an ``asked_user`` discovery outcome by ingesting the user's pick.

    When ``search_chapters`` runs auto-discovery and the ConfidenceGate
    returns ``ambiguous`` (multiple candidate libraries / repos with similar
    scores), the response carries ``decision='asked_user'`` plus a
    ``candidates`` list. Use this tool to commit the user's choice to the
    catalog.

    Args:
        source: The probe source the candidate came from. One of
            ``context7``, ``deepwiki``, ``github`` — must match the
            ``source`` field of the asked_user outcome.
        identifier: The candidate's source-specific ID (e.g.,
            ``/duckdb/duckdb`` for Context7, ``redis/redis`` for DeepWiki).
            Pulled verbatim from the candidate's ``identifier`` field.
        display_name: Human-readable name to store in ``doc_source.name``.
            Defaults to ``identifier`` if not provided.
        query_term: Optional — the query term that triggered the original
            asked_user outcome. Logged to ``discovery_log`` for audit.

    Returns:
        ``{status, source, identifier, doc_source_id, snapshot_id,
        section_count}``. ``status`` is ``'ingested'`` on a successful
        new ingestion, ``'already_present'`` when the doc_source row
        already existed (idempotent re-call), or ``'error'`` with a
        ``message`` field on failure.
    """
    _bootstrap()
    if source not in discovery.DISCOVERY_AUTHORITY_DEFAULTS:
        raise ValueError(
            f"source must be one of "
            f"{sorted(discovery.DISCOVERY_AUTHORITY_DEFAULTS)}; got {source!r}"
        )
    if not identifier or not identifier.strip():
        raise ValueError("identifier must be non-empty")
    name = (display_name or identifier).strip()
    identifier = identifier.strip()

    try:
        with _temporarily_open_writer() as rw_conn:
            already_present = rw_conn.execute(
                "SELECT doc_source_id FROM doc_source "
                " WHERE source_type = ? AND identifier = ?",
                [source, identifier],
            ).fetchone()

            ingester = discovery.InlineIngester()
            doc_source_id = ingester.ingest(
                rw_conn,
                source=source, identifier=identifier,
                display_name=name, embedder=_MODEL,
            )
            if doc_source_id is None:
                discovery.log_discovery_event(
                    rw_conn,
                    query_term=query_term or identifier,
                    probe_source=source, probe_result="match",
                    match_count=1, top_match_name=name, top_match_score=None,
                    action_taken="discarded", doc_source_id=None,
                )
                return {
                    "status": "error",
                    "message": f"InlineIngester returned no doc_source_id for {source}/{identifier}",
                    "source": source, "identifier": identifier,
                }

            # Read back the latest snapshot for this source so the caller
            # knows what just got ingested.
            snap_row = rw_conn.execute(
                """
                SELECT snapshot_id,
                       (SELECT COUNT(*) FROM doc_section
                          WHERE snapshot_id = ds.snapshot_id) AS sections
                  FROM doc_snapshot ds
                 WHERE doc_source_id = ?
                 ORDER BY retrieved_at DESC, snapshot_id DESC
                 LIMIT 1
                """,
                [doc_source_id],
            ).fetchone()
            snapshot_id = int(snap_row[0]) if snap_row else None
            section_count = int(snap_row[1]) if snap_row else 0

            discovery.log_discovery_event(
                rw_conn,
                query_term=query_term or identifier,
                probe_source=source, probe_result="match",
                match_count=1, top_match_name=name, top_match_score=None,
                action_taken="ingested" if not already_present else "already_present",
                doc_source_id=doc_source_id,
            )
    except RuntimeError as e:
        LOG.warning("disambiguate_discovery: writer unavailable: %s", e)
        _bootstrap()
        return {
            "status": "error",
            "message": f"writer unavailable: {e}",
            "source": source, "identifier": identifier,
        }

    return {
        "status": "already_present" if already_present else "ingested",
        "source": source,
        "identifier": identifier,
        "display_name": name,
        "doc_source_id": doc_source_id,
        "snapshot_id": snapshot_id,
        "section_count": section_count,
    }


@mcp.tool
@_release_catalog
def compare_concept_across_authors(
    concept_name: str, limit_per_author: int = 2
) -> dict[str, Any]:
    """Show how different authors discuss a concept.

    Resolves `concept_name` to an existing concept (lookup-only — no new
    concepts are created). Then walks concept_relation (chapter sources
    only) → chapter → book → book_author → author and returns a
    per-author roll-up of chapters that discuss the concept.
    """
    _bootstrap()
    if not concept_name or not concept_name.strip():
        raise ValueError("concept_name must be non-empty")
    if limit_per_author <= 0:
        raise ValueError("limit_per_author must be positive")

    cid = _RESOLVER.resolve_lookup_only(concept_name)
    if cid is None:
        return {
            "concept": None,
            "found": False,
            "message": f"No concept matched {concept_name!r} via name or alias.",
            "by_author": [],
        }

    name = _CONN.execute(
        "SELECT name FROM concept WHERE concept_id = ?", [cid]
    ).fetchone()[0]

    rows = _CONN.execute(
        """
        WITH chapter_mentions AS (
          SELECT DISTINCT cr.source_id AS chapter_id
            FROM concept_relation cr
           WHERE cr.source_type = 'chapter'
             AND (cr.from_concept_id = ? OR cr.to_concept_id = ?)
        ),
        ranked AS (
          SELECT a.author_id,
                 a.name AS author_name,
                 b.book_id,
                 b.title AS book_title,
                 ch.chapter_id,
                 ch.title AS chapter_title,
                 substring(ch.content, 1, ?) AS raw_prefix,
                 ROW_NUMBER() OVER (
                     PARTITION BY a.author_id ORDER BY b.book_id, ch.chapter_id
                 ) AS rn
            FROM chapter_mentions cm
            JOIN chapter   ch ON ch.chapter_id = cm.chapter_id
            JOIN book      b  ON b.book_id    = ch.book_id
            JOIN book_author ba ON ba.book_id = b.book_id
            JOIN author    a  ON a.author_id  = ba.author_id
        )
        SELECT author_id, author_name, book_id, book_title,
               chapter_id, chapter_title, raw_prefix
          FROM ranked
         WHERE rn <= ?
         ORDER BY author_name, book_title, chapter_id
        """,
        [cid, cid, EXCERPT_FETCH_CHARS, limit_per_author],
    ).fetchall()

    by_author: dict[int, dict[str, Any]] = {}
    for author_id, author_name, book_id, book_title, ch_id, ch_title, raw_prefix in rows:
        excerpt = _clean_excerpt(raw_prefix)
        book_title = _clean_book_title(book_title)
        author_entry = by_author.setdefault(
            author_id,
            {"author_id": author_id, "author": author_name, "books": {}},
        )
        book_entry = author_entry["books"].setdefault(
            book_id,
            {"book_id": book_id, "title": book_title, "chapters": []},
        )
        book_entry["chapters"].append(
            {
                "chapter_id": ch_id,
                "title": ch_title,
                "excerpt": excerpt,
            }
        )

    # Flatten the inner book dicts into ordered lists.
    authors_out = []
    for entry in by_author.values():
        entry["books"] = list(entry["books"].values())
        authors_out.append(entry)
    authors_out.sort(key=lambda e: e["author"] or "")

    return {
        "concept": {"id": cid, "name": name},
        "found": True,
        "by_author": authors_out,
    }


@mcp.tool
@_release_catalog
def find_prerequisites(
    concept_name: str, max_depth: int = 5
) -> dict[str, Any]:
    """Walk REQUIRES edges from a concept to surface its prerequisites.

    Resolves `concept_name` to an existing concept (lookup-only). Then
    runs a recursive traversal over concept_relation filtered to
    relation_type='REQUIRES', up to `max_depth` hops. Returns
    prerequisite concepts with the shortest depth at which each was
    reached.
    """
    _bootstrap()
    if not concept_name or not concept_name.strip():
        raise ValueError("concept_name must be non-empty")
    if max_depth <= 0:
        raise ValueError("max_depth must be positive")

    cid = _RESOLVER.resolve_lookup_only(concept_name)
    if cid is None:
        return {
            "concept": None,
            "found": False,
            "message": f"No concept matched {concept_name!r} via name or alias.",
            "prerequisites": [],
        }

    name = _CONN.execute(
        "SELECT name FROM concept WHERE concept_id = ?", [cid]
    ).fetchone()[0]

    # Recursive CTE: shortest depth wins per concept_id. UNION (set, not all)
    # collapses duplicate (concept_id, depth) pairs; the GROUP BY at the end
    # keeps the smallest depth for each prerequisite concept.
    rows = _CONN.execute(
        """
        WITH RECURSIVE prereq(concept_id, depth) AS (
          SELECT to_concept_id, 1
            FROM concept_relation
           WHERE from_concept_id = ?
             AND relation_type   = 'REQUIRES'
          UNION
          SELECT cr.to_concept_id, p.depth + 1
            FROM concept_relation cr
            JOIN prereq p ON p.concept_id = cr.from_concept_id
           WHERE cr.relation_type = 'REQUIRES'
             AND p.depth < ?
        )
        SELECT MIN(p.depth) AS depth, c.concept_id, c.name, c.concept_type
          FROM prereq p
          JOIN concept c USING (concept_id)
         WHERE c.concept_id != ?
         GROUP BY c.concept_id, c.name, c.concept_type
         ORDER BY depth, c.name
        """,
        [cid, max_depth, cid],
    ).fetchall()

    return {
        "concept": {"id": cid, "name": name},
        "found": True,
        "max_depth": max_depth,
        "prerequisites": [
            {
                "depth": int(r[0]),
                "concept_id": r[1],
                "name": r[2],
                "concept_type": r[3],
            }
            for r in rows
        ],
    }


# ---------------------------------------------------------------------------
# Skills Factory MCP tools (Phase 5.4)
# ---------------------------------------------------------------------------


@mcp.tool
@_release_catalog
def generate_skills_prep(
    domain: str,
    package_name: Optional[str] = None,
    output_dir: Optional[str] = None,
    retrieval_limit: int = 12,
    max_depth: int = 3,
    max_neighborhood: int = 200,
    min_cluster_size: int = 3,
) -> dict[str, Any]:
    """Phase 5.4 step 1+2 — decompose, plan, and write per-Skill prompts.

    Call this first. The slash-command driver (``/kb-generate-skills``)
    then dispatches one Claude Code sub-agent per prompt. Each
    sub-agent reads ``prompt_skill_<id>.txt`` and writes
    ``result_skill_<id>.json``.

    Args:
        domain: Free-text domain string (e.g. "CDC with Databricks").
        package_name: Optional override; defaults to a slug of ``domain``.
        output_dir: Where to write the prompt manifest. Defaults to
            ``data/skill-runs/<package_name>/``.
        retrieval_limit: Top-N candidates per Skill for ranking.
        max_depth, max_neighborhood, min_cluster_size:
            Decomposition tunables — usually leave defaults.

    Returns:
        ``{package_name, domain, output_dir, n_skills, prompt_paths,
        result_paths, planned_skills, notes}``.
        ``planned_skills`` is a compact summary the slash command can
        render to the user when listing Skills to dispatch.
    """
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import skills_factory

    plan, prep = skills_factory.run_full_package(
        _CONN, _RESOLVER, domain,
        search_fn=search_chapters,
        package_name=package_name,
        output_dir=Path(output_dir) if output_dir else None,
        retrieval_limit=retrieval_limit,
        max_depth=max_depth,
        max_neighborhood=max_neighborhood,
        min_cluster_size=min_cluster_size,
    )
    planned_summary = [
        {
            "cluster_id": ps.proposed.cluster_id,
            "name": ps.proposed.suggested_name or ps.proposed.anchor_concept_name,
            "anchor": ps.proposed.anchor_concept_name,
            "strategy": ps.strategy,
            "strategy_rationale": ps.strategy_rationale,
            "folder_name": ps.folder_name,
            "n_concepts": len(ps.proposed.concept_ids),
            "requires_cluster_ids": list(ps.requires_cluster_ids),
            "references_cluster_ids": list(ps.references_cluster_ids),
        }
        for ps in plan.planned_skills
    ]
    return {
        "package_name": prep.package_name,
        "domain": prep.domain,
        "output_dir": prep.output_dir,
        "n_skills": prep.n_skills,
        "prompt_paths": prep.skill_prompt_paths,
        "result_paths": prep.skill_result_paths,
        "planned_skills": planned_summary,
        "package_folder_root": plan.folder_root,
        "notes": prep.notes,
    }


@mcp.tool
@_release_catalog
def generate_skills_process(output_dir: str) -> dict[str, Any]:
    """Phase 5.4 step 3 — ingest sub-agent results into the catalog.

    Reads ``<output_dir>/results/result_skill_<id>.json`` for every
    skill in the manifest, validates, and writes the Skill rows +
    full §8.6 provenance. Idempotent: re-running clears prior skills
    for the package and re-ingests fresh.

    Args:
        output_dir: Same path passed to ``generate_skills_prep``.

    Returns:
        ``{package_id, package_name, total, processed, missing,
        unparseable, skill_ids}``.
    """
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import skills_factory

    with _temporarily_open_writer() as rw_conn:
        summary = skills_factory.process_package(rw_conn, Path(output_dir))
        # Pull the package name once we have the id, before the writer
        # context closes.
        pkg_name = ""
        if summary.package_id is not None:
            row = rw_conn.execute(
                "SELECT name FROM skill_package WHERE package_id = ?",
                [summary.package_id],
            ).fetchone()
            if row:
                pkg_name = row[0]
    return {
        "package_id": summary.package_id,
        "package_name": pkg_name,
        "total": summary.total,
        "processed": summary.processed,
        "missing": summary.missing,
        "unparseable": summary.unparseable,
        "skill_ids": list(summary.skill_ids),
    }


@mcp.tool
@_release_catalog
def generate_skills_materialize(
    package_id: Optional[int] = None,
    package_name: Optional[str] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 5.4 step 4 — write SKILL.md files to disk.

    Walks the ``skill`` rows for the package and writes one
    ``SKILL.md`` per skill plus a ``_provenance.json`` audit file.
    Also writes a package-level ``_package.md`` summary.

    Args:
        package_id, package_name: Identify the package. Provide one.
        output_root: Where the package folder goes. Defaults to
            ``data/generated-packages/``.
        overwrite: When False, skip existing files and report them.

    Returns:
        ``{package_id, package_name, output_root, skill_md_paths,
        provenance_paths, package_md_path}``.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import skills_factory

    report = skills_factory.materialize_package(
        _CONN,
        package_id=package_id, package_name=package_name,
        output_root=output_root, overwrite=overwrite,
    )
    return {
        "package_id": report.package_id,
        "package_name": report.package_name,
        "output_root": report.output_root,
        "skill_md_paths": report.skill_md_paths,
        "provenance_paths": report.provenance_paths,
        "package_md_path": report.package_md_path,
    }


@mcp.tool
@_release_catalog
def eval_skills_routing(
    package_id: int,
    queries_per_skill: int = 5,
) -> dict[str, Any]:
    """Phase 5.5 — proxy eval for trigger-routing accuracy.

    For the package, synthesize per-Skill eval queries from the Skill
    name + concept-graph signals, embed them with the project's
    sentence-transformers model, and rank every Skill description by
    cosine similarity. Returns recall@1, recall@3, and MRR — overall
    and per-Skill — plus per-query detail for failure diagnosis.

    This is a *proxy* for what Claude Code's trigger router does at
    runtime; high scores here are necessary but not sufficient for
    real routing quality. Treat <0.7 recall@1 as a red flag and walk
    the per-Skill table to find which Skill's description is muddy.

    Args:
        package_id: The skill_package row to evaluate.
        queries_per_skill: Synthesized queries per Skill (default 5).

    Returns:
        ``{package_id, package_name, n_skills, overall: {recall_at_1,
        recall_at_3, mrr, n_queries}, per_skill: {<id>: {...}},
        per_query: [...], notes: [...]}``.
    """
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import skills_eval

    assert _MODEL is not None, "_bootstrap() must run first"

    def _embed(texts: list[str]) -> list[list[float]]:
        vecs = _MODEL.encode(texts, convert_to_numpy=True)
        return [v.astype("float32").tolist() for v in vecs]

    report = skills_eval.run_routing_eval(
        _CONN, package_id,
        queries_per_skill=queries_per_skill,
        embed_fn=_embed,
    )
    return skills_eval.report_to_dict(report)


@mcp.tool
@_release_catalog
def generate_concept_map(
    concept: str,
    depth: int = 2,
    max_nodes: int = 60,
    relation_filter: Optional[list[str]] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 7.2 — generate a Concept Neighborhood Map package.

    Produces a Mermaid + Graphviz DOT visualization of a concept's
    k-hop graph neighborhood. Nodes are colored by source-type
    coverage (book chapter / doc section / procedure-only); edges
    are styled by relation type (REQUIRES, EXTENDS, CONTRASTS_WITH,
    IMPLEMENTS, CITES). Useful for orienting on an unfamiliar topic
    or embedding in design docs.

    Fully deterministic — no sub-agent dispatch. Runs end-to-end in
    one call.

    Args:
        concept: Seed concept name. Resolved via EntityResolver
            (case-insensitive, alias-aware).
        depth: BFS depth in hops (default 2).
        max_nodes: Cap on neighborhood size (default 60). Larger
            neighborhoods are pruned to the highest-degree nodes
            within the radius.
        relation_filter: Optional subset of relation types to follow
            (default: all of REQUIRES, EXTENDS, CONTRASTS_WITH,
            IMPLEMENTS, CITES). Pass e.g. ["REQUIRES", "EXTENDS"]
            for a learning-prerequisites view.
        output_root: Where to write the package folder
            (default ``data/generated-packages/``).
        overwrite: When False, skip files that already exist.

    Returns:
        ``{package_id, package_name, output_root, n_nodes, n_edges,
        pruned_node_count, file_paths, validation_issues, notes}``.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import concept_map

    gen = concept_map.make_concept_map_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, concept,
            depth=depth, max_nodes=max_nodes,
            relation_filter=relation_filter,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "output_root": output_root,
                "validation_issues": [
                    {"severity": i.severity, "message": i.message,
                     "unit": i.unit_logical_key}
                    for i in issues
                ],
                "notes": list(report.notes),
            }
        # Pull metadata back for the response.
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id],
        ).fetchone()
        n_nodes = rw_conn.execute(
            "SELECT COUNT(*) FROM generated_unit WHERE package_id = ?",
            [package_id],
        ).fetchone()[0]
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "output_root": output_root,
        "n_nodes": int(n_nodes),
        "depth": metadata.get("depth"),
        "pruned_node_count": metadata.get("pruned_node_count", 0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message,
             "unit": i.unit_logical_key}
            for i in issues
        ],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_learning_path(
    target: str,
    start: Optional[str] = None,
    max_depth: int = 4,
    max_concepts: int = 30,
    target_stage_size: int = 5,
    max_chapters_per_stage: int = 4,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 8 — generate a Learning Path package.

    Walks REQUIRES + EXTENDS edges backward from ``target`` to surface
    its prerequisite chain, groups concepts into ordered learning
    stages by depth, and assigns the strongest book chapters per
    stage. Optional ``start`` clips the path to material the user
    doesn't already know.

    Fully deterministic — no sub-agent dispatch. Output is a folder
    with ``_path.md`` overview and ``stage-N-<slug>/reading-list.md``
    per stage. Coverage gaps (concepts with zero book chapter
    coverage) are flagged inline.

    Args:
        target: Target concept name (e.g. "CDC Pipeline Design").
        start: Optional starting concept (already-known) to clip the
            path at. Pass None for the full prerequisite tree.
        max_depth: Cap on prerequisite chain length (default 6).
        target_stage_size: Target concepts per stage (3-7 typical).
        max_chapters_per_stage: Top-K chapters recommended per stage.
        output_root: Output folder root (default
            ``data/generated-packages/``).
        overwrite: When False, skip existing files.

    Returns:
        ``{package_id, package_name, output_root, n_stages, n_concepts,
        file_paths, validation_issues, notes}``.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import learning_path

    gen = learning_path.make_learning_path_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, target,
            start=start,
            max_depth=max_depth,
            max_concepts=max_concepts,
            target_size=target_stage_size,
            max_chapters=max_chapters_per_stage,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "output_root": output_root,
                "validation_issues": [
                    {"severity": i.severity, "message": i.message,
                     "unit": i.unit_logical_key}
                    for i in issues
                ],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id],
        ).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "output_root": output_root,
        "n_stages": metadata.get("n_stages", 0),
        "n_concepts": metadata.get("n_concepts", 0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message,
             "unit": i.unit_logical_key}
            for i in issues
        ],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_cheatsheet(
    subject: str,
    extends_depth: int = 1,
    max_per_section: int = 6,
    max_words: int = 1200,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 9.4 — generate a Cheatsheet package.

    Distills procedures linked to ``subject`` (and optional EXTENDS
    descendants) into a one-page reference: procedures grouped by
    category (CRUD, Configuration, Performance, Errors, Integration,
    Install, Operations, General), each entry showing the canonical
    steps as a code block, with a Gotchas section aggregating
    failure modes.

    Fully deterministic — no sub-agent dispatch. Best for subjects
    with substantial procedure coverage (≥10 procedures); the live
    catalog has 4,341 procedures so subjects like Delta Lake,
    LangChain, Apache Spark, Docker have ample material.

    Args:
        subject: Library, tool, or technology name. Resolved via
            EntityResolver.
        extends_depth: How far to walk EXTENDS to pull descendant
            concepts' procedures (default 1; e.g. for "Apache Spark"
            this includes Spark Structured Streaming, etc.).
        max_per_section: Procedures per category (default 6); keeps
            the page on one screen.
        max_words: Page-fit cap (default 1200 words); flagged as a
            warning if exceeded, not blocking.
        output_root: Output folder root.
        overwrite: When False, skip existing files.

    Returns:
        ``{package_id, package_name, output_root, n_procedures_total,
        n_clusters, file_paths, validation_issues, notes}``.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import cheatsheet

    gen = cheatsheet.make_cheatsheet_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, subject,
            extends_depth=extends_depth,
            max_per_section=max_per_section,
            max_words=max_words,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "output_root": output_root,
                "validation_issues": [
                    {"severity": i.severity, "message": i.message,
                     "unit": i.unit_logical_key}
                    for i in issues
                ],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id],
        ).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "output_root": output_root,
        "n_procedures_total": metadata.get("n_procedures_total", 0),
        "n_clusters": metadata.get("n_clusters", 0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message,
             "unit": i.unit_logical_key}
            for i in issues
        ],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_slide_deck(
    topic: str,
    duration_min: int = 30,
    audience: str = "engineers",
    n_insights: int = 3,
    thesis: Optional[str] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 9.5 — generate a Slide-deck Outline.

    Produces a talk skeleton: title / agenda / N insights × 3-6 slides /
    takeaways / Q&A. Each slide has ≤5 bullets (≤10 words each) plus
    presenter notes. Fully deterministic.

    Args:
        topic: Talk topic (e.g. "Change Data Capture", "Lakehouse Architecture").
        duration_min: Talk duration in minutes (default 30).
        audience: "engineers" | "executives" | "mixed".
        n_insights: Number of major insights/sections (default 3).
        thesis: Optional one-line thesis.
        output_root: Output folder root.
        overwrite: When False, skip existing files.

    Returns:
        ``{package_id, package_name, output_root, n_slides, n_insights,
        duration_min, audience, file_paths, validation_issues, notes}``.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import slide_deck

    gen = slide_deck.make_slide_deck_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, topic,
            duration_min=duration_min, audience=audience,
            n_insights=n_insights, thesis=thesis,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "output_root": output_root,
                "validation_issues": [
                    {"severity": i.severity, "message": i.message,
                     "unit": i.unit_logical_key}
                    for i in issues
                ],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id],
        ).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "output_root": output_root,
        "n_slides": metadata.get("n_slides", 0),
        "n_insights": metadata.get("n_insights", 0),
        "duration_min": metadata.get("duration_min"),
        "audience": metadata.get("audience"),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message,
             "unit": i.unit_logical_key}
            for i in issues
        ],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_pattern_catalog(
    domain: str,
    max_depth: int = 2,
    max_patterns: int = 30,
    max_anti_patterns: int = 20,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 11 — generate a Pattern + Anti-Pattern Catalog.

    Discovers Pattern-typed concepts in the domain neighborhood,
    groups them by IMPLEMENTS-target overlap (families), and surfaces
    CONTRASTS_WITH neighbors as anti-patterns. Per-pattern docs
    include When-To-Use / When-NOT-To-Use / References.

    Foundational for Phase 15 Project Bootstrap.

    Args:
        domain: Domain name (e.g. "resilience", "data ingestion",
            "domain modeling"). Resolved via EntityResolver.
        max_depth: BFS depth from domain seed (default 2).
        max_patterns: Cap on pattern count (default 30).
        max_anti_patterns: Cap on anti-pattern count (default 20).
        output_root: Output folder root.
        overwrite: When False, skip existing files.

    Returns:
        ``{package_id, package_name, output_root, n_patterns,
        n_families, n_anti_patterns, file_paths, validation_issues,
        notes}``.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import pattern_catalog

    gen = pattern_catalog.make_pattern_catalog_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, domain,
            max_depth=max_depth,
            max_patterns=max_patterns,
            max_anti_patterns=max_anti_patterns,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "output_root": output_root,
                "validation_issues": [
                    {"severity": i.severity, "message": i.message,
                     "unit": i.unit_logical_key}
                    for i in issues
                ],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id],
        ).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "output_root": output_root,
        "n_patterns": metadata.get("n_patterns", 0),
        "n_families": metadata.get("n_families", 0),
        "n_anti_patterns": metadata.get("n_anti_patterns", 0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message,
             "unit": i.unit_logical_key}
            for i in issues
        ],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_content_brief(
    topic: str,
    fmt: str = "blog",
    audience: str = "engineers",
    angle: Optional[str] = None,
    max_sources: int = 4,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 9.1-9.3 — generate a Content Brief.

    Produces the deterministic research skeleton for an article: outline +
    per-section anchor + ranked sources + angle hints (CONTRASTS_WITH
    positions to consider). The author fills in the prose.

    Args:
        topic: Article topic.
        fmt: "blog" | "talk" | "design-doc" | "chapter".
        audience: Target audience.
        angle: Optional one-line thesis.
        max_sources: Max sources per section (default 4).
        output_root: Output folder root.
        overwrite: When False, skip existing files.

    Returns:
        ``{package_id, package_name, output_root, n_sections,
        n_sources_total, fmt, audience, file_paths,
        validation_issues, notes}``.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import content_brief

    gen = content_brief.make_content_brief_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, topic,
            fmt=fmt, audience=audience, angle=angle, max_sources=max_sources,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "output_root": output_root,
                "validation_issues": [
                    {"severity": i.severity, "message": i.message,
                     "unit": i.unit_logical_key}
                    for i in issues
                ],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id],
        ).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "output_root": output_root,
        "n_sections": metadata.get("n_sections", 0),
        "n_sources_total": metadata.get("n_sources_total", 0),
        "fmt": metadata.get("format"),
        "audience": metadata.get("audience"),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message,
             "unit": i.unit_logical_key}
            for i in issues
        ],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_tutorial(
    target: str,
    level: str = "intermediate",
    max_depth: int = 4,
    max_concepts: int = 30,
    max_stages: int = 5,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 10 — generate a Tutorial.

    Walks prerequisites of ``target``, attaches one backing procedure
    per stage, and renders a sequenced exercise track. Each stage's
    exercise comes from a procedure in the corpus (parsed JSON steps);
    checkpoints derive from procedure post-conditions.

    Args:
        target: Tutorial target concept (what the learner builds toward).
        level: "beginner" | "intermediate" | "advanced".
        max_depth: Prerequisite chain depth cap.
        max_concepts: Cap on concepts pulled into the path.
        max_stages: Cap on stages in the final tutorial.
        output_root: Output folder root.
        overwrite: When False, skip existing files.

    Returns:
        ``{package_id, package_name, output_root, n_stages,
        n_unbacked_stages, level, file_paths, validation_issues, notes}``.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import tutorial

    gen = tutorial.make_tutorial_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, target,
            level=level, max_depth=max_depth, max_concepts=max_concepts,
            max_stages=max_stages,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "output_root": output_root,
                "validation_issues": [
                    {"severity": i.severity, "message": i.message,
                     "unit": i.unit_logical_key}
                    for i in issues
                ],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id],
        ).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "output_root": output_root,
        "n_stages": metadata.get("n_stages", 0),
        "n_unbacked_stages": metadata.get("n_unbacked_stages", 0),
        "level": metadata.get("level"),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message,
             "unit": i.unit_logical_key}
            for i in issues
        ],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_adr(
    question: str,
    max_options: int = 5,
    max_references: int = 4,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 12 — generate an Architecture Decision Record.

    Anchor + CONTRASTS_WITH neighbors become candidate options; per-
    option pros/cons heuristically derived from concept descriptions
    + ranked source excerpts.

    Args:
        question: Decision question. The question's anchor concept
            (e.g. "event sourcing" inside "Adopt event sourcing for
            billing service?") is resolved via EntityResolver.
        max_options: Cap on candidate options (default 5).
        max_references: Top-K chapters per option.

    Returns:
        ``{package_id, package_name, output_root, n_options,
        file_paths, validation_issues, notes}``.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import adr

    gen = adr.make_adr_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, question,
            max_options=max_options, max_references=max_references,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "output_root": output_root,
                "validation_issues": [
                    {"severity": i.severity, "message": i.message,
                     "unit": i.unit_logical_key}
                    for i in issues
                ],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id],
        ).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "output_root": output_root,
        "n_options": metadata.get("n_options", 0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message,
             "unit": i.unit_logical_key}
            for i in issues
        ],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_tech_assessment(
    title: str,
    candidates: list[str],
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 12 — generate a Tech Assessment (feature-matrix comparison).

    For each candidate, computes coverage metrics from the graph
    (chapter count, doc_section count, neighborhood size, procedure
    count) and a composite score. Renders a comparison matrix +
    per-candidate deep dives + a deterministic recommendation.

    Args:
        title: Assessment title (e.g. "Streaming engines").
        candidates: List of technology names (e.g.
            ["Kafka Streams", "Apache Flink", "Apache Spark"]).

    Returns:
        ``{package_id, package_name, output_root, n_candidates,
        winner, file_paths, validation_issues, notes}``.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import tech_assessment

    gen = tech_assessment.make_tech_assessment_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, title,
            candidates=candidates, title=title,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "output_root": output_root,
                "validation_issues": [
                    {"severity": i.severity, "message": i.message,
                     "unit": i.unit_logical_key}
                    for i in issues
                ],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id],
        ).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "output_root": output_root,
        "n_candidates": metadata.get("n_candidates", 0),
        "winner_concept_id": metadata.get("winner_concept_id"),
        "winner_score": metadata.get("winner_score"),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message,
             "unit": i.unit_logical_key}
            for i in issues
        ],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_quickstart(
    library: str,
    language_hint: Optional[str] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 18 — generate a Quickstart (install + hello-world + verify) artifact.

    First-contact artifact for a single library. Distinct from
    Cheatsheet (assumes you're already using it), Tutorial (sequenced
    multi-stage), Bootstrap (composed project scaffold).

    Args:
        library: Library name; resolved against doc_source.name (e.g.
            "pypdf", "Tokio", "Axum").
        language_hint: Optional nudge for code-block selection when
            the library has examples in multiple languages.

    Returns:
        ``{package_id, package_name, output_root, doc_source_id,
        doc_source_name, n_install_blocks, n_hello_blocks,
        n_verify_blocks, has_framing, file_paths, validation_issues,
        notes}``.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import quickstart

    gen = quickstart.make_quickstart_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, library,
            library=library, language_hint=language_hint,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "output_root": output_root,
                "validation_issues": [
                    {"severity": i.severity, "message": i.message,
                     "unit": i.unit_logical_key}
                    for i in issues
                ],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package "
            " WHERE package_id = ?",
            [package_id],
        ).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "output_root": output_root,
        "doc_source_id": metadata.get("doc_source_id"),
        "doc_source_name": metadata.get("doc_source_name"),
        "n_install_blocks": metadata.get("n_install_blocks", 0),
        "n_hello_blocks": metadata.get("n_hello_blocks", 0),
        "n_verify_blocks": metadata.get("n_verify_blocks", 0),
        "has_framing": metadata.get("has_framing", False),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message,
             "unit": i.unit_logical_key}
            for i in issues
        ],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_library_landscape(
    domain: str,
    candidates: Optional[list[str]] = None,
    jobs: Optional[list[str]] = None,
    max_candidates: int = 12,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 17 — generate a Library Landscape / Ecosystem Map.

    Spans M jobs-to-be-done × N candidates with editorial framing.
    Where Tech Assessment compares N candidates for ONE decision,
    Landscape spans multiple jobs and produces a discovery doc.

    Args:
        domain: Topic anchor (e.g. "PDF processing",
            "Rust async runtimes").
        candidates: Optional explicit library list. If None, top
            doc_sources are auto-discovered by concept-overlap with
            the domain anchor (ranked, capped at max_candidates).
        jobs: Optional jobs-to-be-done labels. If None, falls back to
            a single "Overview" job covering the domain anchor's
            neighborhood.
        max_candidates: Cap for auto-discovery (default 12).

    Returns:
        ``{package_id, package_name, output_root, n_candidates, n_jobs,
        file_paths, validation_issues, notes}``.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import library_landscape

    gen = library_landscape.make_library_landscape_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, domain,
            candidates=candidates, jobs=jobs,
            max_candidates=max_candidates,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "output_root": output_root,
                "validation_issues": [
                    {"severity": i.severity, "message": i.message,
                     "unit": i.unit_logical_key}
                    for i in issues
                ],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package "
            " WHERE package_id = ?",
            [package_id],
        ).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "output_root": output_root,
        "n_candidates": metadata.get("n_candidates", 0),
        "n_jobs": metadata.get("n_jobs", 0),
        "anchor_concept_ids": metadata.get("anchor_concept_ids", []),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message,
             "unit": i.unit_logical_key}
            for i in issues
        ],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_migration_guide(
    subject: str,
    max_depth: int = 1,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 13 — generate a Migration Guide.

    Walks alignment_edge rows of relation_type=CONTRADICTS in the
    subject's neighborhood. The catalog currently has 0 CONTRADICTS
    edges; the generator infrastructure is correct but produces an
    empty deliverable until alignment runs surface contradictions.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import migration_guide
    gen = migration_guide.make_migration_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, subject, max_depth=max_depth,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "validation_issues": [
                    {"severity": i.severity, "message": i.message}
                    for i in issues],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id]).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "n_diffs": metadata.get("n_diffs", 0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message} for i in issues],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_currency_report(
    scope: str = "all-sources",
    source_filter: Optional[str] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 13 — generate a Currency Report.

    Audits doc_snapshot freshness across all (or one) doc_source.
    Surfaces volatility per source.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import currency_report
    gen = currency_report.make_currency_report_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, scope,
            source_filter=source_filter,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "validation_issues": [
                    {"severity": i.severity, "message": i.message}
                    for i in issues],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id]).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "n_sources": metadata.get("n_sources", 0),
        "n_snapshots": metadata.get("n_snapshots", 0),
        "max_volatility": metadata.get("max_volatility", 0.0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message} for i in issues],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_dialog(
    topic: str,
    max_beats: int = 6,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 14 — generate a Dialog between Architect + Practitioner."""
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import dialog
    gen = dialog.make_dialog_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, topic,
            max_beats=max_beats,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {"package_id": -1,
                    "validation_issues": [
                        {"severity": i.severity, "message": i.message} for i in issues],
                    "notes": list(report.notes)}
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id]).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "n_beats": metadata.get("n_beats", 0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message} for i in issues],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_author_panel(
    panel_name: str,
    topics: list[str],
    characters: Optional[list[dict[str, Any]]] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 14 — generate an Author Panel debating per-topic positions
    across N≥2 characters.

    Args:
        panel_name: Title of the panel (e.g. "How to learn distributed systems").
        topics: List of topic concept names to score.
        characters: Optional N>2 character profiles. Each dict has:
            name, bio, preferred_relations, preferred_concept_types,
            preferred_era. Defaults to [Architect, Practitioner].
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import author_panel
    import character as char_mod
    chars = char_mod.parse_character_json(characters) if characters else None
    gen = author_panel.make_author_panel_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, panel_name,
            topics=topics, characters=chars, panel_name=panel_name,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {"package_id": -1,
                    "validation_issues": [
                        {"severity": i.severity, "message": i.message} for i in issues],
                    "notes": list(report.notes)}
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id]).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "n_characters": metadata.get("n_characters", 0),
        "n_topics": metadata.get("n_topics", 0),
        "max_spread": metadata.get("max_spread", 0.0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message} for i in issues],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_project_bootstrap(
    description: str,
    technologies: Optional[list[str]] = None,
    patterns: Optional[list[str]] = None,
    project_name: Optional[str] = None,
    stack: Optional[str] = None,
    profile: Optional[str] = None,
    plugin_path: Optional[str] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 15 — generate a Project Bootstrap scaffold.

    Composes Concept→Pattern→Procedure into a project tree with
    placeholder files + sub-agent prompts ready to dispatch. v1 ships
    the structural skeleton; sub-agent dispatch (to fill in real code)
    is the user's manual follow-up.

    Picks language-appropriate scaffolding (Cargo.toml for Rust,
    pyproject.toml for Python, pom.xml for Java, etc.). The stack is
    detected from the request keywords, or set explicitly via the
    ``stack`` argument. Falls back to a minimal generic skeleton when
    no signal is present — never a Python-by-default scaffold.

    Args:
        description: Project description / canonical request.
        technologies: List of technology names to include in the stack.
        patterns: List of pattern names to anchor the design.
        project_name: Output folder name (defaults to slug of description).
        stack: Optional explicit stack override. One of:
            ``python | rust | node | typescript | java | go | csharp |
            ruby | generic``. Aliases ``py / rs / js / ts / nodejs /
            golang / cs / dotnet / kotlin`` also accepted.
        profile: Optional project category, on top of the stack:
            ``databricks`` (Declarative Automation Bundle: pipeline + job +
            wheel), ``healthsim`` (project using the HealthSim plugin for
            synthetic test data), ``lexa`` (custom agent on the Lexa
            BioScience plugin), ``claude-plugin`` / ``mcp-server`` /
            ``mcp-app`` (routed to generate_plugin_scaffold /
            generate_mcp_server), or ``none``. Detected from the
            description when omitted.
        plugin_path: ``lexa`` only. Folder of the installed lexa-bioscience
            plugin (or a Lexa checkout). Defaults to ``$LEXA_PLUGIN_ROOT``,
            then Claude Code's plugin folders. Its skills and MCP tools are
            read at generation time and written into the agent.
    """
    # pylint: disable=import-outside-toplevel
    import bootstrap_profiles
    try:
        prof = bootstrap_profiles.detect_profile(description, profile)
    except ValueError as e:
        return {"package_id": -1, "validation_issues": [
            {"severity": "error", "message": str(e)}], "notes": []}
    if prof is not None and prof.delegate:
        return _route_bootstrap_profile(prof, description, technologies, patterns,
                                        project_name, stack, output_root, overwrite)

    output_root = _resolve_output_root(output_root)
    _bootstrap()
    import project_bootstrap
    gen = project_bootstrap.make_project_bootstrap_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, description,
            technologies=technologies, patterns=patterns,
            project_name=project_name, stack=stack,
            profile=prof.name if prof else "none", plugin_path=plugin_path,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {"package_id": -1,
                    "validation_issues": [
                        {"severity": i.severity, "message": i.message} for i in issues],
                    "notes": list(report.notes)}
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id]).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "n_elements": metadata.get("n_elements", 0),
        "n_files": metadata.get("n_files", 0),
        "stack": metadata.get("stack"),
        "profile": metadata.get("profile"),
        "profile_data": metadata.get("profile_data"),
        "stack_description": metadata.get("stack_description"),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message} for i in issues],
        "notes": list(report.notes),
    }


def _route_bootstrap_profile(prof: Any, description: str,
                             technologies: Optional[list[str]],
                             patterns: Optional[list[str]],
                             project_name: Optional[str], stack: Optional[str],
                             output_root: Optional[str], overwrite: bool) -> dict[str, Any]:
    """Hand a plugin / MCP server / MCP App request to the generator that owns it."""
    # pylint: disable=import-outside-toplevel
    language = "typescript" if (stack or "").lower() in ("ts", "typescript", "node", "js") \
        else "python"
    topics = list(technologies or []) + list(patterns or [])
    if prof.delegate == "plugin_scaffold":
        import plugin_scaffold
        wants_server = "mcp" in description.lower()
        out = _run_scaffold(plugin_scaffold.make_plugin_scaffold_generator(), description,
                            output_root, overwrite, plugin_name=project_name,
                            skill_topics=topics,
                            workflows=[] if (topics or wants_server) else ["Main workflow"],
                            mcp_server=wants_server,
                            language=language,
                            transport="stdio", tools=[], domain=None,
                            ui="mcp app" in description.lower(), hooks=False, author=None)
        routed = "generate_plugin_scaffold"
    else:
        import mcp_server_gen
        out = _run_scaffold(mcp_server_gen.make_mcp_server_generator(), description,
                            output_root, overwrite, server_name=project_name,
                            language=language, transport="stdio", tools=[],
                            domain=None, ui=prof.delegate == "mcp_app",
                            skill_topics=[], registry_namespace=None)
        routed = "generate_mcp_server"
    out["profile"] = prof.name
    out["routed_to"] = routed
    out["notes"] = [f"profile {prof.name!r}: built by {routed}; call it directly "
                    "for its full options (tools, domain, transport, hooks)"] + out["notes"]
    return out


@mcp.tool
@_release_catalog
def generate_refactoring_playbook(
    topic: str,
    max_findings: int = 12,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 15 — generate a Refactoring Playbook.

    Detects anti-patterns in the topic's neighborhood (Pattern-typed
    concepts with CONTRASTS_WITH neighbors) and pairs each with a
    refactor target plus available refactor procedures.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import refactoring_playbook
    gen = refactoring_playbook.make_refactoring_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, topic, max_findings=max_findings,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {"package_id": -1,
                    "validation_issues": [
                        {"severity": i.severity, "message": i.message} for i in issues],
                    "notes": list(report.notes)}
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id]).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "n_findings": metadata.get("n_findings", 0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message} for i in issues],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_curriculum(
    topic: str,
    n_weeks: int = 12,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Phase 16 — generate a multi-week Curriculum.

    Composes Learning Path stages → weeks. Adds tutorial activities
    starting week 2 and pattern catalogs in the last third of the
    schedule.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import curriculum
    gen = curriculum.make_curriculum_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, topic, n_weeks=n_weeks,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {"package_id": -1,
                    "validation_issues": [
                        {"severity": i.severity, "message": i.message} for i in issues],
                    "notes": list(report.notes)}
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id]).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "n_weeks": metadata.get("n_weeks", 0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message} for i in issues],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_integration_channel(
    scenario: str,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Healthcare interop — generate a Mirth Connect integration channel.

    For a healthcare data flow scenario, emits a Mirth Channel Manager-
    importable channel.xml + the JavaScript transformer + a sample
    input message. Supported scenarios: ehr-adt-to-lab,
    lab-result-to-ehr-fhir, claim-to-clearinghouse, imaging-study-ingest,
    adt-to-warehouse, adverse-event-to-regulator.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import integration_channel
    gen = integration_channel.make_integration_channel_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, scenario,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "validation_issues": [
                    {"severity": i.severity, "message": i.message}
                    for i in issues],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id]).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "scenario_key": metadata.get("scenario_key"),
        "source_type": metadata.get("source_type"),
        "destination_type": metadata.get("destination_type"),
        "n_citations": metadata.get("n_citations", 0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message} for i in issues],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_fhir_ig(
    use_case: str,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Healthcare interop — generate a FHIR Implementation Guide scaffold.

    For a use case (bulk-data-export | patient-summary | tumor-board |
    prior-auth | adverse-event), emits a buildable SUSHI/FSH IG repo:
    sushi-config.yaml + ig.ini + per-resource FSH profiles + ValueSet
    skeletons + extensions + JSON examples + pagecontent. Build with
    `sushi build && publisher.jar`.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import fhir_ig_scaffold
    gen = fhir_ig_scaffold.make_fhir_ig_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, use_case,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "validation_issues": [
                    {"severity": i.severity, "message": i.message}
                    for i in issues],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id]).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "use_case_key": metadata.get("use_case_key"),
        "fhir_version": metadata.get("fhir_version"),
        "n_resources": metadata.get("n_resources", 0),
        "n_value_sets": metadata.get("n_value_sets", 0),
        "n_extensions": metadata.get("n_extensions", 0),
        "n_citations": metadata.get("n_citations", 0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message} for i in issues],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_standards_translator(
    mapping: str,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Healthcare interop — generate a Standards Translator package.

    Maps a source healthcare standard to a target standard, e.g. "HL7v2
    ADT^A01 to FHIR Patient+Encounter", "X12 837P to FHIR Claim", "DICOM
    Series to FHIR ImagingStudy". Emits the field-by-field mapping table,
    a Python transformer skeleton (one TODO function per source element),
    and round-trip + spec-conformance test scaffolds. Citations from
    healthcare doc sources (HAPI FHIR, hl7apy, pyx12, pydicom, etc.)
    appear inline.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import standards_translator
    gen = standards_translator.make_standards_translator_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, mapping,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "validation_issues": [
                    {"severity": i.severity, "message": i.message}
                    for i in issues],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id]).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "mapping_key": metadata.get("mapping_key"),
        "source": metadata.get("source"),
        "target": metadata.get("target"),
        "n_fields": metadata.get("n_fields", 0),
        "n_citations": metadata.get("n_citations", 0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message} for i in issues],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_deid_bundle(
    dataset: str,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Healthcare interop — generate a De-identification Procedure Bundle.

    For a dataset shape (fhir | dicom | hl7v2 | clinical_trial), emits a
    HIPAA Safe-Harbor-mapped PHI element list, per-element rationale,
    runnable pipeline scaffold, audit trail template, and PHI-absence
    tests. Citations from healthcare doc sources (pydicom, DCMTK, HAPI
    HL7v2, Synthea, FHIR specs) appear inline.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import deid_bundle
    gen = deid_bundle.make_deid_bundle_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, dataset,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "validation_issues": [
                    {"severity": i.severity, "message": i.message}
                    for i in issues],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id]).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "dataset_type": metadata.get("dataset_type"),
        "n_phi_elements": metadata.get("n_phi_elements", 0),
        "n_citations": metadata.get("n_citations", 0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message} for i in issues],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_edi_roundtrip(
    txn_code: str,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Healthcare interop — generate an X12 EDI Round-Trip Test package.

    Emits synthetic spec-conformant fixtures (request + paired response
    where applicable) plus a Python parse/round-trip test. Pulls
    citations from the X12 doc sources in the catalog (pyx12, Ballerina
    EDI, Stedi). Supported codes: 270, 271, 834, 835, 837, 997, 999.
    """
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    # pylint: disable=import-outside-toplevel
    import edi_roundtrip
    gen = edi_roundtrip.make_edi_roundtrip_generator()
    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, txn_code,
            output_root=output_root, overwrite=overwrite,
        )
        if package_id == -1:
            return {
                "package_id": -1, "package_name": "",
                "validation_issues": [
                    {"severity": i.severity, "message": i.message}
                    for i in issues],
                "notes": list(report.notes),
            }
        meta = rw_conn.execute(
            "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
            [package_id]).fetchone()
    import json as _json
    metadata = _json.loads(meta[1]) if meta and meta[1] else {}
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else "",
        "txn_code": metadata.get("txn_code"),
        "paired_response": metadata.get("paired_response"),
        "n_citations": metadata.get("n_citations", 0),
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message} for i in issues],
        "notes": list(report.notes),
    }


# ---------------------------------------------------------------------------
# Agent Skills / MCP server / plugin scaffolds (2026-11)
# ---------------------------------------------------------------------------


def _run_scaffold(gen: Any, query: str, output_root: Optional[str],
                  overwrite: bool, **kwargs: Any) -> dict[str, Any]:
    """Shared runner for the three scaffold generators."""
    output_root = _resolve_output_root(output_root)
    _bootstrap()
    import json as _json  # pylint: disable=import-outside-toplevel

    with _temporarily_open_writer() as rw_conn:
        rw_resolver = EntityResolver(rw_conn, model=_MODEL)
        package_id, report, issues = gen.run_deterministic(
            rw_conn, rw_resolver, query, output_root=output_root,
            overwrite=overwrite, **kwargs,
        )
        meta = None
        if package_id != -1:
            meta = rw_conn.execute(
                "SELECT name, metadata_json FROM generated_package WHERE package_id = ?",
                [package_id],
            ).fetchone()
    return {
        "package_id": package_id,
        "package_name": meta[0] if meta else report.package_name,
        "output_root": output_root,
        "metadata": _json.loads(meta[1]) if meta and meta[1] else {},
        "file_paths": report.file_paths,
        "validation_issues": [
            {"severity": i.severity, "message": i.message, "unit": i.unit_logical_key}
            for i in issues
        ],
        "notes": list(report.notes),
    }


@mcp.tool
@_release_catalog
def generate_agent_skill(
    topic: str,
    title: Optional[str] = None,
    purpose: Optional[str] = None,
    max_procedures: int = 8,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Generate one Agent Skill (agentskills.io spec) from a KB concept.

    Writes ``<skill-name>/SKILL.md`` with a spec-valid ``name`` (slug that
    matches the folder) and a what-and-when ``description``, plus
    ``references/procedures.md``, ``references/concepts.md`` and
    ``references/sources.md`` for progressive disclosure. Also
    ``_validation.md`` (spec check) and ``_prompts/refine-skill.md`` for an
    optional subagent pass that rewrites the body as instructions.
    Deterministic.

    Args:
        topic: Concept to build the skill from (resolved via EntityResolver).
        title: Human title; its slug becomes the skill name. Defaults to the concept name.
        purpose: Extra "use when …" phrase for the description.
        max_procedures: Procedures to include (concept + EXTENDS children).
        output_root: Output folder root.
        overwrite: When False, skip existing files.
    """
    import agent_skill_gen  # pylint: disable=import-outside-toplevel

    return _run_scaffold(agent_skill_gen.make_agent_skill_generator(), topic,
                         output_root, overwrite, title=title, purpose=purpose,
                         max_procedures=max_procedures)


@mcp.tool
@_release_catalog
def generate_mcp_server(
    purpose: str,
    server_name: Optional[str] = None,
    language: str = "python",
    transport: str = "stdio",
    tools: Optional[list[str]] = None,
    domain: Optional[str] = None,
    ui: bool = False,
    skill_topics: Optional[list[str]] = None,
    registry_namespace: Optional[str] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Generate an MCP server skeleton for MCP 2026-07-28 and the v2 SDKs.

    Tool stubs come from ``tools`` (names), else from the procedures of the
    ``domain`` concept, else one example tool. Options: ``language``
    ``python`` (MCPServer; stdio or Streamable HTTP) or ``typescript``
    (McpServer + zod, stdio); ``ui=True`` makes the first tool an MCP App
    (``ui://`` view); ``skill_topics`` (python only) serves KB-built skills
    as ``skill://`` resources plus the Skills extension when the SDK has it.
    Also writes ``server.json`` (MCP Registry), ``.mcp.json``, a smoke test,
    README, ``_provenance.md`` (spec sections) and ``_validation.md``.

    Args:
        purpose: What the server is for (also its description).
        server_name: Kebab-case name; defaults to a slug of ``purpose``.
        language: ``python`` or ``typescript``.
        transport: ``stdio`` or ``http`` (python only).
        tools: Tool names to stub.
        domain: KB concept whose procedures become tool stubs.
        ui: Make the first tool an MCP App.
        skill_topics: KB concepts to ship as skills via the server.
        registry_namespace: e.g. ``io.github.<user>`` for server.json.
        output_root: Output folder root.
        overwrite: When False, skip existing files.
    """
    import mcp_server_gen  # pylint: disable=import-outside-toplevel

    return _run_scaffold(mcp_server_gen.make_mcp_server_generator(), purpose,
                         output_root, overwrite, server_name=server_name,
                         language=language, transport=transport, tools=tools or [],
                         domain=domain, ui=ui, skill_topics=skill_topics or [],
                         registry_namespace=registry_namespace)


@mcp.tool
@_release_catalog
def generate_plugin_scaffold(
    purpose: str,
    plugin_name: Optional[str] = None,
    skill_topics: Optional[list[str]] = None,
    workflows: Optional[list[str]] = None,
    mcp_server: bool = False,
    language: str = "python",
    transport: str = "stdio",
    tools: Optional[list[str]] = None,
    domain: Optional[str] = None,
    ui: bool = False,
    hooks: bool = False,
    author: Optional[str] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Generate a Claude Code plugin with Agent Skills and an optional MCP server.

    The package is a one-plugin local marketplace:
    ``.claude-plugin/marketplace.json`` + ``plugins/<name>/`` holding
    ``.claude-plugin/plugin.json``, ``skills/`` (one KB-built skill per
    ``skill_topics`` entry, plus user-invoked workflow skills with
    ``disable-model-invocation``), optional ``hooks/hooks.json``, and with
    ``mcp_server=True`` a ``servers/<name>/`` scaffold wired in through
    ``.mcp.json`` and ``${CLAUDE_PLUGIN_ROOT}``. Checked with
    ``claude plugin validate``.

    Args:
        purpose: What the plugin does (manifest description).
        plugin_name: Kebab-case name; defaults to a slug of ``purpose``.
        skill_topics: KB concepts to turn into skills.
        workflows: Titles of command-style skills to stub.
        mcp_server: Include an MCP server.
        language, transport, tools, domain, ui: MCP server options (see generate_mcp_server).
        hooks: Include an example PostToolUse hook.
        author: Manifest author name.
        output_root: Output folder root.
        overwrite: When False, skip existing files.
    """
    import plugin_scaffold  # pylint: disable=import-outside-toplevel

    return _run_scaffold(plugin_scaffold.make_plugin_scaffold_generator(), purpose,
                         output_root, overwrite, plugin_name=plugin_name,
                         skill_topics=skill_topics or [], workflows=workflows or [],
                         mcp_server=mcp_server, language=language, transport=transport,
                         tools=tools or [], domain=domain, ui=ui, hooks=hooks, author=author)


# ---------------------------------------------------------------------------
# Open Data Product generators (2026-11)
# ---------------------------------------------------------------------------


@mcp.tool
@_release_catalog
def generate_data_contract(
    table: str,
    ddl: Optional[str] = None,
    columns: Optional[list[str]] = None,
    platform: Optional[str] = None,
    location: Optional[str] = None,
    contract_name: Optional[str] = None,
    purpose: Optional[str] = None,
    domain: Optional[str] = None,
    owner: Optional[str] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Generate an ODCS v3.1.0 data contract for one existing table.

    Columns come from ``ddl`` (a CREATE TABLE statement) or ``columns``
    (short specs: ``"order_id bigint pk"``, ``"email string required -- login"``).
    Writes ``<name>.odcs.yaml`` with schema, quality rules implied by the
    columns (rows exist, keys unique, required not null), draft SLA
    properties marked TODO, a server block for the platform, team and
    support; plus README, a checklist from the KB's data-contract
    procedures, ``_validation.md`` (ODCS JSON Schema) and a fill-in prompt.
    Columns that look like personal data get ``classification: restricted``.

    Args:
        table: Table name or a short description of the dataset.
        ddl: CREATE TABLE statement (preferred: gives types, keys, NOT NULL).
        columns: Column specs when there's no DDL.
        platform: databricks | snowflake | bigquery | postgres | api | generic (detected if omitted).
        location: Dotted location (``catalog.schema.table``) or a path/URL for the server block.
        contract_name: Contract id/file name; defaults to the table name.
        purpose: One or two sentences on why the dataset exists.
        domain: Business domain.
        owner: Owning team.
        output_root: Output folder root.
        overwrite: When False, skip existing files.
    """
    import odcs_contract_gen  # pylint: disable=import-outside-toplevel

    return _run_scaffold(odcs_contract_gen.make_data_contract_generator(), table,
                         output_root, overwrite, ddl=ddl, columns=columns or [],
                         platform=platform, location=location, contract_name=contract_name,
                         purpose=purpose, domain=domain, owner=owner)


@mcp.tool
@_release_catalog
def generate_ui(
    request: str,
    product_path: Optional[str] = None,
    product: Optional[str] = None,
    ddl: Optional[str] = None,
    contract: Optional[str] = None,
    model_json: Optional[str] = None,
    metrics_sql: Optional[str] = None,
    tables: Optional[list[str]] = None,
    stack: str = "vite",
    base: str = "base",
    title: Optional[str] = None,
    app_name: Optional[str] = None,
    description: Optional[str] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Generate a working shadcn/ui app (dashboard, list + detail, form pages).

    Two input modes. ``data-product`` (``product_path``: an ODPS file or a
    /kb-dp-from-model package): an overview dashboard from the product KPIs and
    metric views (KPI cards, trend, breakdown) plus read-only list pages for the
    contract's tables. ``schema`` (``ddl``, ``contract`` or ``model_json``): a
    list page per table (Data Table + record sheet) with a "New" form (React
    Hook Form + zod); ``metrics_sql`` adds a dashboard. Writes ``ui-spec.json``
    (checked against its JSON Schema), an ``app-src/`` overlay, ``setup.sh``
    (shadcn init + add + npm install + copy; ``--build`` type-checks),
    ``design-notes.md`` citing shadcn docs and book chapters per region, and a
    refine prompt. Sample data is generated; restricted columns stay masked.

    Args:
        request: What the app is for (one sentence).
        product_path: ODPS product file or a folder with products/, contracts/, metrics/.
        product: Product id when the folder holds several.
        ddl: CREATE TABLE statements (text or a file path).
        contract: ODCS contract (YAML text or a file path).
        model_json: Databricks industry model.json path.
        metrics_sql: Metric view SQL (text or file path) for a dashboard in schema mode.
        tables: Limit to these tables.
        stack: vite (default) | nextjs.
        base: base (Base UI, default) | radix.
        title: App title. app_name: package/app folder name.
        description: One or two sentences on the app.
        output_root: Output folder root.
        overwrite: When False, skip existing files.
    """
    import ui_gen  # pylint: disable=import-outside-toplevel

    return _run_scaffold(ui_gen.make_ui_generator(), request, output_root, overwrite,
                         product_path=product_path, product=product, ddl=ddl,
                         contract=contract, model_json=model_json, metrics_sql=metrics_sql,
                         tables=tables or [], stack=stack, base=base, title=title,
                         app_name=app_name, description=description)


@mcp.tool
@_release_catalog
def generate_dp_portfolio(
    portfolio: str,
    products: list[str],
    use_cases: Optional[list[str]] = None,
    objectives: Optional[list[str]] = None,
    platform: Optional[str] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Turn product ideas into an ODPC catalog and an ODPG value graph.

    Entries are ``"Name: description"``; ``=>`` links an entry to what it
    uses: ``"Retention campaigns: target at-risk customers => Churn scores"``
    (use case → products), ``"Reduce churn: keep customers => Retention
    campaigns"`` (objective → use cases). Missing links mean "all"; missing
    use cases or objectives get defaults. Writes an ODPS draft and ODCS
    placeholder per product, ODPC fragments (product references, use cases,
    objectives + KPIs), the built ODPC catalog (when the SDK is installed),
    the ODPG graph, an ODPR validate recipe, a Makefile and
    ``_validation.md`` (SDK validate, odpc-build, odpg-analyze).

    Args:
        portfolio: Portfolio name (or a sentence describing it).
        products: Product ideas, ``"Name: description"``.
        use_cases: ``"Name: description => Product, Product"``.
        objectives: ``"Name: description => Use case, Use case"``.
        platform: Shapes each product's dataAccess (detected if omitted).
        output_root: Output folder root.
        overwrite: When False, skip existing files.
    """
    import odp_portfolio_gen  # pylint: disable=import-outside-toplevel

    return _run_scaffold(odp_portfolio_gen.make_dp_portfolio_generator(), portfolio,
                         output_root, overwrite, products=products, use_cases=use_cases or [],
                         objectives=objectives or [], platform=platform)


@mcp.tool
@_release_catalog
def generate_dp_recipe(
    description: str,
    odps_path: Optional[str] = None,
    product_file: Optional[str] = None,
    contract_file: Optional[str] = None,
    graph_file: Optional[str] = None,
    mode: str = "both",
    platform: Optional[str] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Generate ODPR recipes that check and build one data product.

    ``mode`` ``ci`` writes a ci recipe (validate product + graph, explain)
    and a GitHub workflow; ``agent`` writes an agent recipe (inputs, context
    policy, validate + explain + render graph, human-and-agent review, build
    plan from the KB's platform procedures in ``x-mypub-buildPlan``);
    ``both`` (default) writes both. Also ``handoff/README.md`` with the ODPR
    DataProductRecipe sections and ``_validation.md`` (SDK recipe validate +
    dry-run). Paths are relative to the product's repo root.

    Args:
        description: What the product is (used when there's no ODPS file).
        odps_path: Absolute path to an existing ODPS product file to read.
        product_file: The product's path inside its repo (default products/<file>).
        contract_file: The ODCS contract's path inside the repo.
        graph_file: The ODPG graph's path inside the repo.
        mode: ci | agent | both.
        platform: databricks | snowflake | bigquery | postgres | api | generic (detected if omitted).
        output_root: Output folder root.
        overwrite: When False, skip existing files.
    """
    import odp_recipe_gen  # pylint: disable=import-outside-toplevel

    return _run_scaffold(odp_recipe_gen.make_dp_recipe_generator(), description,
                         output_root, overwrite, odps_path=odps_path, product_file=product_file,
                         contract_file=contract_file, graph_file=graph_file, mode=mode,
                         platform=platform)


@mcp.tool
@_release_catalog
def review_dp_product(
    odps_path: str,
    contract_path: Optional[str] = None,
    graph_path: Optional[str] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Grade an ODPS 4.2 product file against the specs and the library.

    Scores each ODPS section (missing / draft / filled), weights them into a
    letter grade, and lists findings with a fix, the ODPS spec section and
    the KB procedure behind each. Runs the SDK (validate, odpg-analyze) when
    installed and checks the referenced ODCS contract against its schema.
    Writes ``review.md``, ``findings.json`` and an apply-fixes prompt.
    Read-only on the product file.

    Args:
        odps_path: Absolute path to the ODPS product file.
        contract_path: ODCS contract (defaults to the product's contractURL, if local).
        graph_path: ODPG graph to analyze.
        output_root: Output folder root.
        overwrite: When False, skip existing files.
    """
    import odp_review_gen  # pylint: disable=import-outside-toplevel

    return _run_scaffold(odp_review_gen.make_dp_review_generator(), odps_path,
                         output_root, overwrite, odps_path=odps_path,
                         contract_path=contract_path, graph_path=graph_path)


@mcp.tool
@_release_catalog
def review_data_model(
    model: str,
    industry: Optional[str] = None,
    compare: bool = True,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Review a data model against the data model patterns in the library.

    Checks what structural rule sets don't: Party and roles (person identity
    copied onto each role), one owner per concept (coverage modeled several
    times), contact mechanisms, status history, classification tables,
    LLM-invented relationships, FK cycles / missing PKs, and coverage against
    Silverston Vol. 2 and OMOP when loaded. Each finding cites the books that
    teach the pattern and carries a "vibe": a change request ready to paste
    into the Databricks Vibe Data Modeling agent. Writes ``review.md``,
    ``findings.json``, ``vibes.txt``.

    Args:
        model: A Databricks ``model.json`` (or its folder), a DDL file or folder
            of ``.sql`` files, ``ref:<id>``, or ``<source>:<industry>[:<flavour>]``
            for a reference model in the catalog (e.g. ``databricks:healthcare``).
        industry: Industry name, for the reference comparison (guessed from the path).
        compare: Compare with Silverston / OMOP reference models when loaded.
        output_root: Output folder root.
        overwrite: When False, skip existing files.
    """
    import model_review_gen  # pylint: disable=import-outside-toplevel

    return _run_scaffold(model_review_gen.make_model_review_generator(), model,
                         output_root, overwrite, model=model, industry=industry,
                         compare=compare)


@mcp.tool
@_release_catalog
def generate_dp_from_model(
    model: str,
    products: Optional[list[str]] = None,
    use_cases: Optional[list[str]] = None,
    objectives: Optional[list[str]] = None,
    portfolio: Optional[str] = None,
    industry: Optional[str] = None,
    catalog: Optional[str] = None,
    platform: Optional[str] = None,
    sample_rows: int = 500,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Cut Open Data Products out of an industry data model.

    Each product is a slice of the model's tables: ``"Name: description =>
    domain.table, table, domain:<name>"``. Writes, per product, an ODPS 4.2
    file with productKPIs from the model's metric views, an ODCS contract with
    one schema object per table, Unity Catalog DDL and the metric views; plus
    the ODPC catalog, ODPG graph and recipe from /kb-dp-portfolio,
    ``model-notes.md`` (/kb-model-review findings on those tables) and
    ``sample-data/healthsim-request.md``. With no products and a healthcare
    model, a 3-product example portfolio is used.

    Args:
        model: Same forms as review_data_model (model.json, DDL, ``databricks:healthcare``...).
        products: ``"Name: description => table, table"``.
        use_cases: ``"Name: description => Product, Product"``.
        objectives: ``"Name: description => Use case"``.
        portfolio: Portfolio name (defaults to "<model> data products").
        industry: Industry, when the path doesn't name one.
        catalog: Unity Catalog catalog for DDL and contract locations.
        platform: Defaults to databricks.
        sample_rows: Rows per root table in the sample-data request.
        output_root: Output folder root.
        overwrite: When False, skip existing files.
    """
    import model_products_gen  # pylint: disable=import-outside-toplevel

    return _run_scaffold(model_products_gen.make_dp_from_model_generator(),
                         portfolio or model, output_root, overwrite, model=model,
                         products=products or [], use_cases=use_cases or [],
                         objectives=objectives or [], portfolio=portfolio, industry=industry,
                         catalog=catalog, platform=platform, sample_rows=sample_rows)


@mcp.tool
@_release_catalog
def generate_domain_model(
    description: str,
    base: Optional[str] = None,
    industry: Optional[str] = None,
    name: Optional[str] = None,
    domains: Optional[list[str]] = None,
    tables: Optional[list[str]] = None,
    refactor: Optional[list[str]] = None,
    catalog: Optional[str] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Build a pattern-first domain model from a base industry model.

    Keeps the part of the base model the description (or ``domains`` /
    ``tables``) asks for, then rewrites it with the library's patterns:
    Party + Party Role (identity moved to person), contact mechanisms,
    one owner per concept, status history; FKs leaving the scope are
    dropped. Writes ``model.json`` (Databricks Vibe Data Modeling format),
    ``ddl/model.sql`` (Unity Catalog), ``model.dbml``, ``changes.md`` with the
    books behind each change, a before/after /kb-model-review, and a subagent
    prompt for tables the base model lacks.

    Args:
        description: The business the model is for.
        base: Base model (same forms as review_data_model); defaults to
            ``databricks:<industry>`` from the catalog.
        industry: Industry name.
        name: Model name.
        domains: Base-model domains to keep (instead of matching the description).
        tables: Base-model tables to keep.
        refactor: Subset of party, contact_mechanism, single_owner, status_history.
        catalog: Unity Catalog catalog for the DDL.
        output_root: Output folder root.
        overwrite: When False, skip existing files.
    """
    import domain_model_gen  # pylint: disable=import-outside-toplevel

    return _run_scaffold(domain_model_gen.make_domain_model_generator(), description,
                         output_root, overwrite, description=description, base=base,
                         industry=industry, name=name, domains=domains or [],
                         tables=tables or [], refactor=refactor, catalog=catalog)


@mcp.tool
@_release_catalog
def generate_guided_conversation(
    goal: str,
    output: str,
    output_type: Optional[str] = None,
    topics: Optional[list[str]] = None,
    audience: Optional[str] = None,
    max_steps: int = 8,
    skill_name: Optional[str] = None,
    invocation: str = "user",
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Generate a Guided Conversation: an Agent Skill that drives a chat from a goal
    to a finished output, one question at a time.

    Steps come from the KB: frame the goal, check prerequisites (REQUIRES
    edges), settle decisions (CONTRASTS_WITH alternatives), work through
    linked procedures, produce the output from a per-type template, and
    review it. Prerequisites and alternatives pass the topic gate. Writes
    ``<skill>/SKILL.md`` + ``references/``, ``conversation.json`` (the same
    flow, machine-readable), README, provenance and a refine prompt.

    Args:
        goal: What the user wants to achieve.
        output: What they want at the end ("a design doc", "an ADR").
        output_type: ``document | plan | decision | code | checklist``;
            detected from ``output`` when omitted.
        topics: KB concepts the goal is about; found in the goal text when omitted.
        audience: Default audience for the output.
        max_steps: Upper bound on steps (prerequisite and procedure steps are trimmed).
        skill_name: Skill slug; defaults to ``guide-<goal slug>``.
        invocation: ``user`` (slash command only, the default) or ``auto``
            (Claude may also start it when the goal comes up).
        output_root: Output folder root.
        overwrite: When False, skip existing files.
    """
    import guided_conversation  # pylint: disable=import-outside-toplevel

    try:
        guided_conversation.detect_output_type(output, output_type)
    except ValueError as e:
        return {"package_id": -1, "validation_issues": [
            {"severity": "error", "message": str(e)}], "notes": []}
    return _run_scaffold(guided_conversation.make_guided_conversation_generator(), goal,
                         output_root, overwrite, output=output, output_type=output_type,
                         topics=topics or [], audience=audience, max_steps=max_steps,
                         skill_name=skill_name, invocation=invocation)


@mcp.tool
@_release_catalog
def generate_video_series(
    topic: str,
    episodes: int = 1,
    hosts: Optional[list[str]] = None,
    profile: Optional[str] = None,
    channel: Optional[str] = None,
    topics: Optional[list[str]] = None,
    audience: Optional[str] = None,
    target_minutes: Optional[int] = None,
    research: Optional[Any] = None,
    tubelab_home: Optional[str] = None,
    first_number: Optional[int] = None,
    series_title: Optional[str] = None,
    package_name: Optional[str] = None,
    output_root: Optional[str] = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Plan a YouTube video or series from the KB, as tubelab episodes ready to be written.

    Writes one tubelab ``episode.yaml`` per episode (tubelab's own script =
    storyboard = render input format, ``status: draft``) whose scenes follow
    the tubelab format's skeleton and whose lines are TODO beats naming who
    says what from which source, plus a source pack with excerpts
    (``sources.md``), demo steps from KB procedures, a diagram, a tubelab
    brief, title candidates, ``series.yaml`` (continuity: what each episode
    covers and calls back to), and one writer prompt per episode for a
    Claude subagent. Series order: prerequisites (REQUIRES) first, then the
    topic, a hands-on episode when the KB has procedures, and a head-to-head
    when it has an alternative (CONTRASTS_WITH). Deterministic.

    Args:
        topic: What the video or series is about ("event sourcing", "Kafka vs Pulsar").
        episodes: 1 for a single video, up to 12 for a series.
        hosts: Host ids in tubelab (default ``["mark", "karen"]``; the first leads).
        profile: ``duo | debate | solo | walkthrough``; detected when omitted.
        channel: tubelab channel id (default ``mark-karen``; proposed if tubelab lacks it).
        topics: KB concepts; found in ``topic`` when omitted.
        audience: Who it is for.
        target_minutes: Length per episode (defaults per format: 8, 10 or 12).
        research: vidIQ results (dict or path to JSON): keywords, questions, outliers.
        tubelab_home: tubelab repo (default ``$TUBELAB_HOME`` or ~/Developer/projects/tubelab).
        first_number: First episode number (default: next free in tubelab).
        series_title: Series name.
        package_name: Package folder name (default ``video-<topic>``).
        output_root: Output folder root.
        overwrite: When False, skip existing files.
    """
    import video_series  # pylint: disable=import-outside-toplevel

    try:
        video_series.detect_profile(topic, 2, 1, profile)
    except ValueError as e:
        return {"package_id": -1, "validation_issues": [
            {"severity": "error", "message": str(e)}], "notes": []}
    return _run_scaffold(video_series.make_video_series_generator(), topic, output_root,
                         overwrite, episodes=episodes, hosts=hosts or [], profile=profile,
                         channel=channel, topics=topics or [], audience=audience,
                         target_minutes=target_minutes, research=research,
                         tubelab_home=tubelab_home, first_number=first_number,
                         series_title=series_title, package_name=package_name)


def _package_dir(package: str) -> str:
    p = Path(package).expanduser()
    if not p.is_absolute() and not p.exists():
        p = Path(_resolve_output_root(None)) / package
    return str(p)


@mcp.tool
@_release_catalog
def check_video_series(package: str, tubelab_home: Optional[str] = None) -> dict[str, Any]:
    """Check the episode scripts of a ``generate_video_series`` package.

    Runs tubelab's validation rules that can be checked on text (schema,
    scene catalog, format skeleton, sets, hosts, sources, S1-S10, Mark's
    lessons) plus myPub's: TODO lines left, templated or filler dialogue,
    length against the format's band, overlap between episodes, and
    ``kind: mypub`` sources that don't resolve in the catalog. Writes
    ``_check.md``, updates each episode's status in ``series.yaml``
    (skeleton / written / checked) and writes ``publish.draft.md`` per episode
    (estimated chapters, description). Read-only on the catalog.

    Args:
        package: Package folder (absolute, or a name under the output root).
        tubelab_home: tubelab repo (default from series.yaml, ``$TUBELAB_HOME``, ~/Developer/projects/tubelab).
    """
    import video_series  # pylint: disable=import-outside-toplevel

    _bootstrap()
    return video_series.check_series(_package_dir(package), conn=_CONN, tubelab_home=tubelab_home)


@mcp.tool
@_release_catalog
def handoff_video_series(
    package: str,
    episodes: Optional[list[str]] = None,
    tubelab_home: Optional[str] = None,
    overwrite: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Copy checked episodes into the tubelab repo for recording and rendering.

    Re-checks first; only episodes with no errors go (``force`` sends the
    rest too). Writes ``content/episodes/<id>/episode.yaml`` (plus the source
    pack, demo steps and diagram under ``evidence/``, and the publish draft),
    ``content/briefs/<id>.md``, and the proposed channel file when tubelab has
    no channel of that name. Existing files are kept unless ``overwrite``.

    Args:
        package: Package folder (absolute, or a name under the output root).
        episodes: Episode ids to hand off (default: all).
        tubelab_home: tubelab repo.
        overwrite: Replace files tubelab already has.
        force: Hand off episodes that still have errors.
    """
    import video_series  # pylint: disable=import-outside-toplevel

    _bootstrap()
    return video_series.handoff_series(_package_dir(package), tubelab_home=tubelab_home,
                                       episodes=episodes, overwrite=overwrite, force=force,
                                       conn=_CONN)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        # Stdio MCP uses stdout for the protocol; logs must go to stderr.
        stream=sys.stderr,
    )
    # Warm the embedding model only; the catalog opens per tool call so an
    # idle server never holds a lock on it (see _release_catalog).
    _load_model()
    LOG.info("kb-mcp server ready")
    mcp.run()  # default transport is stdio


if __name__ == "__main__":
    main()
