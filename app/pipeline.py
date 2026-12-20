"""Orkiestracja analizy: tekst → frazy → źródła (sieć ∥ baza lokalna) → AI → raport."""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from typing import Callable, Iterable, Protocol
from urllib.parse import urlsplit

from .config import Settings
from .services.ai_detector import detect_ai
from .services.fingerprints import kgram_hashes
from .services.phrases import Phrase, _spread, generate_keyword_queries, generate_phrases
from .services.preprocessor import PreprocessOptions, preprocess
from .services.report import SourceHit, build_report
from .services.semantic import SEMANTIC_MAX_SOURCES
from .services.similarity import DocumentIndex, compare
from .services.textutils import fold
from .services.web_search import CachedSearcher, RateLimited, SearchError, normalize_url

log = logging.getLogger("plagcheck.pipeline")

Progress = Callable[[int, str], None]

DEFAULT_OPTIONS = {
    "web": True,
    "local": True,
    "ai": True,
    "exclude_quotes": True,
    "exclude_bibliography": True,
    "exclude_legal": False,
}

ARCHIVE_TIME_BUDGET = 45.0  # s na kopie z Internet Archive w jednej analizie
KIND_BY_PROVIDER = {"wikipedia": "wikipedia", "wikipedia_en": "wikipedia_en", "openalex": "scholar"}
# Darmowe źródła bez limitu kosztowego — dostają też zapytania słowami kluczowymi.
KEYWORD_PROVIDERS = {"wikipedia", "wikipedia_en", "openalex"}
KEYWORD_HIT_WEIGHT = 0.5  # ogólne trafienia z zapytań bez cudzysłowu ważą mniej przy wyborze stron

# Budżet zapytań zależny od długości pracy (słów na 1 zapytanie) i od tego, co działa w danym źródle:
#   (słów na zapytanie, udział fraz dokładnych).
# OpenAlex i Wikipedia EN: treści głównie po angielsku, więc wyłącznie słowa kluczowe.
SOURCE_PLAN = {
    "wikipedia": (40, 0.5),
    "wikipedia_en": (60, 0.0),
    "openalex": (50, 0.0),
}
WEB_WORDS_PER_QUERY = 30  # Brave/Serper/SerpAPI: budżet łączny (hybryda 70% frazy + 30% słowa kluczowe)
WEB_EXACT_SHARE = 0.7
MIN_QUERIES_PER_SOURCE = 5


def query_budget(words: int, words_per_query: int, cap: int) -> int:
    return max(0, min(cap, max(MIN_QUERIES_PER_SOURCE, round(words / words_per_query))))


class ReferenceSource(Protocol):
    def load(self, doc_hashes: set[int]) -> tuple[Iterable[dict], str]:
        """Zwraca (dokumenty do porównania, tryb: 'full' | 'index' | 'empty')."""


def normalize_options(raw: dict | None) -> dict:
    opts = dict(DEFAULT_OPTIONS)
    for key in DEFAULT_OPTIONS:
        if raw and key in raw:
            opts[key] = bool(raw[key])
    return opts


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


def _select_ranked(url_hits: dict[str, dict], limit: int) -> list[tuple[str, dict]]:
    """Wybiera do pobrania `limit` najlepszych stron z gwarancją puli dla wyszukiwarki ogólnej (web).

    Zapobiega wypchnięciu trafień z portali/internetu przez liczne słabe trafienia z Wikipedii/OpenAlex.
    """
    if limit <= 0 or not url_hits:
        return []
    ordered = sorted(url_hits.items(), key=lambda kv: (-kv[1]["hits"], -len(kv[1]["phrases"])))
    if len(ordered) <= limit:
        return ordered
    web_items = [kv for kv in ordered if kv[1]["provider"].name not in KEYWORD_PROVIDERS]
    free_items = [kv for kv in ordered if kv[1]["provider"].name in KEYWORD_PROVIDERS]
    if not web_items or not free_items:
        return ordered[:limit]
    web_quota = min(len(web_items), max(1, round(limit * 0.6)))
    free_quota = min(len(free_items), limit - web_quota)
    chosen = web_items[:web_quota] + free_items[:free_quota]
    if len(chosen) < limit:
        used = {u for u, _ in chosen}
        for kv in ordered:
            if kv[0] not in used:
                chosen.append(kv)
                if len(chosen) >= limit:
                    break
    chosen.sort(key=lambda kv: (-kv[1]["hits"], -len(kv[1]["phrases"])))
    return chosen[:limit]


def _search_all(
    searchers: list[CachedSearcher],
    plans: dict[int, list[tuple[str, int | None]]],
    progress: Progress,
    warnings: list[str],
    time_budget: float = 150.0,
    stats: dict | None = None,
) -> list[tuple[CachedSearcher, int | None, list]]:
    """Każde źródło przeszukuje swoją listę zapytań we własnym wątku (własny limit zapytań/s).

    plans[id(searcher)] = [(zapytanie, indeks frazy dokładnej albo None dla słów kluczowych)]
    """
    total = max(1, sum(len(plans[id(s)]) for s in searchers))
    done = [0]
    lock = threading.Lock()
    stop = threading.Event()  # zatrzymanie zadania (wyjątek z progress) przerywa wszystkie źródła

    def run(searcher: CachedSearcher):
        found, errors = [], 0
        name = searcher.provider.name
        plan = plans[id(searcher)]
        st = {"planned": len(plan), "done": 0, "errors": 0, "stopped": None}
        started = time.monotonic()
        for k, (query, phrase_idx) in enumerate(plan):
            if stop.is_set():
                break
            if k and time.monotonic() - started > time_budget:
                st["stopped"] = "limit czasu"
                with lock:
                    warnings.append(f"Źródło „{name}”: przekroczono limit czasu — wykonano {k} z {len(plan)} zapytań.")
                break
            try:
                found.append((searcher, phrase_idx, searcher.search(query)))
                st["done"] += 1
            except RateLimited as exc:
                st["errors"] += 1
                st["stopped"] = "ograniczenie liczby zapytań (429)"
                st["detail"] = str(exc)[:300]
                log.warning("%s: %s", name, exc)
                with lock:
                    warnings.append(
                        f"Źródło „{name}” ograniczyło liczbę zapytań — wykonano {k} z {len(plan)}, resztę pominięto. "
                        "Spróbuj później albo dodaj klucz Brave w Ustawieniach."
                    )
                break
            except SearchError as exc:
                st["errors"] += 1
                st["detail"] = str(exc)[:300]
                errors += 1
                log.warning("%s: %s", searcher.provider.name, exc)
                if errors >= 3 and errors > k // 2:
                    with lock:
                        warnings.append(f"Źródło „{searcher.provider.name}” zwraca błędy ({exc}) — pominięto je.")
                    st["stopped"] = "błędy"
                    break
            finally:
                with lock:
                    done[0] += 1
                    try:
                        progress(10 + int(45 * done[0] / total), f"Wyszukiwanie fraz ({done[0]}/{total})")
                    except Exception:
                        stop.set()
                        raise
        if stats is not None:
            with lock:
                stats[name] = st
        return found

    with ThreadPoolExecutor(max_workers=len(searchers)) as pool:
        return [item for chunk in pool.map(run, searchers) for item in chunk]


def _fetch_pages(ranked: list[tuple[str, dict]], time_budget: float, progress: Progress) -> list[str | None]:
    """Pobiera strony źródłowe równolegle z globalnym limitem czasu i reakcją na zatrzymanie zadania."""
    if not ranked:
        return []
    pages: list[str | None] = [None] * len(ranked)
    deadline = time.monotonic() + max(5.0, time_budget)
    pool = ThreadPoolExecutor(max_workers=4)
    futures = {
        pool.submit(entry["provider"].fetch_text, entry["url"]): n
        for n, (_, entry) in enumerate(ranked)
    }
    completed = 0
    try:
        for fut in as_completed(futures, timeout=max(1.0, deadline - time.monotonic())):
            idx = futures[fut]
            try:
                pages[idx] = fut.result()
            except Exception:
                pages[idx] = None
            completed += 1
            progress(56 + int(3 * completed / len(ranked)), f"Pobieranie stron ({completed}/{len(ranked)})")
            if time.monotonic() >= deadline:
                break
    except TimeoutError:
        log.info("Przekroczono budżet czasu pobierania stron (%ss) — pobrano %d/%d", time_budget, completed, len(ranked))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return pages


def _archive_fallback(ranked, pages: list, settings: Settings, progress: Progress) -> set[int]:
    """Strony z trafieniem frazy dokładnej, których nie udało się pobrać → Internet Archive.

    Portale bywają niedostępne dla programów (blokady, zgoda na cookies), a artykuły znikają;
    kopia w archiwum często zawiera pełny tekst. Uzupełnia `pages` w miejscu."""
    missing = [
        n for n, ((_, entry), page) in enumerate(zip(ranked, pages))
        if not page and entry["phrases"] and entry["provider"].name not in KEYWORD_PROVIDERS
        and hasattr(entry["provider"], "fetch_archived")
    ][: max(0, settings.archive_max_pages)]
    if not missing:
        return set()
    progress(59, f"Kopie stron z Internet Archive ({len(missing)})")
    pool = ThreadPoolExecutor(max_workers=3)
    futures = {pool.submit(ranked[n][1]["provider"].fetch_archived, ranked[n][1]["url"]): n for n in missing}
    # Archiwum bywa wolne — po ARCHIVE_TIME_BUDGET s idziemy dalej z tym, co już przyszło.
    done, _ = wait(futures, timeout=ARCHIVE_TIME_BUDGET)
    pool.shutdown(wait=False, cancel_futures=True)
    found = set()
    for fut in done:
        text = fut.result() if fut.exception() is None else None
        if text:
            pages[futures[fut]] = text
            found.add(futures[fut])
    return found


def run_analysis(
    *,
    text: str,
    filename: str,
    options: dict,
    settings: Settings,
    searchers: list[CachedSearcher] | None,
    references: ReferenceSource | Iterable[dict] | None,
    encoder=None,
    progress: Progress = lambda p, s: None,
) -> dict:
    options = normalize_options(options)
    warnings: list[str] = []
    if len(text) > settings.max_text_chars:
        text = text[: settings.max_text_chars]
        warnings.append(f"Dokument skrócono do {settings.max_text_chars} znaków (limit serwera).")

    progress(5, "Przetwarzanie tekstu")
    doc = preprocess(
        text,
        PreprocessOptions(
            exclude_quotes=options["exclude_quotes"],
            exclude_bibliography=options["exclude_bibliography"],
            exclude_legal=options["exclude_legal"],
        ),
    )
    if not doc.tokens:
        raise ValueError("Dokument nie zawiera tekstu do analizy.")
    index = DocumentIndex(doc, settings.shingle_size)
    min_run = max(settings.shingle_size + 3, 8)
    compare_kw = {
        "paraphrase_threshold": settings.paraphrase_threshold,
        "min_run": min_run,
        "encoder": encoder,
        "semantic_threshold": settings.semantic_threshold,
    }

    searchers = searchers or []
    web_enabled = options["web"] and bool(searchers)
    phrases = generate_phrases(
        doc,
        settings.max_web_queries if web_enabled else 30,
        settings.phrase_min_words,
        settings.phrase_max_words,
    )
    phrase_rows = [{"text": p.text, "google_url": p.google_url, "found": False, "hits": 0} for p in phrases]
    keyword_queries = (
        # te same zdania mogą dostać oba typy zapytań: cytat znajduje kopię, słowa kluczowe — parafrazę
        generate_keyword_queries(doc, max(settings.keyword_queries, settings.openalex_max_queries))
        if web_enabled else []
    )
    sources: list[SourceHit] = []
    search_info = {
        "providers": [s.provider.name for s in searchers] if web_enabled else [],
        "queries_sent": 0, "cache_hits": 0, "pages_fetched": 0, "keyword_queries": 0,
        "semantic": getattr(encoder, "name", None),
    }

    # ------------------------------------------------------------- sieć
    if options["web"] and not searchers:
        warnings.append(
            "Wyszukiwanie w sieci wyłączone (brak skonfigurowanych źródeł). "
            "Użyj linków przy frazach kontrolnych, aby sprawdzić je ręcznie."
        )
    if web_enabled:
        url_hits: dict[str, dict] = {}
        plans = {}
        words = doc.eligible_token_count
        for s in searchers:
            name = s.provider.name
            exact = list(enumerate(phrases))
            keywords = list(keyword_queries) if (name in KEYWORD_PROVIDERS or settings.keyword_queries_web) else []
            if name in SOURCE_PLAN:
                per_query, exact_share = SOURCE_PLAN[name]
                cap = settings.wikipedia_max_queries if name.startswith("wikipedia") else settings.openalex_max_queries
                total = query_budget(words, per_query, cap)
                n_exact = min(len(exact), round(total * exact_share)) if exact_share > 0 else 0
                exact = _spread(exact, n_exact, lambda kp: kp[1].score)
                keywords = _spread(keywords, total - len(exact), lambda q: q.score)
            else:
                total = query_budget(words, WEB_WORDS_PER_QUERY, settings.max_web_queries)
                if settings.keyword_queries_web and keywords:
                    n_exact = min(len(exact), max(1, round(total * WEB_EXACT_SHARE)))
                    exact = _spread(exact, n_exact, lambda kp: kp[1].score)
                    exact_sents = {p.sentence for _, p in exact}
                    # Preferuj zdania bez dokładnej frazy, a jeśli brakuje — uzupełnij z pozostałych
                    kw_other = [q for q in keywords if q.sentence not in exact_sents]
                    n_kw = min(settings.keyword_queries, max(0, total - len(exact)))
                    kw_pool = kw_other if len(kw_other) >= n_kw else keywords
                    keywords = _spread(kw_pool, n_kw, lambda q: q.score)
                else:
                    exact = _spread(exact, total, lambda kp: kp[1].score)
                    keywords = []
            plan: list[tuple[str, int | None]] = [(p.query, k) for k, p in exact]
            plan += [(q.query, None) for q in keywords]
            plans[id(s)] = plan
        search_info["keyword_queries"] = sum(
            1 for plan in plans.values() for _, idx in plan if idx is None
        )
        source_stats: dict = {}
        search_info["sources"] = source_stats
        for searcher, k, results in _search_all(
            searchers, plans, progress, warnings, settings.source_time_budget, source_stats
        ):
            folded_phrase = fold(phrases[k].text) if k is not None else None
            for r in results:
                norm_key = normalize_url(r.url)
                entry = url_hits.setdefault(
                    norm_key,
                    {"url": r.url, "title": r.title, "hits": 0.0, "snippets": [], "phrases": set(), "provider": searcher.provider},
                )
                entry["snippets"].append(r.snippet)
                if k is None:
                    entry["hits"] += KEYWORD_HIT_WEIGHT
                    continue
                entry["hits"] += 1
                entry["phrases"].add(k)
                if folded_phrase[:60] in fold(r.snippet):
                    entry["hits"] += 2  # fraza widoczna dosłownie w snippecie
            if results and k is not None:
                phrase_rows[k]["hits"] += len(results)
        search_info["queries_sent"] = sum(s.queries_sent for s in searchers)
        search_info["cache_hits"] = sum(s.cache_hits for s in searchers)

        ranked = _select_ranked(url_hits, settings.max_pages_fetched)
        progress(56, f"Pobieranie {len(ranked)} stron źródłowych")
        pages = _fetch_pages(ranked, settings.fetch_time_budget, progress)
        archived = _archive_fallback(ranked, pages, settings, progress)
        search_info["pages_archived"] = len(archived)
        for n, ((_, entry), page_text) in enumerate(zip(ranked, pages)):
            url = entry["url"]
            progress(60 + int(25 * n / max(1, len(ranked))), f"Porównanie ze źródłami ({n + 1}/{len(ranked)})")
            # Fragmenty z wyników wyszukiwania dokładamy zawsze: gdy strona schowała artykuł
            # (skrypty, zgoda na cookies, paywall), snippet z wyszukaną frazą bywa jedynym dowodem.
            snippets = "\n\n".join(dict.fromkeys(s for s in entry["snippets"] if s))
            via = "archive" if n in archived else None
            if page_text:
                search_info["pages_fetched"] += 1
                page_text = f"{page_text}\n\n{snippets}" if snippets else page_text
            else:
                page_text, via = snippets, "snippet"
            # model parafraz (kosztowny) tylko dla najlepiej rokujących stron — kolejność wg trafień
            kw = compare_kw if n < SEMANTIC_MAX_SOURCES else {**compare_kw, "encoder": None}
            result = compare(index, page_text, **kw)
            if result.is_empty:
                continue
            sources.append(
                SourceHit(
                    len(sources) + 1, KIND_BY_PROVIDER.get(entry["provider"].name, "web"),
                    entry["title"] or _host(url), url, result.exact_tokens, result.paraphrase_sentences,
                    len(entry["phrases"]), result.semantic_sentences, via,
                    result.exact_excerpts, result.cross_lingual_sentences,
                )
            )
            for k in entry["phrases"]:
                p = phrases[k]
                if any(i in result.exact_tokens for i in range(p.tok_start, p.tok_end)):
                    phrase_rows[k]["found"] = True

    # ---------------------------------------------------------- baza lokalna
    if options["local"] and references is not None:
        progress(86, "Porównanie z bazą lokalną")
        if hasattr(references, "load"):
            doc_hashes = set(kgram_hashes([t.folded for t in doc.tokens]))
            refs, mode = references.load(doc_hashes)
        else:
            refs, mode = references, "full"
        checked = 0
        for ref in refs:
            checked += 1
            progress(min(91, 86 + checked // 5), f"Porównanie z bazą lokalną ({checked})")
            kw = compare_kw if checked <= SEMANTIC_MAX_SOURCES else {**compare_kw, "encoder": None}
            result = compare(index, ref["text"], **kw)
            if not result.is_empty:
                sources.append(
                    SourceHit(
                        len(sources) + 1, "local", ref["name"], None, result.exact_tokens,
                        result.paraphrase_sentences, 0, result.semantic_sentences, None,
                        result.exact_excerpts, result.cross_lingual_sentences,
                    )
                )
        search_info["local_documents"] = checked
        search_info["local_mode"] = mode
        if mode == "index":
            warnings.append(
                "Baza lokalna jest duża — porównano tylko dokumenty ze wspólnymi fragmentami "
                "(indeks odcisków). Parafrazy bez wspólnych fragmentów mogą zostać pominięte."
            )

    # --------------------------------------------------------------- AI
    ai = None
    if options["ai"]:
        progress(92, "Analiza cech tekstu AI")
        ai = detect_ai(doc, encoder=encoder)

    progress(95, "Generowanie raportu")
    return build_report(
        doc=doc, filename=filename, sources=sources, phrases=phrase_rows, ai=ai,
        options=options, warnings=warnings, search_info=search_info,
    )


def summarize(report: dict) -> dict:
    ai = report.get("ai") or {}
    return {
        "similarity": report["similarity"]["percent"],
        "ai": ai.get("percent"),
        "sources": len(report["sources"]),
        "words": report["stats"]["words"],
    }
