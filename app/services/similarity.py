"""Similarity Engine — porównanie dokumentu ze źródłem.

1. Dopasowania dokładne/bliskie: n-gramy słowne (shingles) na tokenach
   bez diakrytyków oraz równolegle na rdzeniach/lematach (wykrywa zmianę
   końcówek fleksyjnych); luki do `gap` słów są wypełniane.
2. Parafrazy: TF-IDF + cosinus na rdzeniach słów treściowych na poziomie
   pojedynczych zdań oraz par sąsiednich zdań (wykrywa dzielenie i łączenie zdań),
   z indeksem odwróconym (oszczędność RAM na CT8).
3. Profil full / APK: embeddingi wielojęzyczne (`MiniLM`), w tym wykrywanie
   możliwych tłumaczeń międzyjęzykowych (np. EN→PL z OpenAlex / Wikipedii EN).
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .preprocessor import Document, split_paragraphs, split_sentences
from .textutils import detect_lang, fold, is_content_word, stem, tokenize


@dataclass
class SourceAnalysis:
    folded: list[str]
    stems: list[str]
    token_spans: list[tuple[int, int]]  # znakowo (start, end) dla wycinania fragmentów
    sentence_spans: list[tuple[int, int]]  # znakowo
    sentence_stems: list[list[str]]
    lang: str = "pl"


@dataclass
class MatchResult:
    exact_tokens: set[int] = field(default_factory=set)
    paraphrase_sentences: dict[int, tuple[float, str]] = field(default_factory=dict)
    semantic_sentences: set[int] = field(default_factory=set)  # wykryte przez embeddingi
    exact_excerpts: dict[int, str] = field(default_factory=dict)  # sent_idx -> fragment źródła (side-by-side)
    cross_lingual_sentences: set[int] = field(default_factory=set)  # możliwe tłumaczenie (inny język źródła)

    @property
    def is_empty(self) -> bool:
        return not self.exact_tokens and not self.paraphrase_sentences


def analyze_source(text: str) -> SourceAnalysis:
    folded: list[str] = []
    all_stems: list[str] = []
    tok_spans: list[tuple[int, int]] = []
    spans: list[tuple[int, int]] = []
    sent_stems: list[list[str]] = []
    for p_start, p_end in split_paragraphs(text):
        for s_start, s_end in split_sentences(text, p_start, p_end):
            toks = tokenize(text[s_start:s_end])
            if not toks:
                continue
            s_content: list[str] = []
            for w, a, b in toks:
                fw = fold(w)
                st = stem(w)
                folded.append(fw)
                all_stems.append(st)
                tok_spans.append((s_start + a, s_start + b))
                if is_content_word(fw):
                    s_content.append(st)
            spans.append((s_start, s_end))
            sent_stems.append(s_content)
    return SourceAnalysis(folded, all_stems, tok_spans, spans, sent_stems, detect_lang(folded))


class DocumentIndex:
    """Struktury policzone raz dla dokumentu i używane dla każdego źródła."""

    def __init__(self, doc: Document, shingle_size: int = 5):
        self.doc = doc
        self.n = shingle_size
        folded = [t.folded for t in doc.tokens]
        stems = [t.stem for t in doc.tokens]
        self.lang = detect_lang(folded)
        self.shingle_at: list[int] = [
            hash(tuple(folded[i:i + shingle_size])) for i in range(len(folded) - shingle_size + 1)
        ]
        self.shingle_set = set(self.shingle_at)
        self.stem_shingle_at: list[int] = [
            hash(tuple(stems[i:i + shingle_size])) for i in range(len(stems) - shingle_size + 1)
        ]
        self.stem_shingle_set = set(self.stem_shingle_at)
        self.sentence_stems: list[list[str]] = [
            [t.stem for t in doc.tokens[s.tok_start:s.tok_end] if is_content_word(t.folded)]
            for s in doc.sentences
        ]
        self.doc_df: Counter[str] = Counter()
        for s_stems in self.sentence_stems:
            self.doc_df.update(set(s_stems))
        self._vectors: dict[int, object] = {}

    def sentence_vectors(self, encoder, indices: list[int]):
        """Embeddingi zdań dokumentu — liczone raz i współdzielone przez wszystkie źródła."""
        import numpy as np

        missing = [i for i in indices if i not in self._vectors]
        if missing:
            vecs = encoder.encode([" ".join(self.doc.sentence_text(self.doc.sentences[i]).split()) for i in missing])
            for i, v in zip(missing, vecs):
                self._vectors[i] = v
        return np.stack([self._vectors[i] for i in indices])


def _extract_source_snippet(source_text: str, source: SourceAnalysis, tok_pos: int, window_tokens: int = 24) -> str:
    if not source.token_spans or tok_pos < 0 or tok_pos >= len(source.token_spans):
        return ""
    lo = max(0, tok_pos - 4)
    hi = min(len(source.token_spans) - 1, tok_pos + window_tokens)
    a = source.token_spans[lo][0]
    b = source.token_spans[hi][1]
    return " ".join(source_text[a:b].split())[:400]


def _bridge_and_filter(
    doc: Document,
    marked: bytearray,
    gap: int,
    min_run: int,
    min_content_in_run: int = 0,
) -> set[int]:
    total = len(doc.tokens)
    tokens = doc.tokens
    i = 0
    while i < total:
        if marked[i]:
            j = i
            while j < total and marked[j]:
                j += 1
            k = j
            while k < total and not marked[k] and k - j < gap:
                k += 1
            if 0 < k - j <= gap and k < total and marked[k] and tokens[j - 1].sentence == tokens[k].sentence:
                marked[j:k] = b"\x01" * (k - j)
                continue
            i = j
        else:
            i += 1
    result: set[int] = set()
    i = 0
    while i < total:
        if marked[i]:
            j = i
            while j < total and marked[j]:
                j += 1
            if j - i >= min_run:
                if min_content_in_run <= 0 or sum(1 for m in range(i, j) if is_content_word(tokens[m].folded)) >= min_content_in_run:
                    result.update(range(i, j))
            i = j
        else:
            i += 1
    return result


def exact_matches(
    index: DocumentIndex,
    source: SourceAnalysis,
    gap: int = 2,
    min_run: int = 8,
    source_text: str = "",
    excerpts_out: dict[int, str] | None = None,
) -> set[int]:
    n = index.n
    total = len(index.doc.tokens)
    # 1. Dokładne / bliskie n-gramy na tokenach bez diakrytyków
    f = source.folded
    hit_pos: dict[int, int] = {}
    wanted = index.shingle_set
    for i in range(len(f) - n + 1):
        h = hash(tuple(f[i:i + n]))
        if h in wanted and h not in hit_pos:
            hit_pos[h] = i
    result: set[int] = set()
    sent_src_pos: dict[int, int] = {}
    if hit_pos:
        marked = bytearray(total)
        for i, h in enumerate(index.shingle_at):
            pos = hit_pos.get(h)
            if pos is not None:
                marked[i:i + n] = b"\x01" * n
                s_idx = index.doc.tokens[i].sentence
                if s_idx >= 0 and s_idx not in sent_src_pos:
                    sent_src_pos[s_idx] = pos
        result.update(_bridge_and_filter(index.doc, marked, gap=gap, min_run=min_run))

    # 2. Flex-aware n-gramy na rdzeniach/lematach (wykrywają podmianę końcówek fleksyjnych)
    st = source.stems
    stem_hit_pos: dict[int, int] = {}
    wanted_stems = index.stem_shingle_set
    for i in range(len(st) - n + 1):
        h = hash(tuple(st[i:i + n]))
        if h in wanted_stems and h not in stem_hit_pos:
            stem_hit_pos[h] = i
    if stem_hit_pos:
        marked_s = bytearray(total)
        for i, h in enumerate(index.stem_shingle_at):
            pos = stem_hit_pos.get(h)
            if pos is not None:
                marked_s[i:i + n] = b"\x01" * n
                s_idx = index.doc.tokens[i].sentence
                if s_idx >= 0 and s_idx not in sent_src_pos:
                    sent_src_pos[s_idx] = pos
        # Wyższy próg (min_run + 1 i ≥4 słowa treściowe) chroni przed fałszywymi zbiegami na rdzeniach
        result.update(
            _bridge_and_filter(index.doc, marked_s, gap=gap, min_run=max(min_run + 1, 9), min_content_in_run=4)
        )

    if excerpts_out is not None and source_text and result:
        matched_sents = {index.doc.tokens[i].sentence for i in result if index.doc.tokens[i].sentence >= 0}
        for s_idx in matched_sents:
            if s_idx in sent_src_pos:
                snippet = _extract_source_snippet(source_text, source, sent_src_pos[s_idx])
                if snippet:
                    excerpts_out[s_idx] = snippet
    return result


def _tfidf_vectors(sentences: list[list[str]], idf: dict[str, float]) -> list[dict[str, float]]:
    vectors = []
    for stems in sentences:
        tf = Counter(stems)
        vec = {t: c * idf.get(t, 1.0) for t, c in tf.items()}
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        vectors.append({t: v / norm for t, v in vec.items()})
    return vectors


def paraphrase_matches(
    index: DocumentIndex,
    source: SourceAnalysis,
    source_text: str,
    threshold: float = 0.6,
    min_shared: int = 4,
    min_content_words: int = 4,
    skip_sentences: set[int] | None = None,
) -> dict[int, tuple[float, str]]:
    doc = index.doc
    doc_sents = index.sentence_stems
    src_sents = source.sentence_stems
    if not src_sents:
        return {}

    # Jednostki źródłowe: pojedyncze zdania + okna 2-zdaniowe (łapią sklejanie/rozbijanie zdań)
    src_units_stems: list[list[str]] = list(src_sents)
    src_units_spans: list[tuple[int, int]] = list(source.sentence_spans)
    for j in range(len(src_sents) - 1):
        # Łącz sąsiednie zdania źródła, jeśli nie są bardzo długie
        if 2 <= len(src_sents[j]) <= 22 and 2 <= len(src_sents[j + 1]) <= 22:
            src_units_stems.append(src_sents[j] + src_sents[j + 1])
            src_units_spans.append((source.sentence_spans[j][0], source.sentence_spans[j + 1][1]))

    df: Counter[str] = Counter(index.doc_df)
    for stems in src_sents:
        df.update(set(stems))
    # Wygładzenie IDF — zapobiega zniekształceniom przy krótkich źródłach (snippety / abstrakty)
    n_docs = max(20, len(doc_sents) + len(src_sents))
    idf = {t: math.log((n_docs + 1) / (c + 1)) + 1.0 for t, c in df.items()}

    common_cutoff = max(50, int(len(src_units_stems) * 0.25))
    inverted: dict[str, list[int]] = defaultdict(list)
    for j, stems in enumerate(src_units_stems):
        for t in set(stems):
            inverted[t].append(j)
    src_vecs: dict[int, dict[str, float]] = {}

    def best_for_stems(stems: list[str], req_shared: int, req_threshold: float) -> tuple[float, str] | None:
        shared: Counter[int] = Counter()
        for t in set(stems):
            postings = inverted.get(t)
            if postings and len(postings) <= common_cutoff:
                shared.update(postings)
        candidates = [j for j, c in shared.items() if c >= req_shared]
        if not candidates:
            return None
        dvec = _tfidf_vectors([stems], idf)[0]
        best_j, best_score = -1, 0.0
        for j in candidates:
            svec = src_vecs.get(j)
            if svec is None:
                svec = src_vecs[j] = _tfidf_vectors([src_units_stems[j]], idf)[0]
            score = sum(v * svec.get(t, 0.0) for t, v in dvec.items())
            if score > best_score:
                best_j, best_score = j, score
        if best_score >= req_threshold:
            a, b = src_units_spans[best_j]
            return round(best_score, 3), " ".join(source_text[a:b].split())[:400]
        return None

    result: dict[int, tuple[float, str]] = {}
    for i, stems in enumerate(doc_sents):
        sent = doc.sentences[i]
        if sent.excluded or len(stems) < min_content_words:
            continue
        if skip_sentences and i in skip_sentences:
            continue
        # Krótkie zdania (4–5 słów treściowych) wymagają ostrzejszego progu, aby uniknąć fałszywych trafień
        req_shared = 3 if len(stems) < 6 else min_shared
        req_thr = max(threshold, 0.72) if len(stems) < 6 else threshold
        hit = best_for_stems(stems, req_shared, req_thr)
        if hit is not None:
            result[i] = hit

    # Okna 2-zdaniowe po stronie dokumentu: wykrywają jedno długie zdanie źródła rozbite przez autora na dwa krótsze
    for i in range(len(doc_sents) - 1):
        if i in result or (i + 1) in result:
            continue
        if skip_sentences and (i in skip_sentences or (i + 1) in skip_sentences):
            continue
        s1, s2 = doc.sentences[i], doc.sentences[i + 1]
        if s1.excluded or s2.excluded or s1.paragraph != s2.paragraph:
            continue
        combined = doc_sents[i] + doc_sents[i + 1]
        if len(combined) < 7 or len(doc_sents[i]) < 2 or len(doc_sents[i + 1]) < 2:
            continue
        hit = best_for_stems(combined, max(min_shared + 1, 5), max(threshold, 0.65))
        if hit is not None:
            result[i] = hit
            result[i + 1] = hit
    return result


def semantic_matches(
    index: DocumentIndex,
    source: SourceAnalysis,
    source_text: str,
    encoder,
    threshold: float,
    skip: set[int],
) -> tuple[dict[int, tuple[float, str]], bool]:
    from .semantic import MAX_SOURCE_SENTENCES, best_matches

    doc = index.doc
    doc_idx = [
        i for i, stems in enumerate(index.sentence_stems)
        if doc.sentences[i].excluded is None and len(stems) >= 4 and i not in skip
    ]
    if not doc_idx:
        return {}, False

    is_cross_lingual = index.lang in ("pl", "en") and source.lang in ("pl", "en") and index.lang != source.lang
    eligible_src = [j for j, stems in enumerate(source.sentence_stems) if len(stems) >= 4]
    if not eligible_src:
        return {}, is_cross_lingual

    if is_cross_lingual:
        # Źródło w innym języku (np. abstrakt EN z OpenAlex / Wikipedia EN):
        # przecięcie polskich i angielskich rdzeni to ~0, więc bierzemy początek (lead/abstrakt)
        # oraz równomierną próbkę dalszej treści.
        if len(eligible_src) <= MAX_SOURCE_SENTENCES:
            src_idx = eligible_src
        else:
            head = eligible_src[: MAX_SOURCE_SENTENCES // 2]
            tail = eligible_src[MAX_SOURCE_SENTENCES // 2:]
            step = max(1, len(tail) // (MAX_SOURCE_SENTENCES - len(head)))
            src_idx = sorted(set(head + tail[::step][: MAX_SOURCE_SENTENCES - len(head)]))
        eff_threshold = max(0.76, threshold - 0.03)
    else:
        # Limit kosztu: przy długim źródle model liczy MAX_SOURCE_SENTENCES zdań z największą liczbą
        # wspólnych rdzeni. Nic nie jest odrzucane z góry — czysta parafraza synonimiczna w krótkim
        # źródle nadal trafia do modelu.
        doc_stems = {s for i in doc_idx for s in index.sentence_stems[i]}
        scored = [
            (len(doc_stems.intersection(source.sentence_stems[j])), j)
            for j in eligible_src
        ]
        scored.sort(key=lambda t: -t[0])
        src_idx = sorted(j for _, j in scored[:MAX_SOURCE_SENTENCES])
        eff_threshold = threshold

    if not src_idx:
        return {}, is_cross_lingual
    doc_vecs = index.sentence_vectors(encoder, doc_idx)
    src_texts = [" ".join(source_text[a:b].split()) for a, b in (source.sentence_spans[j] for j in src_idx)]
    src_vecs = encoder.encode(src_texts)
    hits = {
        doc_idx[di]: (round(score, 3), src_texts[sj][:400])
        for di, sj, score in best_matches(doc_vecs, src_vecs, eff_threshold)
    }
    return hits, is_cross_lingual


def compare(
    index: DocumentIndex,
    source_text: str,
    *,
    paraphrase_threshold: float = 0.6,
    min_run: int = 8,
    encoder=None,
    semantic_threshold: float = 0.8,
) -> MatchResult:
    source = analyze_source(source_text)
    exact_excerpts: dict[int, str] = {}
    exact = exact_matches(index, source, min_run=min_run, source_text=source_text, excerpts_out=exact_excerpts)
    # zdania prawie w całości pokryte dopasowaniem dokładnym nie potrzebują analizy parafraz
    covered = set()
    for s in index.doc.sentences:
        if s.n_tokens and sum(1 for k in range(s.tok_start, s.tok_end) if k in exact) >= 0.8 * s.n_tokens:
            covered.add(s.index)
    para = paraphrase_matches(
        index, source, source_text, threshold=paraphrase_threshold, skip_sentences=covered
    )
    semantic: set[int] = set()
    cross_lingual: set[int] = set()
    if encoder is not None:
        sem, is_xl = semantic_matches(index, source, source_text, encoder, semantic_threshold, covered | set(para))
        para.update(sem)
        semantic = set(sem)
        if is_xl:
            cross_lingual = set(sem)
    return MatchResult(exact, para, semantic, exact_excerpts, cross_lingual)
