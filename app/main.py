"""API (FastAPI) + serwowanie frontendu.

Uruchomienie lokalne:  uvicorn app.main:app --reload
Na CT8 aplikację uruchamia Passenger przez passenger_wsgi.py (ASGI→WSGI, a2wsgi).
"""
from __future__ import annotations

import hmac
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import __version__, db, jobs
from .config import get_settings
from .pipeline import normalize_options
from .services.extractor import ExtractionError, extract_text
from .services.report import DISCLAIMER, report_to_html

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("plagcheck")

STATIC_DIR = Path(__file__).resolve().parent / "static"
OWNER_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")

app = FastAPI(title="PlagCheck", version=__version__, docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    _maybe_housekeeping()
    # Gdy ustawiono ACCESS_KEY, nie wystawiamy publicznie dokumentacji OpenAPI bez autoryzacji.
    if request.url.path in ("/api/docs", "/api/openapi.json") and get_settings().access_key:
        key = get_settings().access_key
        given = request.headers.get("X-Access-Key") or ""
        if not hmac.compare_digest(given.encode(), key.encode()):
            return JSONResponse({"detail": "Wymagany klucz dostępu."}, status_code=401)
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "DENY")
    if request.url.path.startswith("/static/"):
        # Przeglądarka (także WebView w APK) ma sprawdzać, czy plik się zmienił —
        # inaczej po aktualizacji interfejs działa na starym app.js.
        response.headers["Cache-Control"] = "no-cache"
    if not request.url.path.startswith("/api/docs"):
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )
    return response


_housekeeping_lock = threading.Lock()
_last_housekeeping = 0.0


def _maybe_housekeeping() -> None:
    """Sprzątanie co ≥10 min przy okazji ruchu — działa także bez crona."""
    global _last_housekeeping
    now = time.monotonic()
    if now - _last_housekeeping < 600 or not _housekeeping_lock.acquire(blocking=False):
        return
    try:
        _last_housekeeping = now
        settings = get_settings()
        db.cleanup_expired(settings.search_cache_hours)
        db.requeue_stale(settings.job_stale_minutes)
    except Exception:  # pragma: no cover
        log.exception("housekeeping failed")
    finally:
        _housekeeping_lock.release()


# ------------------------------------------------------------------ rate limit


class _SlidingLimiter:
    """Prosty, lekki limiter okna przesuwnego w pamięci (bez Redisa — działa na CT8 i Oracle)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}

    def record(self, key: str, limit: int, window_sec: float) -> bool:
        """Zapisuje zdarzenie; zwraca False, gdy przekroczono `limit` w ostatnich `window_sec`."""
        if limit <= 0:
            return True
        now = time.monotonic()
        cutoff = now - window_sec
        with self._lock:
            bucket = [t for t in self._hits.get(key, ()) if t > cutoff]
            if len(bucket) >= limit:
                self._hits[key] = bucket
                return False
            bucket.append(now)
            self._hits[key] = bucket
            if len(self._hits) > 2000:  # ochrona przed rozrostem pamięci
                self._hits = {k: v for k, v in self._hits.items() if v and v[-1] > cutoff}
            return True

    def count(self, key: str, window_sec: float) -> int:
        now = time.monotonic()
        cutoff = now - window_sec
        with self._lock:
            bucket = [t for t in self._hits.get(key, ()) if t > cutoff]
            if bucket:
                self._hits[key] = bucket
            else:
                self._hits.pop(key, None)
            return len(bucket)

    def clear(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._hits.clear()
            else:
                self._hits.pop(key, None)


_check_limiter = _SlidingLimiter()
_auth_fail_limiter = _SlidingLimiter()
AUTH_FAIL_LIMIT = 15
AUTH_FAIL_WINDOW = 300.0


def _client_ip(request: Request) -> str:
    return (request.client.host if request.client else "") or "unknown"


# ------------------------------------------------------------------ zależności


def _check_mobile_token(x_mobile_token: str | None) -> None:
    """W trybie APK (działający serwer na 127.0.0.1) chroni API przed innymi aplikacjami na telefonie."""
    from . import mobile

    expected = mobile.get_session_token()
    if expected and not (x_mobile_token and hmac.compare_digest(x_mobile_token.encode(), expected.encode())):
        raise HTTPException(401, "Wymagany token sesji aplikacji.")


def require_access(
    request: Request,
    x_access_key: str | None = Header(None),
    x_mobile_token: str | None = Header(None),
) -> None:
    _check_mobile_token(x_mobile_token)
    key = get_settings().access_key
    if not key:
        return
    ip = _client_ip(request)
    if _auth_fail_limiter.count(ip, AUTH_FAIL_WINDOW) >= AUTH_FAIL_LIMIT:
        raise HTTPException(429, "Zbyt wiele nieudanych prób logowania. Odczekaj kilka minut.")
    if not (x_access_key and hmac.compare_digest(x_access_key.encode(), key.encode())):
        _auth_fail_limiter.record(ip, AUTH_FAIL_LIMIT + 1, AUTH_FAIL_WINDOW)
        raise HTTPException(401, "Wymagany klucz dostępu.")
    _auth_fail_limiter.clear(ip)


MOBILE_OWNER = "device-owner-mobile"


def owner_token(x_owner_token: str | None = Header(None)) -> str:
    # Telefon ma jednego użytkownika: historia nie zależy od pamięci WebView.
    if get_settings().mobile_mode:
        return MOBILE_OWNER
    if not x_owner_token or not OWNER_RE.match(x_owner_token):
        raise HTTPException(400, "Brak lub niepoprawny nagłówek X-Owner-Token.")
    return x_owner_token


def _iso(value):
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds") + "Z"
    return value


def _job_public(job: dict) -> dict:
    out = {
        "id": job["id"],
        "filename": job["filename"],
        "status": job["status"],
        "progress": job["progress"],
        "stage": job["stage"],
        "error": job.get("error"),
        "created_at": _iso(job["created_at"]),
        "expires_at": _iso(job["expires_at"]),
        "summary": json.loads(job["summary"]) if job.get("summary") else None,
    }
    return out


async def _read_upload(upload: UploadFile, limit: int) -> bytes:
    chunks, size = [], 0
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, f"Plik przekracza limit {limit // (1024 * 1024)} MB.")
        chunks.append(chunk)
    return b"".join(chunks)


# ------------------------------------------------------------------------ API


@app.get("/api/health")
def health():
    settings = get_settings()
    from .services.semantic import semantic_available

    semantic = bool(settings.semantic_model) and semantic_available(settings.semantic_model)
    return {
        "status": "ok",
        "version": __version__,
        "profile": "full" if semantic else "lite",
        "search_sources": [p.name for p in jobs.providers_factory(settings)],
        "semantic_model": (Path(settings.semantic_model).name or settings.semantic_model) if semantic else None,
        "mobile": settings.mobile_mode,
        "worker_mode": settings.worker_mode,
        "access_required": bool(settings.access_key),
        "max_upload_mb": settings.max_upload_mb,
        "report_ttl_hours": settings.report_ttl_hours,
        "disclaimer": DISCLAIMER,
    }


@app.post("/api/check", dependencies=[Depends(require_access)])
async def create_check(
    request: Request,
    file: UploadFile | None = File(None),
    text: str | None = Form(None),
    options: str | None = Form(None),
    owner: str = Depends(owner_token),
):
    settings = get_settings()
    limit = settings.rate_limit_checks_per_hour
    if limit > 0:
        ip_key = f"ip:{_client_ip(request)}"
        owner_key = f"owner:{owner}"
        if not _check_limiter.record(owner_key, limit, 3600.0) or not _check_limiter.record(ip_key, limit * 2, 3600.0):
            raise HTTPException(429, f"Przekroczono limit {limit} sprawdzeń na godzinę. Spróbuj później.")
    try:
        opts = normalize_options(json.loads(options) if options else None)
    except (ValueError, TypeError):
        raise HTTPException(400, "Niepoprawne opcje.")
    if file is not None and file.filename:
        data = await _read_upload(file, settings.max_upload_bytes)
        filename = Path(file.filename).name
        try:
            content = extract_text(filename, data)
        except ExtractionError as exc:
            raise HTTPException(422, str(exc))
        del data  # plik nie jest nigdzie zapisywany
    elif text and text.strip():
        if len(text) > settings.max_text_chars * 2:
            raise HTTPException(413, "Tekst jest zbyt długi.")
        filename = "Wklejony tekst"
        from .services.extractor import normalize_whitespace

        content = normalize_whitespace(text)
    else:
        raise HTTPException(400, "Wgraj plik albo wklej tekst.")
    if len(content.split()) < 20:
        raise HTTPException(422, "Za mało tekstu do analizy (minimum 20 słów).")
    job_id = db.create_job(owner, filename, content, opts, settings.report_ttl_hours)
    jobs.submit(job_id)
    return {"id": job_id, "status": "pending"}


@app.get("/api/jobs", dependencies=[Depends(require_access)])
def list_jobs(owner: str = Depends(owner_token)):
    return {"jobs": [_job_public(j) for j in db.list_jobs(owner)]}


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_access)])
def job_status(job_id: str, owner: str = Depends(owner_token)):
    job = db.get_job(job_id, owner)
    if not job:
        raise HTTPException(404, "Nie znaleziono sprawdzenia (mogło wygasnąć).")
    settings = get_settings()
    # Samonaprawa: jeśli wątek analizy zginął (np. restart Passengera), wznów zadanie.
    age = db.utcnow() - job["updated_at"]
    if settings.worker_mode == "thread":
        if job["status"] == "running" and age > timedelta(minutes=settings.job_stale_minutes):
            db.requeue_stale(settings.job_stale_minutes)
            jobs.submit(job_id)
        elif job["status"] == "pending" and age > timedelta(seconds=30):
            jobs.submit(job_id)
    return _job_public(job)


@app.get("/api/jobs/{job_id}/report", dependencies=[Depends(require_access)])
def job_report(job_id: str, owner: str = Depends(owner_token)):
    job = db.get_job(job_id, owner, with_report=True)
    if not job:
        raise HTTPException(404, "Nie znaleziono sprawdzenia (mogło wygasnąć).")
    if job["status"] != "done" or not job["report"]:
        raise HTTPException(409, "Raport nie jest jeszcze gotowy.")
    return Response(job["report"], media_type="application/json")


@app.get("/api/jobs/{job_id}/export.html", dependencies=[Depends(require_access)])
def job_export(job_id: str, owner: str = Depends(owner_token)):
    job = db.get_job(job_id, owner, with_report=True)
    if not job or job["status"] != "done":
        raise HTTPException(404, "Raport niedostępny.")
    html = report_to_html(json.loads(job["report"]))
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(job["filename"]).stem)[:60] or "raport"
    return HTMLResponse(
        html, headers={"Content-Disposition": f'attachment; filename="raport_{safe}.html"'}
    )


@app.post("/api/jobs/{job_id}/cancel", dependencies=[Depends(require_access)])
def cancel_job(job_id: str, owner: str = Depends(owner_token)):
    if not db.cancel_job(job_id, owner):
        raise HTTPException(409, "Tego sprawdzenia nie da się zatrzymać (już zakończone albo nie istnieje).")
    return {"cancelled": True}


@app.post("/api/jobs/cleanup", dependencies=[Depends(require_access)])
def cleanup_jobs(owner: str = Depends(owner_token)):
    """Usuwa zatrzymane i nieudane sprawdzenia."""
    return {"deleted": db.delete_jobs_with_status(owner, ("cancelled", "error"))}


@app.delete("/api/jobs/{job_id}", dependencies=[Depends(require_access)])
def remove_job(job_id: str, owner: str = Depends(owner_token)):
    if not db.delete_job(job_id, owner):
        raise HTTPException(404, "Nie znaleziono sprawdzenia.")
    return {"deleted": True}


@app.get("/api/references", dependencies=[Depends(require_access)])
def list_refs(owner: str = Depends(owner_token)):
    refs = db.list_references(owner)
    return {
        "references": [
            {"id": r["id"], "name": r["name"], "words": r["words"], "shared": r["owner"] == "",
             "created_at": _iso(r["created_at"])}
            for r in refs
        ],
        "stats": db.reference_stats(owner),
    }


@app.post("/api/references", dependencies=[Depends(require_access)])
async def add_ref(
    file: UploadFile = File(...),
    consent: str = Form("false"),
    owner: str = Depends(owner_token),
):
    if consent.lower() not in ("true", "1", "on", "tak"):
        raise HTTPException(400, "Dodanie do bazy lokalnej wymaga zgody na przechowywanie pliku.")
    settings = get_settings()
    data = await _read_upload(file, settings.max_upload_bytes)
    try:
        content = extract_text(Path(file.filename or "").name, data)
    except ExtractionError as exc:
        raise HTTPException(422, str(exc))
    ref_id = db.add_reference(owner, Path(file.filename or "plik").name, content[: settings.max_text_chars])
    return {"id": ref_id, "words": len(content.split())}


@app.delete("/api/references/{ref_id}", dependencies=[Depends(require_access)])
def remove_ref(ref_id: int, owner: str = Depends(owner_token)):
    if not db.delete_reference(ref_id, owner):
        raise HTTPException(404, "Nie znaleziono pliku (pliki wspólne usuwa administrator).")
    return {"deleted": True}


# ------------------------------------------------------- ustawienia (tylko APK)


def require_mobile(x_mobile_token: str | None = Header(None)) -> None:
    if not get_settings().mobile_mode:
        raise HTTPException(404, "Ustawienia w aplikacji są dostępne tylko w wersji na telefon.")
    _check_mobile_token(x_mobile_token)


@app.get("/api/settings", dependencies=[Depends(require_mobile)])
def get_app_settings():
    from . import mobile

    return mobile.public_view(db.get_app_settings())


@app.put("/api/settings", dependencies=[Depends(require_mobile)])
async def put_app_settings(request: Request):
    from . import mobile

    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("Oczekiwano obiektu JSON.")
        clean = mobile.validate(payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    db.set_app_settings(clean)
    mobile.apply(clean)
    return mobile.public_view(db.get_app_settings())


@app.exception_handler(HTTPException)
async def http_error(_request: Request, exc: HTTPException):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


# ------------------------------------------------------------------- frontend


_ASSET_RE = re.compile(r'(/static/[\w.-]+\.(?:js|css))(?=")')


def _page(name: str) -> HTMLResponse:
    """Strona HTML z numerem wersji w adresach skryptów i stylów (`app.js?v=1.4.7`),
    żeby po aktualizacji przeglądarka nie użyła starych plików z pamięci podręcznej."""
    html = (STATIC_DIR / name).read_text(encoding="utf-8")
    html = _ASSET_RE.sub(lambda m: f"{m.group(1)}?v={__version__}", html)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.get("/", include_in_schema=False)
def landing():
    return _page("landing.html")


@app.get("/app", include_in_schema=False)
@app.get("/app/", include_in_schema=False)
def index():
    return _page("index.html")
