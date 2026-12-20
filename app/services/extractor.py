"""Extractor — wyciąganie czystego tekstu z DOCX, ODT, PDF i TXT.

DOCX/ODT czytamy bezpośrednio z archiwum ZIP (stdlib), PDF przez pypdf
(czysty Python). Dzięki temu nie potrzebujemy lxml ani PyMuPDF, których
nie da się łatwo zainstalować na FreeBSD (CT8).
"""
from __future__ import annotations

import io
import re
import unicodedata
import zipfile
from pathlib import PurePath
from xml.etree import ElementTree as ET

SUPPORTED_EXTENSIONS = {".docx", ".odt", ".pdf", ".txt"}
MAX_XML_BYTES = 60 * 1024 * 1024  # ochrona przed "zip bombami"

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
TEXT_NS = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"


class ExtractionError(ValueError):
    """Nie udało się odczytać pliku."""


def extract_text(filename: str, data: bytes) -> str:
    ext = PurePath(filename or "").suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ExtractionError(
            f"Nieobsługiwany format pliku '{ext or '?'}'. Obsługiwane: DOCX, ODT, PDF, TXT."
        )
    if not data:
        raise ExtractionError("Plik jest pusty.")
    try:
        if ext == ".docx":
            text = _extract_docx(data)
        elif ext == ".odt":
            text = _extract_odt(data)
        elif ext == ".pdf":
            text = _extract_pdf(data)
        else:
            text = _decode_text(data)
    except ExtractionError:
        raise
    except Exception as exc:  # pragma: no cover - zależne od uszkodzonych plików
        raise ExtractionError(f"Nie udało się odczytać pliku: {exc}") from exc
    text = normalize_whitespace(text)
    if not text.strip():
        raise ExtractionError(
            "Nie znaleziono tekstu w pliku (skan bez warstwy tekstowej? — wymagany OCR)."
        )
    return text


def normalize_whitespace(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("­", "")  # miękki dywiz
    text = re.sub(r"[   \t]+", " ", text)
    text = re.sub(r"[ ]{2,}", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _read_zip_member(data: bytes, name: str, required: bool = True) -> bytes | None:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ExtractionError("Plik nie jest poprawnym archiwum DOCX/ODT.") from exc
    with zf:
        try:
            info = zf.getinfo(name)
        except KeyError as exc:
            if not required:
                return None
            raise ExtractionError(f"Brak elementu {name} w pliku.") from exc
        if info.file_size > MAX_XML_BYTES:
            raise ExtractionError("Dokument jest zbyt duży.")
        # Czytanie strumieniowe z twardym limitem — nagłówek file_size w ZIP może być sfałszowany.
        with zf.open(info, "r") as fh:
            raw = fh.read(MAX_XML_BYTES + 1)
        if len(raw) > MAX_XML_BYTES:
            raise ExtractionError("Dokument jest zbyt duży.")
        return raw


def _docx_paragraph_text(p: ET.Element) -> str:
    """Wyciąga tekst z pojedynczego akapitu <w:p>, nie wchodząc w zagnieżdżone <w:p> (pola tekstowe)."""
    parts: list[str] = []

    def walk(node: ET.Element) -> None:
        for child in node:
            tag = child.tag
            if tag == f"{W_NS}p":
                continue  # zagnieżdżony akapit (np. ramka/pole tekstowe) zostanie odwiedzony osobno
            if tag == f"{W_NS}t" and child.text:
                parts.append(child.text)
            elif tag == f"{W_NS}tab":
                parts.append(" ")
            elif tag in (f"{W_NS}br", f"{W_NS}cr"):
                parts.append("\n")
            elif tag != f"{W_NS}delText":
                walk(child)

    walk(p)
    return "".join(parts)


def _extract_docx_xml(raw: bytes) -> list[str]:
    root = ET.fromstring(raw)
    return [text for p in root.iter(f"{W_NS}p") if (text := _docx_paragraph_text(p)).strip()]


def _extract_docx(data: bytes) -> str:
    main_xml = _read_zip_member(data, "word/document.xml", required=True)
    paragraphs = _extract_docx_xml(main_xml)
    # Przypisy dolne i końcowe w pracach dyplomowych często zawierają definicje/komentarze.
    for extra in ("word/footnotes.xml", "word/endnotes.xml"):
        raw = _read_zip_member(data, extra, required=False)
        if raw:
            try:
                paragraphs.extend(_extract_docx_xml(raw))
            except ET.ParseError:
                pass
    return "\n\n".join(paragraphs)


def _odt_text(node: ET.Element) -> str:
    parts: list[str] = [node.text or ""]
    for child in node:
        tag = child.tag
        if tag == f"{TEXT_NS}s":
            parts.append(" " * int(child.get(f"{TEXT_NS}c", "1")))
        elif tag == f"{TEXT_NS}tab":
            parts.append(" ")
        elif tag == f"{TEXT_NS}line-break":
            parts.append("\n")
        elif tag in (f"{TEXT_NS}note", f"{TEXT_NS}p", f"{TEXT_NS}h"):
            pass  # przypisy i zagnieżdżone akapity obsługujemy osobno
        else:
            parts.append(_odt_text(child))
        parts.append(child.tail or "")
    return "".join(parts)


def _extract_odt(data: bytes) -> str:
    root = ET.fromstring(_read_zip_member(data, "content.xml"))
    paragraphs = [
        _odt_text(el)
        for el in root.iter()
        if el.tag in (f"{TEXT_NS}p", f"{TEXT_NS}h")
    ]
    return "\n\n".join(p for p in paragraphs if p.strip())


# Złożenia polskie z łącznikiem, których nie wolno sklejać przy łamaniu wiersza w PDF.
_HYPHEN_PREFIX_RE = re.compile(
    r"(?:społeczno|ekonomiczno|gospodarczo|naukowo|techniczno|polityczno|prawno|historyczno|"
    r"kulturalno|oświatowo|administracyjno|finansowo|przemysłowo|rolniczo|handlowo|polsko|"
    r"niemiecko|angielsko|francusko|rosyjsko|europejsko|międzynarodowo|społeczno)$",
    re.IGNORECASE,
)


def _strip_pdf_running_headers(pages: list[str]) -> list[str]:
    """Usuwa powtarzające się nagłówki i stopki stron (żywa pagina, numery stron) przy ≥4 stronach."""
    if len(pages) < 4:
        return pages
    from collections import Counter

    def norm_edge(line: str) -> str:
        return re.sub(r"\d+", "#", " ".join(line.split())).strip().lower()

    top_counts: Counter[str] = Counter()
    bot_counts: Counter[str] = Counter()
    split_pages: list[list[str]] = []
    for page in pages:
        lines = [ln.strip() for ln in page.replace("\r\n", "\n").splitlines() if ln.strip()]
        split_pages.append(lines)
        if lines:
            top_counts[norm_edge(lines[0])] += 1
            if len(lines) > 1:
                bot_counts[norm_edge(lines[-1])] += 1

    cutoff = max(3, int(len(pages) * 0.4))
    bad_top = {k for k, c in top_counts.items() if c >= cutoff and len(k) <= 90}
    bad_bot = {k for k, c in bot_counts.items() if c >= cutoff and len(k) <= 90}
    cleaned: list[str] = []
    for lines in split_pages:
        if lines and norm_edge(lines[0]) in bad_top:
            lines = lines[1:]
        if lines and norm_edge(lines[-1]) in bad_bot:
            lines = lines[:-1]
        cleaned.append("\n".join(lines))
    return cleaned


def _join_pdf_pages(pages: list[str]) -> str:
    """Łączy strony PDF: zdanie urwane bez kropki na dole strony i ciągnięte małą literą nie dostaje akapitu."""
    out: list[str] = []
    for page in pages:
        p = page.strip()
        if not p:
            continue
        if out and not re.search(r"[.!?:;…\"”»)\]]$", out[-1]) and re.match(r"^[a-ząćęłńóśźż0-9(]", p):
            if out[-1].endswith("-") and not _HYPHEN_PREFIX_RE.search(out[-1][:-1]):
                out[-1] = out[-1][:-1] + p
            else:
                out[-1] = out[-1] + " " + p
        else:
            out.append(p)
    return "\n\n".join(out)


def _unhyphenate(match: re.Match) -> str:
    left, right = match.group(1), match.group(2)
    if right[:1].isupper() or _HYPHEN_PREFIX_RE.search(left):
        return f"{left}-{right}"
    return left + right


def _extract_pdf(data: bytes) -> str:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                ok = reader.decrypt("")
            except Exception as exc:
                raise ExtractionError("PDF jest zaszyfrowany hasłem.") from exc
            if not ok:
                raise ExtractionError("PDF jest zaszyfrowany hasłem.")
        pages = [page.extract_text() or "" for page in reader.pages]
    except PdfReadError as exc:
        raise ExtractionError(f"Uszkodzony PDF: {exc}") from exc
    pages = _strip_pdf_running_headers(pages)
    text = _join_pdf_pages(pages)
    # Scalanie wyrazów przeniesionych z dywizem na końcu linii (z zachowaniem złożeń z łącznikiem)
    text = re.sub(r"([A-Za-zĄĆĘŁŃÓŚŹŻąćęłńóśźż]{2,})-\n([A-Za-zĄĆĘŁŃÓŚŹŻąćęłńóśźż]+)", _unhyphenate, text)
    # Pojedyncze złamania linii wewnątrz akapitu → spacja
    text = re.sub(r"(?<![.!?:;\n])\n(?!\n)", " ", text)
    return text


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1250", "iso-8859-2"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")
