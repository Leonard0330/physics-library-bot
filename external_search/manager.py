import asyncio
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

from . import config
from .base import BaseProvider, Capability
from .errors import (InvalidQueryError, PdfUnavailableError, ProviderError, ProviderResponseError, ProviderTimeout,
                     SearchFailedError, UnsupportedOperation)
from .models import AccessStatus, SearchField, SearchPage, SearchResult
from .utils import pdf as pdf_utils
from .utils.query import resolve_auto

log = logging.getLogger(__name__)

_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_ARXIV_URL = re.compile(r"^https://(?:www\.)?arxiv\.org/(?:abs|pdf)/([A-Za-z0-9.\-/]+?)(?:\.pdf)?$")


def _dup_keys(r: SearchResult) -> List[str]:
    """Identity keys used to drop the same paper returned by several providers."""
    keys = []
    if r.identifier and r.source:
        keys.append("native:" + r.source.lower() + ":" + r.identifier.strip())
    if r.doi:
        doi = r.doi.strip().lower()
        doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)", "", doi)
        keys.append("doi:" + doi)
    if r.source == "arxiv" and r.identifier:
        keys.append("arxiv:" + re.sub(r"v\d+$", "", r.identifier.lower()))
    for url in (r.pdf_url, r.landing_page_url):      # any provider linking to the arXiv copy
        m = _ARXIV_URL.search(url or "")
        if m:
            keys.append("arxiv:" + re.sub(r"v\d+$", "", m.group(1).lower()))
            break
    title = _NON_ALNUM.sub("", (r.title or "").lower())
    if len(title) >= 20:                     # short titles are too ambiguous to merge on
        keys.append("title:" + title)
    return keys


def _has_pdf(r: SearchResult) -> bool:
    return bool(r.pdf_url) and r.access_status != AccessStatus.CLOSED


def _merge(pages: List[List[SearchResult]], previous: Optional[Set[str]] = None) -> List[SearchResult]:
    """Round-robin interleave (so every provider is represented), dropping duplicates.
    When a duplicate has a PDF and the kept record has none, the PDF-bearing one wins."""
    out: List[SearchResult] = []
    seen: Dict[str, int] = {}
    for i in range(max((len(p) for p in pages), default=0)):
        for res in pages:
            if i >= len(res):
                continue
            r = res[i]
            keys = _dup_keys(r)
            if previous is not None and any(k in previous for k in keys):
                previous.update(keys)
                continue
            at = next((seen[k] for k in keys if k in seen), None)
            if at is None:
                at = len(out)
                out.append(r)
            elif _has_pdf(r) and not _has_pdf(out[at]):
                out[at] = r
            for k in keys:
                seen.setdefault(k, at)
    if previous is not None:
        previous.update(seen)
    return out


# A fixed upstream batch avoids moving offsets when a source runs out or fails.
# 25 also respects Zenodo's anonymous pagination cap.
FETCH_SIZE = 25
MAX_FETCH_ROUNDS = 3
# The socket timeout is per operation. Bound the *page* wait as well, including
# provider rate-limiter waits. Explicit executor: asyncio.run must not wait for
# a timed-out default-executor thread at event-loop shutdown.
PAGE_FETCH_TIMEOUT = max(1.0, config.REQUEST_TIMEOUT + 5.0)
_PROVIDER_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="xs-provider")


@dataclass
class SearchCursor:
    """One stable, sequential search. UI may save this in its existing state store.

    pending holds fetched but not yet shown records. Published pages are immutable:
    a later duplicate must never shift their positions or their detail links.
    """
    next_pages: Optional[Dict[str, int]] = None
    totals: Dict[str, Optional[int]] = field(default_factory=dict)
    pending: List[SearchResult] = field(default_factory=list)
    seen: Set[str] = field(default_factory=set)
    errors: Dict[str, str] = field(default_factory=dict)
    next_page: int = 1
    delivered: int = 0
    duplicates: bool = False
    page_size: int = 0


class SearchManager:
    """Routes requests to registered providers. No provider-specific logic."""

    def __init__(self):
        self._providers: Dict[str, BaseProvider] = {}

    def register(self, provider: BaseProvider) -> None:
        if not provider.name:
            raise ValueError("Provider must define a name")
        if provider.name in self._providers:
            raise ValueError(f"Provider '{provider.name}' already registered")
        self._providers[provider.name] = provider

    def available(self, capability: Capability = Capability.NONE) -> List[str]:
        return [n for n, p in self._providers.items()
                if capability == Capability.NONE or p.supports(capability)]

    def _select(self, names: Optional[List[str]], cap: Capability) -> List[BaseProvider]:
        chosen = names if names is not None else self.available(cap)
        out = []
        for n in chosen:
            p = self._providers.get(n)
            if p is None:
                raise KeyError(f"Unknown provider '{n}'")
            if p.supports(cap):
                out.append(p)
        return out

    async def search(self, query: str, field: SearchField = SearchField.KEYWORD,
                     page: int = 1, page_size: int = config.DEFAULT_PAGE_SIZE,
                     providers: Optional[List[str]] = None,
                     *, cursor: Optional[SearchCursor] = None) -> SearchPage:
        """Return at most page_size unique records with stable numbering.

        Pass a cursor for efficient, sequential navigation. Without a cursor,
        rebuild from page 1 so that arbitrary page numbers still refer to the
        same merged order. Cached pages belong to the caller, not the providers.
        """
        if (not isinstance(page, int) or page < 1 or
                not isinstance(page_size, int) or not 1 <= page_size <= config.MAX_PAGE_SIZE):
            raise InvalidQueryError("invalid page or page size")
        field = SearchField(field)
        if field == SearchField.AUTO:
            field, query = resolve_auto(query)
        state = cursor if cursor is not None else SearchCursor()
        if state.next_pages is None:
            capable = self._select(providers, Capability.SEARCH)
            if not capable:
                raise ProviderError("no search-capable provider available")
            selected = [p for p in capable if p.supports_field(field)]
            state.next_pages = {p.name: 1 for p in selected}
            state.page_size = page_size
        else:
            # Source selection belongs to this snapshot, not to today's settings.
            # A token removed on restart must not discard other buffered results.
            selected = []
            for name in state.next_pages:
                p = self._providers.get(name)
                if p and p.supports(Capability.SEARCH) and p.supports_field(field):
                    selected.append(p)
                elif state.next_pages[name]:
                    state.next_pages[name] = 0
                    state.errors[name] = "source no longer configured"
        if state.page_size != page_size or page < state.next_page or (cursor is not None and page != state.next_page):
            raise InvalidQueryError("search cursor/page mismatch")
        if cursor is None:
            # The public API permits direct page requests. The bot uses its cursor
            # and never replays pages that the user has already seen.
            while state.next_page < page:
                previous = await self._next_page(query, field, selected, state)
                if not previous.has_next:
                    return SearchPage([], page, page_size, previous.total, False, previous.errors)
        return await self._next_page(query, field, selected, state)

    async def _next_page(self, query, field, selected, state: SearchCursor) -> SearchPage:
        size = state.page_size
        rounds = 0
        deadline = time.monotonic() + PAGE_FETCH_TIMEOUT
        while len(state.pending) < size and any(state.next_pages.values()):
            if rounds >= MAX_FETCH_ROUNDS:
                if state.pending:
                    break      # show what we have; the next page continues from here
                # A misbehaving API or long stretch of duplicates must not hang
                # a worker. With nothing to show, a retry resumes from the cursor.
                raise ProviderResponseError("unable to fill page within the fetch budget; retry")
            rounds += 1
            active = [p for p in selected if state.next_pages.get(p.name, 0)]
            if not active:
                raise ProviderResponseError("search sources changed; start a new search")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if state.pending:
                    break
                raise ProviderTimeout("page fetch deadline exceeded")
            loop = asyncio.get_running_loop()
            futures = [loop.run_in_executor(_PROVIDER_POOL, p.search, query, field,
                                           state.next_pages[p.name], FETCH_SIZE)
                       for p in active]
            done, pending = await asyncio.wait(futures, timeout=remaining)
            outcomes = []
            for p, future in zip(active, futures):
                if future not in done:
                    future.cancel()
                    outcomes.append(ProviderTimeout(f"{p.name} page fetch timed out"))
                else:
                    try:
                        outcomes.append(future.result())
                    except Exception as exc:
                        outcomes.append(exc)
            pages, failures = [], {}
            for p, pg in zip(active, outcomes):
                if isinstance(pg, ProviderError):
                    failures[p.name] = pg
                elif isinstance(pg, Exception):
                    log.error("Provider %s failed unexpectedly", p.name, exc_info=pg)
                    failures[p.name] = ProviderError("unexpected error")
                elif not isinstance(pg, SearchPage) or pg.page_size != FETCH_SIZE:
                    failures[p.name] = ProviderResponseError("unexpected provider page size")
                else:
                    pages.append((p, pg))
            if not pages:
                # All active sources failed: don't consume the buffer or advance
                # their offsets. Retrying the same page can recover.
                raise SearchFailedError(failures)
            for name, error in failures.items():
                state.errors[name] = str(error)
                state.next_pages[name] = 0     # stable partial-search snapshot
            for p, pg in pages:
                state.totals[p.name] = pg.total
                state.next_pages[p.name] = state.next_pages[p.name] + 1 if pg.has_next else 0
                for r in pg.results:
                    r.source = r.source or p.name
            raw_count = sum(len(pg.results) for _, pg in pages)
            fresh = _merge([pg.results for _, pg in pages], state.seen)
            state.duplicates |= len(fresh) < raw_count
            state.pending.extend(fresh)
        results = state.pending[:size]
        del state.pending[:size]
        number = state.next_page
        state.next_page += 1
        offset = state.delivered
        state.delivered += len(results)
        remaining = bool(state.pending or any(state.next_pages.values()))
        # Provider totals overlap; only show a known exact merged count after
        # exhaustion (or the sole provider's reported total while streaming).
        total = None
        # After a short page, a page count derived from the total would be wrong.
        if not state.errors and offset == (number - 1) * size:
            if not any(state.next_pages.values()):
                total = state.delivered + len(state.pending)
            elif len(state.next_pages) == 1 and not state.duplicates:
                total = next(iter(state.totals.values()), None)
        return SearchPage(results, number, size, total, remaining, dict(state.errors), offset)

    async def get_metadata(self, identifier: str, provider: str) -> Optional[SearchResult]:
        return await self._single(provider, Capability.METADATA, "get_metadata", identifier)

    async def get_open_access_pdf(self, identifier: str, provider: str) -> Optional[str]:
        return await self._single(provider, Capability.OPEN_ACCESS_PDF,
                                  "get_open_access_pdf", identifier)

    async def download_pdf(self, result: SearchResult, dest_dir: str, *,
                           opener=None) -> str:
        """Download the PDF linked from this very record (`result.pdf_url`) into dest_dir.

        No other source or lookup is used. The URL must be https on a host the result's
        provider declares in `pdf_hosts`. Returns the file path; the caller owns dest_dir
        and is responsible for deleting it. Raises PdfError/ProviderError subclasses.
        """
        p = self._providers.get(result.source)
        if p is None:
            raise KeyError(f"Unknown provider '{result.source}'")
        if not p.supports(Capability.OPEN_ACCESS_PDF):
            raise UnsupportedOperation(f"{p.name} lacks OPEN_ACCESS_PDF")
        if result.access_status == AccessStatus.CLOSED or not result.pdf_url:
            raise PdfUnavailableError("record has no open PDF link")
        name = pdf_utils.safe_filename(result.identifier)
        return await asyncio.to_thread(
            pdf_utils.download_pdf, result.pdf_url, dest_dir, name,
            allowed_hosts=p.pdf_hosts, opener=opener)

    async def _single(self, provider, cap, method, identifier):
        p = self._providers.get(provider)
        if p is None:
            raise KeyError(f"Unknown provider '{provider}'")
        if not p.supports(cap):
            raise UnsupportedOperation(f"{provider} lacks {cap.name}")
        return await asyncio.to_thread(getattr(p, method), identifier)
