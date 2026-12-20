# 015 — Pakiet ulepszeń PlagCheck v2.0 (bezpieczeństwo, skuteczność, cross-lingual, AI v2, UX)

**Kontekst.** Po audycie kodu v1.4.8 zidentyfikowano pięć obszarów ograniczających bezpieczeństwo, wykrywalność i ergonomię: otwarty lokalny port w APK, brak limitów dekompresji ZIP/Gzip, zbyt długie frazy wyłącznie w cudzysłowie blokujące znajdowanie parafraz w sieci, fałszywe alarmy detektora AI na tekstach akademickich oraz brak widoku porównania konkretnych zdań w raporcie.

**Wprowadzone rozwiązania.**
1. **Bezpieczeństwo i RODO:**
   - W trybie mobilnym (`app/mobile.py`, `MainActivity.kt`) generowany jest losowy token sesyjny `X-Mobile-Token` — obce aplikacje na telefonie nie odczytają API na `127.0.0.1`.
   - Strumieniowy limit czytania ZIP (`extractor._read_zip_member`) oraz limitowana dekompresja `zlib.decompressobj` (`web_search._bounded_decompress`, z obsługą raw deflate) chronią przed zip/gzip bombami.
   - `search_cache` nie zapisuje jawnego tekstu zapytań (`query=""`), `get_job()` filtruje `expires_at > utcnow()`, dodano lekki rate-limiter `/api/check` i ochronę `/api/docs` przy włączonym `ACCESS_KEY`, a `setup.sh` zastąpiło `sed` bezpiecznym `awk`.
2. **Ekstrakcja i HTTP:**
   - DOCX: usunięto duplikację zagnieżdżonych `<w:p>` (ramki/pola tekstowe) i dodano przypisy (`footnotes.xml`, `endnotes.xml`).
   - PDF: sprawdzenie wyniku `reader.decrypt("")`, usuwanie żywej paginy i numeracji stron, łączenie zdań przerwanych granicą strony oraz ochrona polskich złożeń z łącznikiem.
   - HTML: detekcja `<meta charset="...">` (ISO-8859-2 / Windows-1250), normalizacja URL (usuwanie `utm_*`) i adaptacyjny throttle dla wszystkich hostów.
3. **Skuteczność wyszukiwania i porównywania:**
   - Krótsze, czystsze frazy (7–9 słów) + domyślny plan hybrydowy (70% frazy dokładne + 30% słowa kluczowe) dla Serper/Brave oraz 100% słów kluczowych dla OpenAlex (z `best_oa_location.pdf_url`) i opcjonalnej Wikipedii EN.
   - Kwoty pobierania stron per źródło (`_select_ranked`), globalny budżet czasu i przerywalność pobierania stron (`_fetch_pages`) oraz postęp w bazie lokalnej.
   - Flex-aware `stem`-shingles, okna 2-zdaniowe w parafrazach (łapią dzielenie/łączenie zdań), automatyczne użycie `simplemma` w profilu `full`, a w modelu `MiniLM` wykrywanie możliwych tłumaczeń EN→PL (`cross_lingual`).
4. **Detekcja AI v2:**
   - Dopasowanie markerów jednym regexem z granicami słów (brak duplikacji podciągów), usunięcie ogólnej terminologii naukowej, osłabienie kary za brak literówek, dodanie MATTR oraz *semantic smoothness* przez już załadowany enkoder.
5. **UX i wydajność:**
   - Spójna renumeracja źródeł `1..N`, interwałowe `_segments` z indeksem zdania, `exact_excerpts`, widok side-by-side, nawigacja `◀/▶`, skok ze źródła do tekstu, wykluczanie źródeł z przeliczaniem procentu w locie, eksport HTML z parafrazami i dark mode, cache `_viterbi` w `minilm_numpy.py` oraz indeks złożony `(hash, ref_id)` w `ref_fingerprints`.
