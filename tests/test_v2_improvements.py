"""Testy regresyjne i funkcjonalne dla usprawnień PlagCheck v2.0."""
from __future__ import annotations

import gzip
import io
import json
import urllib.error
import urllib.request
import zipfile
import zlib
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app import db, jobs, mobile
from app.main import app
from app.pipeline import _select_ranked
from app.services import extractor, web_search
from app.services.ai_detector import compute_signals, detect_ai
from app.services.preprocessor import preprocess
from app.services.report import SourceHit, build_report, report_to_html
from app.services.similarity import DocumentIndex, compare
from app.services.textutils import detect_lang
from app.services.web_search import OpenAlexProvider, SearchError, SearchResult, normalize_url

OWNER = {"X-Owner-Token": "v" * 32}


# ------------------------------------------------------- bezpieczeństwo / RODO


def test_expired_job_is_hidden_even_before_cleanup():
    client = TestClient(app)
    res = client.post("/api/check", data={"text": "Słowo " * 30, "options": json.dumps({"web": False})}, headers=OWNER)
    job_id = res.json()["id"]
    with db.get_engine().begin() as conn:
        conn.execute(update(db.jobs).where(db.jobs.c.id == job_id).values(expires_at=db.utcnow() - timedelta(minutes=1)))
    assert client.get(f"/api/jobs/{job_id}", headers=OWNER).status_code == 404
    assert client.get(f"/api/jobs/{job_id}/report", headers=OWNER).status_code == 404


def test_search_cache_does_not_store_plaintext_query():
    secret_phrase = '"bardzo wrażliwy fragment pracy magisterskiej studenta"'
    db.cache_put("brave", secret_phrase, [{"url": "https://example.org", "title": "T", "snippet": "S"}])
    assert db.cache_get("brave", secret_phrase, 24) is not None
    with db.get_engine().connect() as conn:
        stored_queries = [r[0] for r in conn.execute(select(db.search_cache.c.query))]
    assert stored_queries == [""]


def test_mobile_session_token_protects_local_api(tmp_path, monkeypatch):
    for key in list(mobile.MOBILE_DEFAULTS) + list(mobile.EDITABLE) + ["SEMANTIC_MODEL"]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(mobile, "_state", {"port": None, "model_dir": "", "token": ""})
    port = mobile.start(str(tmp_path / "mdata"))
    token = mobile.get_session_token()
    assert len(token) >= 24

    # Bez tokenu obca aplikacja lokalna dostaje 401
    for path in ("/api/jobs", "/api/settings"):
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5)
        assert err.value.code == 401

    # Z poprawnym tokenem sesji API odpowiada 200
    for path in ("/api/jobs", "/api/settings"):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"X-Mobile-Token": token})
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200


def test_rate_limiting_and_docs_protection(monkeypatch):
    client = TestClient(app)
    monkeypatch.setenv("RATE_LIMIT_CHECKS_PER_HOUR", "2")
    body = {"text": "Przykładowe zdanie do analizy testowej. " * 10, "options": json.dumps({"web": False})}
    assert client.post("/api/check", data=body, headers=OWNER).status_code == 200
    assert client.post("/api/check", data=body, headers=OWNER).status_code == 200
    assert client.post("/api/check", data=body, headers=OWNER).status_code == 429

    monkeypatch.setenv("ACCESS_KEY", "super-tajne")
    assert client.get("/api/docs").status_code == 401
    assert client.get("/api/openapi.json").status_code == 401
    assert client.get("/api/openapi.json", headers={"X-Access-Key": "super-tajne"}).status_code == 200


def test_bounded_decompress_blocks_gzip_bomb_and_handles_raw_deflate():
    big = gzip.compress(b"A" * 5000)
    with pytest.raises(SearchError, match="zbyt duża"):
        web_search._bounded_decompress(big, "gzip", max_bytes=1000)
    assert web_search._bounded_decompress(big, "gzip", max_bytes=10_000) == b"A" * 5000

    # raw deflate (bez nagłówka zlib)
    comp = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    raw_deflate = comp.compress(b"Zazolc gesla jazn") + comp.flush()
    assert web_search._bounded_decompress(raw_deflate, "deflate", max_bytes=1000) == b"Zazolc gesla jazn"


def test_decode_html_detects_meta_charset_iso8859_2_and_cp1250():
    html_iso = '<html><head><meta charset="iso-8859-2"></head><body>Zażółć gęślą jaźń</body></html>'.encode("iso-8859-2")
    assert "Zażółć gęślą jaźń" in web_search._decode_html(html_iso, "text/html")

    html_cp = '<html><head><meta http-equiv="Content-Type" content="text/html; charset=windows-1250"></head><body>Źdźbło</body></html>'.encode("cp1250")
    assert "Źdźbło" in web_search._decode_html(html_cp, "text/html")


# ------------------------------------------------------- ekstraktory DOCX / PDF


def test_docx_nested_paragraph_not_duplicated_and_footnotes_extracted():
    W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    doc_xml = (
        f'<w:document xmlns:w="{W}"><w:body>'
        f'<w:p><w:r><w:t>Akapit główny. </w:t></w:r>'
        f'<w:r><w:drawing><w:txbxContent><w:p><w:r><w:t>Tekst w ramce.</w:t></w:r></w:p></w:txbxContent></w:drawing></w:r>'
        f'</w:p>'
        f'</w:body></w:document>'
    )
    fn_xml = (
        f'<w:footnotes xmlns:w="{W}">'
        f'<w:footnote w:id="1"><w:p><w:r><w:t>Przypis dolny z definicją.</w:t></w:r></w:p></w:footnote>'
        f'</w:footnotes>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)
        zf.writestr("word/footnotes.xml", fn_xml)
    text = extractor.extract_text("test.docx", buf.getvalue())
    assert text.count("Tekst w ramce.") == 1
    assert "Akapit główny." in text
    assert "Przypis dolny z definicją." in text


def test_zip_streaming_limit_blocks_oversized_xml(monkeypatch):
    monkeypatch.setattr(extractor, "MAX_XML_BYTES", 50)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", "x" * 200)
    with pytest.raises(extractor.ExtractionError, match="zbyt duży"):
        extractor.extract_text("bomb.docx", buf.getvalue())


def test_pdf_running_headers_and_page_joining():
    pages = [
        "Praca magisterska — Rozdział 1\nPierwsza część bardzo długiego zdania które nie kończy się na stronie\nStrona 1",
        "Praca magisterska — Rozdział 1\npierwszej lecz przechodzi płynnie na kolejną stronę dokumentu.\nStrona 2",
        "Praca magisterska — Rozdział 1\nTrzecia strona zawiera osobny akapit dotyczący badań społeczno-\ngospodarczych.\nStrona 3",
        "Praca magisterska — Rozdział 1\nCzwarta strona zamyka przykład testowy.\nStrona 4",
    ]
    cleaned = extractor._strip_pdf_running_headers(pages)
    assert all("Rozdział 1" not in p for p in cleaned)
    assert all("Strona" not in p for p in cleaned)
    joined = extractor._join_pdf_pages(cleaned)
    assert "nie kończy się na stronie pierwszej lecz przechodzi" in joined
    unhyph = extractor.re.sub(
        r"([A-Za-zĄĆĘŁŃÓŚŹŻąćęłńóśźż]{2,})-\n([A-Za-zĄĆĘŁŃÓŚŹŻąćęłńóśźż]+)",
        extractor._unhyphenate,
        joined,
    )
    assert "społeczno-gospodarczych" in unhyph


# -------------------------------------------- retrieval, similarity, cross-lingual


def test_normalize_url_and_select_ranked_quotas():
    assert normalize_url("https://Onet.pl/artykul/?utm_source=fb&id=5#top") == "https://onet.pl/artykul?id=5"

    class P:
        def __init__(self, name):
            self.name = name

    web_p, wiki_p = P("serper"), P("wikipedia")
    hits = {
        f"https://pl.wikipedia.org/wiki/{i}": {"url": f"https://pl.wikipedia.org/wiki/{i}", "title": f"W{i}",
                                                "hits": 5.0, "snippets": [], "phrases": set(), "provider": wiki_p}
        for i in range(10)
    }
    for i in range(4):
        hits[f"https://portal.pl/a{i}"] = {"url": f"https://portal.pl/a{i}", "title": f"P{i}",
                                           "hits": 2.0, "snippets": [], "phrases": {i}, "provider": web_p}
    ranked = _select_ranked(hits, limit=5)
    web_count = sum(1 for _, e in ranked if e["provider"].name == "serper")
    assert len(ranked) == 5 and web_count >= 3


def test_openalex_prefers_pdf_url(monkeypatch):
    payload = {"results": [{
        "id": "https://openalex.org/W1",
        "display_name": "Paper",
        "doi": "https://doi.org/10.1/x",
        "open_access": {"oa_url": "https://landing.example/article"},
        "best_oa_location": {"pdf_url": "https://repo.example/paper.pdf"},
        "abstract_inverted_index": {"Abstract": [0], "text": [1]},
    }]}
    monkeypatch.setattr(web_search, "_get_json", lambda url, **kw: payload)
    res = OpenAlexProvider().search("test query")
    assert res[0].url == "https://repo.example/paper.pdf"


def test_stem_shingles_and_split_sentence_paraphrase():
    src = (
        "Współczesne systemy rozproszone przetwarzają ogromne ilości strumieniowych danych pomiarowych "
        "w czasie rzeczywistym, zapewniając jednocześnie wysoką odporność na awarie sprzętowe."
    )
    # Zmiana końcówek fleksyjnych (liczba pojedyncza / inna forma) w środku zdania
    inflected = (
        "Współczesny system rozproszony przetwarza ogromną ilość strumieniowych danych pomiarowych "
        "w czasie rzeczywistym, zapewniając wysoką odporność na awarię sprzętową."
    )
    doc1 = preprocess(inflected)
    res1 = compare(DocumentIndex(doc1), src)
    assert not res1.is_empty
    assert res1.exact_tokens or res1.paraphrase_sentences
    if res1.exact_tokens:
        assert res1.exact_excerpts  # fragment źródła zapisany pod side-by-side

    # Jedno zdanie źródła rozbite na dwa krótsze zdania z przestawionym szykiem (bez 8-wyrazowej kopii)
    split_student = (
        "Ogromne ilości pomiarowych danych strumieniowych są przetwarzane przez nowoczesne systemy rozproszone. "
        "W czasie rzeczywistym gwarantują one wysoką odporność na sprzętowe awarie."
    )
    doc2 = preprocess(split_student)
    res2 = compare(DocumentIndex(doc2), src, paraphrase_threshold=0.55)
    assert res2.exact_tokens == set()
    assert res2.paraphrase_sentences == {0: res2.paraphrase_sentences[0], 1: res2.paraphrase_sentences[1]}
    assert len(res2.paraphrase_sentences) == 2


def test_cross_lingual_en_to_pl_semantic_detection():
    pl_doc = preprocess(
        "Sztuczna inteligencja rewolucjonizuje diagnostykę medyczną na całym świecie. "
        "Modele głębokiego uczenia potrafią wykrywać zmiany nowotworowe na wczesnym etapie choroby."
    )
    en_src = (
        "Artificial intelligence is revolutionizing medical diagnostics around the world. "
        "Deep learning models can detect cancerous lesions at an early stage of the disease."
    )
    assert detect_lang([t.folded for t in pl_doc.tokens]) == "pl"

    class FakeMultilingualEncoder:
        name = "fake-minilm"

        def encode(self, texts):
            # Drugie zdanie PL i drugie zdanie EN mapują się na ten sam wektor jednostkowy
            out = []
            for t in texts:
                lo = t.lower()
                if "nowotworowe" in lo or "cancerous" in lo:
                    out.append([1.0, 0.0])
                elif "diagnostyk" in lo or "diagnostics" in lo:
                    out.append([0.0, 1.0])
                else:
                    out.append([0.6, 0.8])
            return out

    pytest.importorskip("numpy")
    res = compare(DocumentIndex(pl_doc), en_src, encoder=FakeMultilingualEncoder(), semantic_threshold=0.8)
    assert res.cross_lingual_sentences == {0, 1}
    report = build_report(
        doc=pl_doc, filename="praca.docx",
        sources=[SourceHit(1, "scholar", "Medical AI", "https://example.org/p.pdf",
                           res.exact_tokens, res.paraphrase_sentences, 0, res.semantic_sentences,
                           None, res.exact_excerpts, res.cross_lingual_sentences)],
        phrases=[], ai=None, options={}, warnings=[], search_info={},
    )
    assert report["sources"][0]["cross_lingual"] is True
    assert report["paraphrases"][0]["method"] == "cross_lingual"


# ------------------------------------------------------------ raport i AI v2


def test_report_reindexes_sources_cleanly_and_drops_orphan_paraphrases():
    doc = preprocess(
        "Pierwsze zdanie ma dokładnie dziesięć słów dopasowanych do drugiego źródła bardzo wyraźnie. "
        "Drugie zdanie zostało przepisane jako parafraza z innego źródła o astronomii."
    )
    # Źródło 10 ma mniejszy udział (tylko parafraza przykryta przez źródło 20), źródło 20 ma duży udział
    s_big = SourceHit(20, "web", "Duże źródło", "https://big.example", set(range(0, 10)), {1: (0.85, "Astronomia.")})
    s_orphan = SourceHit(10, "web", "Przykryte źródło", "https://small.example", set(), {1: (0.7, "Inna.")})
    report = build_report(
        doc=doc, filename="t.docx", sources=[s_orphan, s_big], phrases=[], ai=None,
        options={}, warnings=[], search_info={},
    )
    assert [s["id"] for s in report["sources"]] == [1]
    assert report["sources"][0]["title"] == "Duże źródło"
    assert all(p["source"] == 1 for p in report["paraphrases"])
    assert all(s["source"] in (None, 1) for s in report["segments"])
    assert any(s.get("sentence") is not None for s in report["segments"] if s["type"] in ("exact", "paraphrase"))
    html_out = report_to_html(report)
    assert "Wykryte parafrazy" in html_out and "prefers-color-scheme:dark" in html_out


def test_ai_detector_v2_no_double_count_and_no_false_positive_on_clean_academic_text():
    # Brak podwójnego liczenia nakładających się fraz
    doc_m = preprocess("System odgrywa kluczową rolę w badaniach. " * 25)
    sig = compute_signals(doc_m, doc_m.sentences)
    assert sig.found_markers.get("odgrywa kluczową rolę") == 25
    assert "kluczową rolę" not in sig.found_markers

    # Czysty, zredagowany tekst akademicki z terminologią dziedzinową (bez literówek!) nie powinien być „podwyższone”
    academic_human = (
        "Badania przeprowadzono na grupie 42 studentów Politechniki Gdańskiej w semestrze zimowym 2024 roku. "
        "Celem eksperymentu była ocena efektywności energetycznej algorytmu sortowania oraz optymalizacja zużycia pamięci. "
        "Nie tylko zmierzono czas wykonania, ale także zarejestrowano temperaturę rdzeni procesora co pięć sekund.\n\n"
        "Wyniki okazały się zaskakujące. Przy tablicach mniejszych niż tysiąc elementów klasyczne sortowanie przez wstawianie "
        "wygrywało o 18 procent! Dopiero dla dużych zbiorów danych przewagę zyskiwał wariant hybrydowy oparty na kopcu. "
        "Co ciekawe, na starszych laptopach z dyskiem talerzowym różnica była niemal niezauważalna, bo wąskim gardłem pozostawał odczyt z pliku.\n\n"
        "Zrównoważony rozwój oprogramowania wymaga dziś patrzenia na realny pobór mocy, a nie wyłącznie na złożoność asymptotyczną. "
        "W laboratorium odnotowaliśmy spadki napięcia przy gwałtownym wzroście liczby wątków — szczególnie na układach mobilnych. "
        "To wymusiło zmianę konfiguracji testowej. Zamiast uruchamiać wszystkie próby jednym ciągiem, wprowadziliśmy dwuminutowe przerwy na schłodzenie obudowy.\n\n"
        "Ostateczna transformacja kodu zajęła trzy tygodnie i uprościła strukturę modułu o blisko 300 linii. "
        "Pozwala to na łatwiejszą konserwację w kolejnych projektach kół naukowych oraz szybsze wdrażanie poprawek przez nowych członków zespołu."
    )
    res = detect_ai(preprocess(academic_human))
    assert res["percent"] is not None
    assert res["label"] != "podwyższone", res
    assert res["percent"] < 55, res
