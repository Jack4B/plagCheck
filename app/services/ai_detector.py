"""AI Detection Engine — heurystyczna ocena cech typowych dla tekstu z LLM.

Sygnały (każdy w skali −1…+1, dodatni = "bardziej jak AI"):
  * burstiness — niska zmienność długości zdań,
  * markers — frazy-klisze typowe dla LLM („warto zauważyć”, „odgrywa kluczową rolę”…),
    dopasowywane na granicach słów bez duplikacji i bez terminologii dziedzinowej,
  * connectors — zdania zaczynające się od spójników-łączników („Ponadto”, „Co więcej”…),
  * lexical — równomierność i zróżnicowanie słownictwa (MATTR na oknie przesuwnym),
  * regularity — drobne nieregularności (działają jako sygnał „człowiek”, bez silnej kary za korektę),
  * dashes — pauzy (—) i półpauzy (–),
  * triads — wyliczenia trójkowe („X, Y i Z”) i struktury schematyczne,
  * paragraphs — jednorodność długości akapitów (tylko cały dokument),
  * smoothness — (profil full / APK) nienaturalnie równomierne przejścia semantyczne między zdaniami.

Sygnały łączymy ważoną sumą + funkcją logistyczną. Wynik jest szacunkiem,
nie dowodem — detektory AI mają wysoką stopę błędów, zwłaszcza dla
tekstów krótkich, technicznych lub redagowanych przez człowieka.
"""
from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass, field

from .preprocessor import Document
from .textutils import fold, is_content_word

# Frazy-klisze silnie nadreprezentowane w tekstach LLM po polsku (bez ogólnej terminologii dziedzinowej).
# Posortowane od najdłuższych przy kompilacji regexa — brak podwójnego zliczania podciągów.
STRONG_MARKERS = [
    "odgrywają kluczową rolę", "odgrywa kluczową rolę",
    "warto zwrócić uwagę", "warto zauważyć", "warto podkreślić", "warto pamiętać", "warto wspomnieć",
    "należy podkreślić", "należy zauważyć", "należy zaznaczyć",
    "w dzisiejszych czasach", "w dzisiejszym świecie", "w dobie cyfryzacji", "w dobie",
    "w dynamicznie zmieniającym się", "dynamicznie rozwijając", "dynamicznie zmieniając",
    "kluczowym elementem", "kluczowym aspektem", "istotnym aspektem",
    "nieodłącznym elementem", "nieodłączną częścią", "nieodłączny element",
    "szerokie spektrum", "szeroki wachlarz", "holistyczn", "wieloaspektow",
    "zyskuje na znaczeniu", "coraz większe znaczenie", "rosnące znaczenie",
    "stanowi fundament", "stanowią fundament", "nie sposób przecenić",
    "nie ulega wątpliwości", "otwiera nowe możliwości", "przekłada się na",
    "kluczowe znaczenie", "kluczowe wyzwani", "podsumowując", "reasumując",
    "co więcej", "kompleksowe strategi", "kompleksowe podejści",
]
WEAK_MARKERS = [
    "ponadto", "dodatkowo", "w rezultacie", "w efekcie", "w konsekwencji",
    "w kontekście", "w świetle", "na przestrzeni lat", "w obliczu",
    "przyczynia się do", "przyczyniają się do", "bez wątpienia", "niewątpliwie",
    "zarówno", "niezwykle", "istotne jest", "kluczowe jest",
]
CONNECTOR_STARTS = [
    "ponadto", "co więcej", "dodatkowo", "warto", "należy", "w rezultacie", "w efekcie",
    "jednakże", "podsumowując", "reasumując", "w związku z tym", "w konsekwencji", "z kolei",
    "przede wszystkim", "niemniej", "tym samym", "dzięki temu", "w ten sposób", "kluczowe",
]

# Rdzenie (krótsze prefiksy) dostają \w* na końcu, pełne frazy — twardą granicę słowa \b.
_PREFIX_STEMS = {
    "holistyczn", "wieloaspektow", "dynamicznie rozwijajac", "dynamicznie zmieniajac",
    "kluczowe wyzwani", "kompleksowe strategi", "kompleksowe podejsci",
}


def _compile_markers(strong: list[str], weak: list[str]) -> tuple[re.Pattern, dict[str, tuple[str, float]]]:
    entries: list[tuple[str, str, float]] = []
    seen: set[str] = set()
    for orig in strong:
        f = fold(orig)
        if f not in seen:
            seen.add(f)
            entries.append((f, orig, 1.0))
    for orig in weak:
        f = fold(orig)
        if f not in seen:
            seen.add(f)
            entries.append((f, orig, 0.35))
    # Najdłuższe najpierw, żeby „odgrywa kluczową rolę” nie zliczyło się drugi raz jako krótsza fraza.
    entries.sort(key=lambda e: -len(e[0]))
    parts = []
    meta: dict[str, tuple[str, float]] = {}
    for f, orig, weight in entries:
        pat = re.escape(f) + (r"\w*" if f in _PREFIX_STEMS else r"\b")
        parts.append(r"\b" + pat)
        meta[f] = (orig, weight)
    return re.compile("|".join(parts)), meta


_MARKER_RE, _MARKER_META = _compile_markers(STRONG_MARKERS, WEAK_MARKERS)
_CONNECTOR_RE = re.compile(
    r"^(?:" + "|".join(re.escape(fold(c)) for c in sorted(CONNECTOR_STARTS, key=len, reverse=True)) + r")\b"
)
_TRIAD_RE = re.compile(r"\b\w+,\s+\w+(?:\s+\w+)?,?\s+(?:i|oraz|a także)\s+\w+", re.UNICODE)
_COLON_LEAD_RE = re.compile(r"^[A-ZĄĆĘŁŃÓŚŹŻ][\w\s-]{2,40}:\s+\S")

WEIGHTS = {
    "burstiness": 1.25,
    "markers": 1.55,
    "connectors": 0.95,
    "lexical": 0.65,
    "regularity": 0.45,
    "dashes": 0.5,
    "triads": 0.45,
    "paragraphs": 0.6,
    "smoothness": 0.7,
}
BIAS = -0.35
MIN_WORDS_FOR_VERDICT = 120
CHUNK_WORDS = 250

FEATURE_LABELS = {
    "burstiness": "Zmienność długości zdań (burstiness)",
    "markers": "Frazy-klisze typowe dla tekstów AI",
    "connectors": "Zdania zaczynające się od łączników",
    "lexical": "Zróżnicowanie leksykalne (MATTR)",
    "regularity": "Nieregularności językowe (literówki, interpunkcja)",
    "dashes": "Myślniki (pauzy — i półpauzy –)",
    "triads": "Wyliczenia trójkowe i schematyczne nagłówki",
    "paragraphs": "Jednorodność długości akapitów",
    "smoothness": "Jednostajność przejść semantycznych między zdaniami",
}


def _clamp(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


@dataclass
class Signals:
    values: dict[str, float] = field(default_factory=dict)  # sygnał −1…+1
    raw: dict[str, float] = field(default_factory=dict)  # wartość mierzona
    found_markers: dict[str, int] = field(default_factory=dict)

    def top_markers(self, n: int) -> list[str]:
        return [m for m, _ in sorted(self.found_markers.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]

    def probability(self) -> float:
        z = BIAS + sum(WEIGHTS[k] * v for k, v in self.values.items() if k in WEIGHTS)
        return 1.0 / (1.0 + math.exp(-z))

    def reasons(self, top: int = 3) -> list[dict]:
        items = sorted(self.values.items(), key=lambda kv: -abs(WEIGHTS.get(kv[0], 0.0) * kv[1]))
        out = []
        for key, value in items[:top]:
            if abs(value) < 0.15:
                continue
            out.append(
                {
                    "feature": key,
                    "label": FEATURE_LABELS[key],
                    "direction": "ai" if value > 0 else "human",
                    "signal": round(value, 2),
                    "value": round(self.raw.get(key, 0.0), 3),
                    "description": _describe(key, value, self.raw.get(key, 0.0)),
                }
            )
        return out


def _num(x: float, digits: int) -> str:
    return f"{x:.{digits}f}".replace(".", ",")  # polski przecinek dziesiętny


def _describe(key: str, signal: float, raw: float) -> str:
    ai = signal > 0
    strong = abs(signal) >= 0.5
    if key == "burstiness":
        if ai:
            return (f"Współczynnik zmienności długości zdań {_num(raw, 2)} — zdania o "
                    + ("bardzo podobnej długości (typowe dla AI)." if strong else "dość podobnej długości."))
        return f"Współczynnik zmienności długości zdań {_num(raw, 2)} — " + ("duża" if strong else "umiarkowana") + " naturalna zmienność."
    if key == "markers":
        return f"Frazy-klisze AI: {_num(raw, 1)} na 1000 słów" + (" — wyraźna nadreprezentacja." if ai else ".")
    if key == "connectors":
        return f"{raw * 100:.0f}% zdań zaczyna się od łącznika typu „Ponadto”, „Co więcej”."
    if key == "lexical":
        if ai:
            return f"Wskaźnik zróżnicowania słownictwa (MATTR) {_num(raw, 2)} — słownictwo powtarzalne i schematyczne."
        return f"Wskaźnik zróżnicowania słownictwa (MATTR) {_num(raw, 2)} — naturalne bogactwo słownictwa."
    if key == "regularity":
        return (f"Nieregularności: {_num(raw, 1)} na 1000 słów — "
                + ("brak potknięć redakcyjnych." if ai else "naturalne drobne nieregularności językowe."))
    if key == "dashes":
        return f"Myślniki: {_num(raw, 1)} na 1000 słów (pauza liczona w całości, półpauza w połowie)."
    if key == "triads":
        return f"Wyliczenia trójkowe i schematyczne punkty: {_num(raw, 2)} na zdanie."
    if key == "paragraphs":
        return f"Zmienność długości akapitów {_num(raw, 2)}" + ((" — bardzo jednolite akapity." if strong else " — dość jednolite akapity.") if ai else ".")
    if key == "smoothness":
        if ai:
            return f"Średnia spójność sąsiednich zdań {_num(raw, 2)} — nienaturalnie gładkie i jednostajne przejścia."
        return f"Średnia spójność sąsiednich zdań {_num(raw, 2)} — naturalne skoki i zmiany wątku."
    return ""


def _sentence_lengths(doc: Document, sentences) -> list[int]:
    return [s.n_tokens for s in sentences if s.n_tokens >= 2]


def _count_irregularities(text: str, sentences_text: list[str]) -> int:
    count = 0
    count += len(re.findall(r"\b(\w{2,})\s+\1\b", text, flags=re.IGNORECASE))  # powtórzone słowo
    count += len(re.findall(r"[,;:](?=[A-Za-zĄĆĘŁŃÓŚŹŻąćęłńóśźż])", text))  # brak spacji po przecinku
    count += len(re.findall(r" [,.;:!?]", text))  # spacja przed interpunkcją
    count += len(re.findall(r"[!?.]{2,}(?<!\.\.\.)", text))  # "!!", "?!", ".."
    count += sum(1 for s in sentences_text if s[:1].islower())  # mała litera na początku zdania
    return count


def _mattr(stems: list[str], window: int = 60) -> float | None:
    """Moving-Average Type-Token Ratio — bogactwo leksykalne odporne na długość dokumentu."""
    if len(stems) < window:
        return None
    counts: dict[str, int] = {}
    for w in stems[:window]:
        counts[w] = counts.get(w, 0) + 1
    total = len(counts) / window
    n_win = 1
    for i in range(window, len(stems)):
        old = stems[i - window]
        counts[old] -= 1
        if counts[old] == 0:
            del counts[old]
        new = stems[i]
        counts[new] = counts.get(new, 0) + 1
        total += len(counts) / window
        n_win += 1
    return total / n_win


def _match_key(matched_text: str) -> tuple[str, float]:
    direct = _MARKER_META.get(matched_text)
    if direct is not None:
        return direct
    for prefix in _PREFIX_STEMS:
        if matched_text.startswith(prefix):
            return _MARKER_META[prefix]
    return matched_text, 0.35


def _semantic_smoothness(doc: Document, sentences, encoder) -> tuple[float, float] | None:
    """Mierzy gładkość przejść semantycznych cos(s_i, s_{i+1}) przy użyciu już załadowanego enkodera."""
    if encoder is None or len(sentences) < 6:
        return None
    try:
        import numpy as np

        sample = sentences[:60]
        texts = [" ".join(doc.sentence_text(s).split()) for s in sample]
        vecs = np.asarray(encoder.encode(texts))
        if len(vecs) < 6:
            return None
        adj = (vecs[:-1] * vecs[1:]).sum(axis=1)
        mean = float(np.mean(adj))
        std = float(np.std(adj))
        # Wysoka średnia spójność przy małym rozrzucie sugeruje styl generowany przez LLM.
        sig = _clamp((mean - 0.50) / 0.18 + (0.14 - std) / 0.10 * 0.4, -0.8, 0.9)
        return mean, sig
    except Exception:
        return None


def compute_signals(doc: Document, sentences, include_paragraphs: bool = False, encoder=None) -> Signals:
    sig = Signals()
    words = sum(s.n_tokens for s in sentences)
    if words == 0:
        return sig
    texts = [doc.sentence_text(s) for s in sentences]
    joined = " ".join(texts)
    folded = fold(joined)
    per_k = 1000.0 / words

    lengths = _sentence_lengths(doc, sentences)
    if len(lengths) >= 3:
        mean = statistics.mean(lengths)
        cv = statistics.pstdev(lengths) / mean if mean else 0.0
        sig.raw["burstiness"] = cv
        sig.values["burstiness"] = _clamp((0.55 - cv) / 0.25)

    marker_score = 0.0
    for m in _MARKER_RE.finditer(folded):
        orig, weight = _match_key(m.group(0))
        marker_score += weight
        sig.found_markers[orig] = sig.found_markers.get(orig, 0) + 1
    density = marker_score * per_k
    sig.raw["markers"] = density
    sig.values["markers"] = _clamp((density - 3.5) / 6.0)

    if texts:
        starts = sum(1 for t in texts if _CONNECTOR_RE.match(fold(t[:40]).lstrip("„\"( ")))
        ratio = starts / len(texts)
        sig.raw["connectors"] = ratio
        sig.values["connectors"] = _clamp((ratio - 0.12) / 0.2)

    content_stems = [
        t.stem
        for s in sentences
        for t in doc.tokens[s.tok_start:s.tok_end]
        if is_content_word(t.folded)
    ]
    mattr = _mattr(content_stems)
    if mattr is not None:
        sig.raw["lexical"] = mattr
        # W języku polskim MATTR na rdzeniach słów treściowych ~0.78–0.90 dla człowieka;
        # powtarzalny tekst schematyczny (lub bardzo wąskie słownictwo) spada poniżej ~0.76.
        sig.values["lexical"] = _clamp((0.77 - mattr) / 0.14, -0.7, 0.8)

    irregular = _count_irregularities(joined, texts) * per_k
    sig.raw["regularity"] = irregular
    # Brak literówek daje tylko bardzo lekki impuls (+0.10), aby nie karać tekstów po korekcie Worda;
    # obecność naturalnych nieregularności nadal mocno wskazuje na człowieka (do -1.0).
    sig.values["regularity"] = _clamp(0.10 - irregular * 0.4, -1.0, 0.10)

    # Półpauza ze spacjami to poprawna polska typografia (Word wstawia ją sam przy „ - ”),
    # więc liczy się w połowie; pauza (—) w polskim tekście to głównie nawyk modeli.
    dashes = (joined.count("—") + 0.5 * joined.count(" – ")) * per_k
    sig.raw["dashes"] = dashes
    sig.values["dashes"] = _clamp(dashes / 6.0, 0.0, 1.0)

    colon_leads = sum(1 for t in texts if _COLON_LEAD_RE.match(t.strip()))
    triads = (len(_TRIAD_RE.findall(joined)) + 0.6 * colon_leads) / max(1, len(texts))
    sig.raw["triads"] = triads
    sig.values["triads"] = _clamp((triads - 0.12) / 0.3, -0.3, 1.0)

    if include_paragraphs:
        para_words: dict[int, int] = {}
        for s in sentences:
            para_words[s.paragraph] = para_words.get(s.paragraph, 0) + s.n_tokens
        plens = [n for n in para_words.values() if n >= 15]
        if len(plens) >= 4:
            mean = statistics.mean(plens)
            cv = statistics.pstdev(plens) / mean if mean else 0.0
            sig.raw["paragraphs"] = cv
            sig.values["paragraphs"] = _clamp((0.5 - cv) / 0.3)

    if encoder is not None:
        sm = _semantic_smoothness(doc, sentences, encoder)
        if sm is not None:
            sig.raw["smoothness"] = sm[0]
            sig.values["smoothness"] = sm[1]
    return sig


def _label(p: float) -> str:
    if p < 0.35:
        return "niskie"
    if p < 0.65:
        return "niejednoznaczne"
    return "podwyższone"


def _chunks(doc: Document, sentences) -> list[list]:
    chunks, current, words = [], [], 0
    for s in sentences:
        if current and (words >= CHUNK_WORDS or s.paragraph != current[-1].paragraph and words >= CHUNK_WORDS * 0.6):
            chunks.append(current)
            current, words = [], 0
        current.append(s)
        words += s.n_tokens
    if current:
        if chunks and words < CHUNK_WORDS * 0.4:
            chunks[-1].extend(current)
        else:
            chunks.append(current)
    return chunks


def detect_ai(doc: Document, encoder=None) -> dict:
    sentences = [s for s in doc.sentences if s.excluded is None and s.n_tokens >= 2]
    words = sum(s.n_tokens for s in sentences)
    if words < MIN_WORDS_FOR_VERDICT:
        return {
            "percent": None,
            "label": "za mało tekstu",
            "confidence": "brak",
            "words": words,
            "reasons": [],
            "chunks": [],
            "markers": [],
        }
    doc_sig = compute_signals(doc, sentences, include_paragraphs=True, encoder=encoder)
    chunk_results = []
    for idx, chunk in enumerate(_chunks(doc, sentences)):
        sig = compute_signals(doc, chunk)
        p = sig.probability()
        chunk_results.append(
            {
                "index": idx,
                "start": chunk[0].start,
                "end": chunk[-1].end,
                "words": sum(s.n_tokens for s in chunk),
                "percent": round(_clamp(p, 0.03, 0.97) * 100),
                "label": _label(p),
                "reasons": sig.reasons(),
                "markers": sig.top_markers(12),
                "excerpt": " ".join(doc.text[chunk[0].start:chunk[-1].end].split())[:220],
            }
        )
    # wynik dokumentu: średnia ważona fragmentów + sygnał całego dokumentu
    if chunk_results:
        weighted = sum(c["percent"] * c["words"] for c in chunk_results) / sum(c["words"] for c in chunk_results)
    else:
        weighted = doc_sig.probability() * 100
    p_doc = 0.5 * doc_sig.probability() * 100 + 0.5 * weighted
    p_doc = _clamp(p_doc, 3, 97)
    # Skala pewności rosnąca (celowo bez „wysokiej” — wynik jest szacunkiem heurystycznym).
    confidence = "niska" if words < 500 else ("umiarkowana" if words < 2000 else "średnia")
    return {
        "percent": round(p_doc),
        "label": _label(p_doc / 100),
        "confidence": confidence,
        "words": words,
        "reasons": doc_sig.reasons(top=5),
        "markers": doc_sig.top_markers(25),
        "chunks": chunk_results,
    }
