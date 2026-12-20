"""Report Generator — składa wynik analizy w strukturę JSON (dla frontendu)
oraz w samodzielny plik HTML (eksport; do PDF przez „Drukuj → Zapisz jako PDF”).
"""
from __future__ import annotations

import html
from array import array
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .. import __version__
from .preprocessor import Document

DISCLAIMER = (
    "To nie jest zamiennik JSA ani komercyjnych detektorów AI. Wyniki mają charakter "
    "pomocniczy i mogą zawierać fałszywe trafienia. Narzędzie służy wyłącznie do samokontroli "
    "własnych prac. ORPPD i prywatne bazy prac studenckich nie są przeszukiwane."
)

LABEL_NONE, LABEL_EXACT, LABEL_PARA, LABEL_EXCLUDED = 0, 1, 2, 3
LABEL_NAMES = {LABEL_NONE: "plain", LABEL_EXACT: "exact", LABEL_PARA: "paraphrase", LABEL_EXCLUDED: "excluded"}
KIND_LABELS = {
    "web": "internet",
    "wikipedia": "Wikipedia",
    "wikipedia_en": "Wikipedia (EN)",
    "scholar": "publikacja naukowa",
    "local": "baza lokalna",
}
EXCLUDED_NAMES = {
    "quote": "cytat",
    "bibliography": "bibliografia",
    "toc": "spis treści",
    "legal": "akt prawny",
}


@dataclass
class SourceHit:
    id: int
    kind: str  # web | local | wikipedia | wikipedia_en | scholar
    title: str
    url: str | None
    exact_tokens: set[int] = field(default_factory=set)
    paraphrases: dict[int, tuple[float, str]] = field(default_factory=dict)
    queries_matched: int = 0
    semantic: set[int] = field(default_factory=set)
    via: str | None = None  # "archive" = kopia z Internet Archive, "snippet" = tylko fragmenty z wyszukiwarki
    exact_excerpts: dict[int, str] = field(default_factory=dict)  # sent_idx -> fragment źródła
    cross_lingual: set[int] = field(default_factory=set)  # zdania wykryte jako możliwe tłumaczenie (EN→PL)


def _token_labels(doc: Document, sources: list[SourceHit]):
    n = len(doc.tokens)
    labels = bytearray(n)
    owner = array("i", [0]) * n
    for i, t in enumerate(doc.tokens):
        if t.excluded:
            labels[i] = LABEL_EXCLUDED
    # źródła z największym wkładem mają pierwszeństwo przy przypisaniu tokenu
    ordered = sorted(sources, key=lambda s: -(len(s.exact_tokens) + 3 * len(s.paraphrases)))
    for src in ordered:
        for i in src.exact_tokens:
            if labels[i] == LABEL_NONE:
                labels[i] = LABEL_EXACT
                owner[i] = src.id
    for src in ordered:
        for s_idx in src.paraphrases:
            s = doc.sentences[s_idx]
            for i in range(s.tok_start, s.tok_end):
                if labels[i] == LABEL_NONE:
                    labels[i] = LABEL_PARA
                    owner[i] = src.id
    return labels, owner


def _segments(doc: Document, labels, owner, chunks: list[dict], id_map: dict[int, int]) -> list[dict]:
    """Buduje segmenty raportu na przedziałach tokenów i chunków AI (O(N_tokenów) zamiast znak-po-znaku)."""
    text = doc.text
    n_chars = len(text)
    if n_chars == 0:
        return []
    tokens = doc.tokens

    # 1. Przedziały oznaczone z tokenów: (start, end, label, owner_id, reason, sentence_idx)
    runs: list[tuple[int, int, int, int, str | None, int | None]] = []
    for i, t in enumerate(tokens):
        lab = labels[i]
        if lab == LABEL_NONE:
            continue
        own = id_map.get(owner[i], 0) if owner[i] else 0
        if lab in (LABEL_EXACT, LABEL_PARA) and own == 0:
            continue
        end = t.end
        if i + 1 < len(tokens):
            nlab = labels[i + 1]
            nown = id_map.get(owner[i + 1], 0) if owner[i + 1] else 0
            if nlab == lab and nown == own and (lab != LABEL_EXCLUDED or tokens[i + 1].excluded == t.excluded):
                gap = text[t.end:tokens[i + 1].start]
                if "\n" not in gap:
                    end = tokens[i + 1].start
        sent_idx = t.sentence if lab in (LABEL_EXACT, LABEL_PARA) and t.sentence >= 0 else None
        reason = t.excluded if lab == LABEL_EXCLUDED else None
        if runs and runs[-1][1] == t.start and runs[-1][2:] == (lab, own, reason, sent_idx):
            prev = runs[-1]
            runs[-1] = (prev[0], end, lab, own, reason, sent_idx)
        else:
            runs.append((t.start, end, lab, own, reason, sent_idx))

    # 2. Granice przedziałów: połączenie końców runów + granic chunków AI.
    chunk_spans = sorted((max(0, ch["start"]), min(n_chars, ch["end"]), ch["index"]) for ch in chunks if ch["start"] < ch["end"])
    cuts = {0, n_chars}
    for a, b, *_ in runs:
        cuts.add(a)
        cuts.add(b)
    for a, b, _ in chunk_spans:
        cuts.add(a)
        cuts.add(b)
    points = sorted(cuts)

    # 3. Szybkie scalenie posortowanych przedziałów.
    segments: list[dict] = []
    ri, ci = 0, 0
    for p_idx in range(len(points) - 1):
        a, b = points[p_idx], points[p_idx + 1]
        if a >= b:
            continue
        while ri < len(runs) and runs[ri][1] <= a:
            ri += 1
        while ci < len(chunk_spans) and chunk_spans[ci][1] <= a:
            ci += 1
        if ri < len(runs) and runs[ri][0] <= a < runs[ri][1]:
            _, _, lab, own, reason, sent_idx = runs[ri]
        else:
            lab, own, reason, sent_idx = LABEL_NONE, 0, None, None
        ch_idx = chunk_spans[ci][2] if ci < len(chunk_spans) and chunk_spans[ci][0] <= a < chunk_spans[ci][1] else None

        # Łącz sąsiednie identyczne segmenty (np. czysty tekst między runami w tym samym chunku)
        if segments:
            prev = segments[-1]
            if (
                prev["type"] == LABEL_NAMES[lab]
                and prev["source"] == (own or None)
                and prev["chunk"] == ch_idx
                and prev.get("sentence") == sent_idx
                and prev.get("reason") == (EXCLUDED_NAMES.get(reason, "wyłączone") if lab == LABEL_EXCLUDED else None)
            ):
                prev["text"] += text[a:b]
                continue

        seg: dict = {
            "text": text[a:b],
            "type": LABEL_NAMES[lab],
            "source": own or None,
            "chunk": ch_idx,
        }
        if sent_idx is not None:
            seg["sentence"] = sent_idx
        if lab == LABEL_EXCLUDED:
            seg["reason"] = EXCLUDED_NAMES.get(reason, "wyłączone")
        segments.append(seg)
    return segments


def build_report(
    *,
    doc: Document,
    filename: str,
    sources: list[SourceHit],
    phrases: list[dict],
    ai: dict | None,
    options: dict,
    warnings: list[str],
    search_info: dict,
) -> dict:
    labels, owner = _token_labels(doc, sources)
    eligible = sum(1 for t in doc.tokens if t.excluded is None)
    exact = sum(1 for lab in labels if lab == LABEL_EXACT)
    para = sum(1 for lab in labels if lab == LABEL_PARA)
    pct = lambda k: round(100.0 * k / eligible, 1) if eligible else 0.0  # noqa: E731

    raw_rows: list[tuple[SourceHit, dict]] = []
    for src in sources:
        assigned = sum(1 for i, o in enumerate(owner) if o == src.id and labels[i] in (LABEL_EXACT, LABEL_PARA))
        total_exact = sum(1 for i in src.exact_tokens if doc.tokens[i].excluded is None)
        if assigned == 0 and total_exact == 0:
            continue
        raw_rows.append(
            (
                src,
                {
                    "id": src.id,
                    "kind": src.kind,
                    "title": src.title or src.url or "Źródło",
                    "url": src.url,
                    "percent": pct(assigned),
                    "assigned_words": assigned,
                    "matched_words": total_exact,
                    "paraphrases": len(src.paraphrases),
                    "queries_matched": src.queries_matched,
                    "via": src.via,
                    "cross_lingual": bool(src.cross_lingual),
                },
            )
        )
    # Sortowanie malejąco po udziale i spójna renumeracja 1..N (brak luk i pomieszanych numerów).
    raw_rows.sort(key=lambda pair: (-pair[1]["percent"], -pair[1]["matched_words"], -pair[1]["paraphrases"]))
    id_map: dict[int, int] = {}
    source_rows: list[dict] = []
    kept_sources: list[SourceHit] = []
    for new_id, (src, row) in enumerate(raw_rows, start=1):
        id_map[src.id] = new_id
        row["id"] = new_id
        source_rows.append(row)
        kept_sources.append(src)

    paraphrase_details = []
    exact_excerpts: dict[str, str] = {}
    for src in kept_sources:
        nid = id_map[src.id]
        for s_idx, (score, excerpt) in sorted(src.paraphrases.items()):
            method = "cross_lingual" if s_idx in src.cross_lingual else ("semantic" if s_idx in src.semantic else "tfidf")
            paraphrase_details.append(
                {
                    "source": nid,
                    "sentence_index": s_idx,
                    "method": method,
                    "score": score,
                    "sentence": " ".join(doc.sentence_text(doc.sentences[s_idx]).split())[:400],
                    "source_excerpt": excerpt,
                }
            )
        for s_idx, excerpt in src.exact_excerpts.items():
            exact_excerpts[f"{nid}:{s_idx}"] = excerpt

    chunks = (ai or {}).get("chunks") or []
    segments = _segments(doc, labels, owner, chunks, id_map)
    total_words = len(doc.tokens)
    return {
        "version": __version__,
        "filename": filename,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stats": {
            "words": total_words,
            "eligible_words": eligible,
            "excluded_words": total_words - eligible,
            "excluded_by_reason": {EXCLUDED_NAMES.get(k, k): v for k, v in doc.excluded_reasons.items()},
            "sentences": len(doc.sentences),
            "paragraphs": len(doc.paragraphs),
            "characters": len(doc.text),
        },
        "similarity": {
            "percent": pct(exact + para),
            "exact_percent": pct(exact),
            "paraphrase_percent": pct(para),
        },
        "sources": source_rows,
        "paraphrases": paraphrase_details[:200],
        "exact_excerpts": exact_excerpts,
        "segments": segments,
        "phrases": phrases,
        "ai": ai,
        "search": search_info,
        "options": options,
        "warnings": warnings,
        "disclaimer": DISCLAIMER,
    }


# --------------------------------------------------------------------- HTML


_HTML_CSS = """
:root{--bg:#fff;--fg:#1d2230;--muted:#5d6577;--border:#dde1ea;--surface:#f4f6fa;--exact:#ffd6d1;--para:#ffeab8;--sup:#a1352a}
@media (prefers-color-scheme:dark){:root{--bg:#12151c;--fg:#e6e8ee;--muted:#9aa2b5;--border:#2e3444;--surface:#1a1e27;--exact:#5b2621;--para:#4d3a10;--sup:#ff8a7a}}
body{font:15px/1.6 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--fg);max-width:960px;margin:24px auto;padding:0 16px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:28px 0 8px;border-bottom:1px solid var(--border);padding-bottom:4px}
a{color:inherit}.muted{color:var(--muted);font-size:13px}.kpis{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}
.kpi{border:1px solid var(--border);border-radius:10px;padding:10px 14px;min-width:150px}.kpi b{display:block;font-size:24px}
table{border-collapse:collapse;width:100%;font-size:13px}td,th{border-bottom:1px solid var(--border);padding:6px;text-align:left;vertical-align:top}
.doc{white-space:pre-wrap;border:1px solid var(--border);border-radius:10px;padding:16px;font-size:14px}
mark.exact{background:var(--exact);color:inherit}mark.paraphrase{background:var(--para);color:inherit}
span.excluded{color:var(--muted);text-decoration:line-through;text-decoration-color:var(--border)}
sup{font-size:10px;color:var(--sup);font-weight:600}.disclaimer{background:var(--surface);border-left:4px solid #5b6b8c;padding:10px 14px;font-size:13px}
.para-item{border-bottom:1px solid var(--border);padding:8px 0;font-size:13px}
@media print{:root{--bg:#fff;--fg:#000;--muted:#444;--border:#ccc;--surface:#f4f4f4;--exact:#ffd6d1;--para:#ffeab8;--sup:#a1352a}body{margin:0}.doc{border:none;padding:0}a{color:inherit}}
"""


def _pct(value) -> str:
    return f"{value}%".replace(".", ",")  # polski przecinek dziesiętny


VIA_LABELS = {
    "archive": "kopia z Internet Archive",
    "snippet": "tylko fragment z wyników wyszukiwania",
}

METHOD_LABELS = {
    "tfidf": "leksykalna",
    "semantic": "znaczeniowa (synonimy)",
    "cross_lingual": "możliwe tłumaczenie (EN→PL)",
}


def report_to_html(report: dict) -> str:
    e = html.escape
    sim = report["similarity"]
    ai = report.get("ai") or {}
    src_ids = {s["id"] for s in report["sources"]}
    parts = [
        "<!doctype html><html lang='pl'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        f"<title>Raport — {e(report['filename'])}</title><style>{_HTML_CSS}</style></head><body>",
        f"<h1>Raport podobieństwa: {e(report['filename'])}</h1>",
        f"<div class='muted'>Wygenerowano {e(report['created_at'])} · PlagCheck {e(str(report['version']))}</div>",
        f"<p class='disclaimer'>{e(report['disclaimer'])}</p>",
        "<div class='kpis'>",
        f"<div class='kpi'>Podobieństwo<b>{_pct(sim['percent'])}</b><span class='muted'>dokładne {_pct(sim['exact_percent'])} · parafrazy {_pct(sim['paraphrase_percent'])}</span></div>",
        f"<div class='kpi'>Prawdopodobieństwo AI<b>{'—' if ai.get('percent') is None else _pct(ai['percent'])}</b><span class='muted'>{e(str(ai.get('label', '')))}</span></div>",
        f"<div class='kpi'>Słowa<b>{report['stats']['words']}</b><span class='muted'>wyłączone: {report['stats']['excluded_words']}</span></div>",
        f"<div class='kpi'>Źródła<b>{len(report['sources'])}</b></div>",
        "</div>",
        "<h2>Źródła</h2>",
    ]
    if report["sources"]:
        parts.append("<table><tr><th>#</th><th>Źródło</th><th>Udział</th><th>Słowa</th><th>Parafrazy</th></tr>")
        for s in report["sources"]:
            link = f"<a href='{e(s['url'])}'>{e(s['title'])}</a><br><span class='muted'>{e(s['url'])}</span>" if s["url"] else e(s["title"])
            if s.get("via"):
                link += f"<br><span class='muted'>{e(VIA_LABELS.get(s['via'], s['via']))}</span>"
            if s.get("cross_lingual"):
                link += "<br><span class='muted'>możliwe tłumaczenie (EN→PL)</span>"
            parts.append(
                f"<tr><td>{s['id']}</td><td>{link} <span class='muted'>({e(KIND_LABELS.get(s['kind'], s['kind']))})</span></td>"
                f"<td>{_pct(s['percent'])}</td><td>{s['matched_words']}</td><td>{s['paraphrases']}</td></tr>"
            )
        parts.append("</table>")
    else:
        parts.append("<p class='muted'>Nie znaleziono pasujących źródeł.</p>")

    if report.get("paraphrases"):
        parts.append("<h2>Wykryte parafrazy</h2>")
        for p in report["paraphrases"][:50]:
            mlab = METHOD_LABELS.get(p.get("method", "tfidf"), p.get("method", ""))
            parts.append(
                f"<div class='para-item'><div class='muted'>Źródło [{p['source']}] · podobieństwo {round(p['score'] * 100)}% · {e(mlab)}</div>"
                f"<div><b>Twój tekst:</b> „{e(p['sentence'])}”</div>"
                f"<div class='muted'><b>Źródło:</b> „{e(p['source_excerpt'])}”</div></div>"
            )

    if ai.get("percent") is not None:
        parts.append("<h2>Sygnały AI</h2><ul>")
        for r in ai.get("reasons", []):
            parts.append(f"<li><b>{e(r['label'])}</b>: {e(r['description'])}</li>")
        parts.append("</ul>")
        if ai.get("chunks"):
            parts.append("<table><tr><th>Fragment</th><th>AI</th><th>Początek</th></tr>")
            for c in ai["chunks"]:
                parts.append(f"<tr><td>{c['index'] + 1}</td><td>{_pct(c['percent'])}</td><td>{e(c['excerpt'])}…</td></tr>")
            parts.append("</table>")

    parts.append("<h2>Tekst z podświetleniami</h2><p class='muted'><mark class='exact'>dopasowanie dokładne</mark> · <mark class='paraphrase'>parafraza</mark> · <span class='excluded'>wyłączone</span></p><div class='doc'>")
    segs = report["segments"]
    for k, seg in enumerate(segs):
        t = e(seg["text"])
        if seg["type"] in ("exact", "paraphrase"):
            nxt = segs[k + 1] if k + 1 < len(segs) else {}
            run_ends = nxt.get("source") != seg.get("source") or nxt.get("type") != seg["type"]
            sup = f"<sup>[{seg['source']}]</sup>" if run_ends and seg.get("source") in src_ids else ""
            parts.append(f"<mark class='{seg['type']}'>{t}</mark>{sup}")
        elif seg["type"] == "excluded":
            parts.append(f"<span class='excluded' title='{e(seg.get('reason', ''))}'>{t}</span>")
        else:
            parts.append(t)
    parts.append("</div>")
    if report.get("phrases"):
        parts.append("<h2>Frazy kontrolne</h2><ol>")
        for p in report["phrases"]:
            parts.append(f"<li><a href='{e(p['google_url'])}'>{e(p['text'])}</a> {'✔' if p.get('found') else ''}</li>")
        parts.append("</ol>")
    parts.append("</body></html>")
    return "".join(parts)
