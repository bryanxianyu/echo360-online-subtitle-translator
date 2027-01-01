from functools import lru_cache
import os
import sys
import shutil
import subprocess
import weakref
import tempfile
import hashlib
import json
import logging
import threading
import time
import uuid
import re
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi import Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field


CACHE_DIR = Path(__file__).resolve().parent / ".cache"
DEFAULT_TRANSLATOR_SCRIPT = Path(__file__).resolve().parent.parent / "translator" / "translate_vtt_zh_deepl_native.py"
TRANSLATOR_SCRIPT = Path(os.getenv("TRANSLATOR_SCRIPT", str(DEFAULT_TRANSLATOR_SCRIPT)))
JOB_TTL_SECONDS = 60 * 60
JOB_MAX_COUNT = 100
CACHE_KEY_VERSION = "v4"
KEYLESS_PROVIDERS = {"google-web"}


class TranslateRequest(BaseModel):
    vtt_text: str = Field(..., min_length=1)
    api_key: str = ""
    provider: str = "deepseek"
    model: str = ""
    endpoint: str = ""
    target: str = "ZH"
    max_paragraphs: int = 6
    max_chars: int = 1200
    concurrency: int = 96
    rps: float = 0.0
    retries: int = 1
    bilingual: bool = False
    timeout: int | None = None
    reasoning_effort: str | None = None
    deepseek_thinking_mode: str = "disabled"
    deepl_formality: str = ""
    fallback_mode: str = "immediate"
    repair_concurrency: int = 1
    slow_split_threshold: float = 0.0
    force_refresh: bool = False


class TranslationCancelled(Exception):
    """Raised when an asynchronous translation is cancelled by the client."""


app = FastAPI(title="Echo360 Online Subtitle Translator", version="0.1.0")
logger = logging.getLogger("echo360-translator")
PROGRESS_RE = re.compile(r"\[(\d+)/(\d+)\]\s+Translating")
_jobs_lock = threading.Lock()
_jobs: dict[str, dict] = {}


def allowed_origins() -> set[str]:
    origins = {"http://127.0.0.1:8765", "http://localhost:8765"}
    for entry in os.getenv("ECHO360_ALLOWED_ORIGINS", "").split(","):
        origin = entry.strip().rstrip("/")
        if not origin:
            continue
        if not re.fullmatch(r"(?:chrome-extension|moz-extension|safari-web-extension|https?)://[a-zA-Z0-9.-]+(?::[0-9]+)?", origin):
            raise ValueError(f"Invalid ECHO360_ALLOWED_ORIGINS entry: {origin!r}")
        origins.add(origin)
    return origins


ALLOWED_ORIGINS = allowed_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=sorted(ALLOWED_ORIGINS),
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Content-Type"],
)


@app.middleware("http")
async def check_browser_origin(request, call_next):
    origins = request.headers.getlist("origin")
    if origins and (len(origins) != 1 or origins[0] not in ALLOWED_ORIGINS):
        return Response(status_code=403, headers={"Vary": "Origin"})

    response = await call_next(request)
    if (
        request.method == "OPTIONS"
        and request.headers.get("access-control-request-private-network") == "true"
        and response.status_code == 200
        and response.headers.get("access-control-allow-origin") in ALLOWED_ORIGINS
    ):
        response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response


def allowed_reasoning_for_model(model: str) -> set[str] | None:
    m = (model or "").lower()
    if m.startswith("gpt-5.4"):
        return {"none", "low", "medium", "high", "xhigh"}
    if m.startswith("gpt-5"):
        return {"minimal", "low", "medium", "high"}
    return None


@lru_cache(maxsize=1)
def get_supported_args() -> set[str]:
    if not TRANSLATOR_SCRIPT.exists():
        return set()
    python_bin = get_translator_python()
    try:
        proc = subprocess.run(
            [python_bin, str(TRANSLATOR_SCRIPT), "--help"],
            check=True,
            capture_output=True,
            text=True,
        )
    except Exception:
        return set()
    text = (proc.stdout or "") + "\n" + (proc.stderr or "")
    supported = set()
    for flag in (
        "--progress-dir",
        "--request-timeout",
        "--openai-reasoning-effort",
        "--no-thinking",
        "--with-thinking",
        "--omit-thinking",
        "--deepl-formality",
        "--fallback-mode",
        "--repair-concurrency",
        "--slow-split-threshold",
    ):
        if flag in text:
            supported.add(flag)
    return supported


def get_translator_python() -> str:
    configured = os.getenv("TRANSLATOR_PYTHON_BIN", "").strip()
    if configured:
        return configured
    return sys.executable or "python3"


def redact_args(args: list[str]) -> list[str]:
    redacted = []
    hide_next = False
    for arg in args:
        if hide_next:
            redacted.append("***")
            hide_next = False
            continue
        redacted.append(arg)
        if arg == "--key":
            hide_next = True
    return redacted


def web_provider_limit_key(provider_name: str) -> str | None:
    if provider_name in KEYLESS_PROVIDERS:
        return provider_name
    return None


def build_translator_args(
    input_path: Path,
    out_vtt: Path,
    req: TranslateRequest,
    supported_args: set[str],
    warnings: list[str],
) -> list[str]:
    provider_name = (req.provider or "").strip().lower()
    concurrency = int(req.concurrency)
    max_chars = int(req.max_chars)
    max_paragraphs = int(req.max_paragraphs)
    limit_key = web_provider_limit_key(provider_name)

    args = [
        get_translator_python(),
        str(TRANSLATOR_SCRIPT),
        str(input_path),
        "--out",
        str(out_vtt),
        "--key",
        req.api_key,
        "--provider",
        req.provider,
        "--model",
        req.model,
        "--target",
        req.target,
        "--max-paragraphs",
        str(max_paragraphs),
        "--max-chars",
        str(max_chars),
        "--concurrency",
        str(concurrency),
        "--rps",
        str(float(req.rps)),
        "--max-retries",
        str(int(req.retries)),
    ]
    if "--request-timeout" in supported_args:
        timeout = float(req.timeout) if req.timeout is not None else 10.0
        args.extend(["--request-timeout", str(timeout)])
    elif req.timeout is not None:
        warnings.append("translator script does not support --request-timeout, skipped")
    if req.bilingual:
        args.append("--bilingual")
    if req.endpoint:
        args.extend(["--endpoint", req.endpoint])
    if req.reasoning_effort and req.provider == "openai":
        if "--openai-reasoning-effort" in supported_args:
            args.extend(["--openai-reasoning-effort", req.reasoning_effort])
        else:
            warnings.append("translator script does not support --openai-reasoning-effort yet, skipped")
    if req.provider == "deepseek":
        thinking_mode = (req.deepseek_thinking_mode or "disabled").strip().lower()
        if thinking_mode == "disabled" and "--no-thinking" in supported_args:
            args.append("--no-thinking")
        elif thinking_mode in {"enabled", "with-thinking"} and "--with-thinking" in supported_args:
            args.append("--with-thinking")
        elif thinking_mode == "omit" and "--omit-thinking" in supported_args:
            args.append("--omit-thinking")
        elif thinking_mode == "omit":
            warnings.append("translator script does not support omitting the DeepSeek thinking option yet")
    if req.provider == "deepl" and req.deepl_formality:
        if "--deepl-formality" in supported_args:
            args.extend(["--deepl-formality", req.deepl_formality])
        else:
            warnings.append("translator script does not support --deepl-formality yet, skipped")
    if req.fallback_mode and "--fallback-mode" in supported_args:
        args.extend(["--fallback-mode", req.fallback_mode])
    if "--repair-concurrency" in supported_args:
        args.extend(["--repair-concurrency", str(max(1, int(req.repair_concurrency)))])
    if "--slow-split-threshold" in supported_args:
        args.extend(["--slow-split-threshold", str(max(0.0, float(req.slow_split_threshold)))])
    return args


def build_cache_key(vtt_text: str, req: TranslateRequest) -> str:
    digest_input = {
        "cache_version": CACHE_KEY_VERSION,
        "vtt_text": vtt_text,
        "provider": req.provider,
        "model": req.model,
        "endpoint": req.endpoint,
        "target": req.target,
        "max_paragraphs": req.max_paragraphs,
        "max_chars": req.max_chars,
        "bilingual": req.bilingual,
        "reasoning_effort": req.reasoning_effort,
        "deepseek_thinking_mode": req.deepseek_thinking_mode,
        "deepl_formality": req.deepl_formality,
        "fallback_mode": req.fallback_mode,
        "repair_concurrency": req.repair_concurrency,
        "slow_split_threshold": req.slow_split_threshold,
    }
    raw = json.dumps(digest_input, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# Concurrent refreshes of the same lecture must not dispatch the same work.
_translation_locks = weakref.WeakValueDictionary()
_translation_guard = threading.Lock()
INCOMPLETE_WARNING = "Some batches failed. Load subtitles again to retry missing batches."


def run_translation(
    vtt_text: str,
    req: TranslateRequest,
    progress_callback=None,
    cancel_event: threading.Event | None = None,
) -> tuple[str, list[str], bool]:
    warnings: list[str] = []
    provider_name = (req.provider or "").strip().lower()
    limit_key = web_provider_limit_key(provider_name)
    if provider_name not in KEYLESS_PROVIDERS and not (req.api_key or "").strip():
        raise HTTPException(status_code=400, detail=f"api_key is required for provider '{req.provider}'")
    if provider_name in {"openai", "deepseek", "gemini"} and not (req.model or "").strip():
        raise HTTPException(status_code=400, detail=f"model is required for provider '{req.provider}'")
    if limit_key:
        warnings.append(f"{limit_key} is experimental and uses an unofficial web endpoint; stability is not guaranteed")
    if req.reasoning_effort and req.provider == "openai":
        allowed = allowed_reasoning_for_model(req.model)
        if allowed is not None and req.reasoning_effort not in allowed:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"reasoning_effort '{req.reasoning_effort}' is not allowed for model '{req.model}'. "
                    f"allowed={sorted(allowed)}"
                ),
            )
    cache_key = build_cache_key(vtt_text, req)
    with _translation_guard:
        lock = _translation_locks.setdefault(cache_key, threading.Lock())
    with lock:
        if cancel_event and cancel_event.is_set():
            raise TranslationCancelled()
        return _translate_cached(
            cache_key, vtt_text, req, warnings,
            progress_callback, cancel_event,
        )


def _translate_cached(
    cache_key: str, vtt_text: str, req: TranslateRequest, warnings: list[str],
    progress_callback, cancel_event: threading.Event | None,
) -> tuple[str, list[str], bool]:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / f"{cache_key}.vtt"
    progress_dir = CACHE_DIR / f"{cache_key}.progress"
    if req.force_refresh:
        cache_file.unlink(missing_ok=True)
        if progress_dir.exists():
            shutil.rmtree(progress_dir)
    if cache_file.exists():
        if progress_dir.exists():
            shutil.rmtree(progress_dir, ignore_errors=True)
        return cache_file.read_text(encoding="utf-8"), warnings, True

    supported_args = get_supported_args()
    with tempfile.TemporaryDirectory(prefix="echo360-vtt-") as tmpdir:
        tmp = Path(tmpdir)
        input_path = tmp / "input.vtt"
        out_vtt = tmp / "translated.vtt"
        input_path.write_text(vtt_text, encoding="utf-8")

        args = build_translator_args(input_path, out_vtt, req, supported_args, warnings)
        if "--progress-dir" in supported_args:
            args.extend(["--progress-dir", str(progress_dir)])
        logger.info("translator command: %s", " ".join(redact_args(args)))
        proc = None
        try:
            proc_env = {**os.environ, "TRANSLATOR_API_KEY": req.api_key, "PYTHONIOENCODING": "utf-8"}
            # Closing this pipe on server exit stops orphaned workers from
            # issuing new requests while a replacement server resumes the job.
            if "--progress-dir" in supported_args:
                proc_env["ECHO360_WATCH_PARENT"] = "1"
            proc = subprocess.Popen(
                args,
                stdin=subprocess.PIPE if "--progress-dir" in supported_args else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=proc_env,
            )
            output_lines: list[str] = []
            assert proc.stdout is not None
            for line in proc.stdout:
                if cancel_event and cancel_event.is_set():
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    raise TranslationCancelled()
                line = line.rstrip("\n")
                output_lines.append(line)
                logger.info("[translator] %s", line)
                match = PROGRESS_RE.search(line)
                if match and progress_callback:
                    progress_callback(int(match.group(1)), int(match.group(2)), line)
            return_code = proc.wait()
            if cancel_event and cancel_event.is_set():
                raise TranslationCancelled()
            if return_code != 0:
                logger.error("translator failed, returncode=%s", return_code)
                tail = "\n".join(output_lines[-30:]).strip()
                detail = tail or "translator command failed"
                raise HTTPException(status_code=500, detail=detail[:1000])
        except (HTTPException, TranslationCancelled):
            raise
        except Exception as exc:
            logger.exception("translator execution error")
            raise HTTPException(status_code=500, detail=str(exc)[:1000]) from exc
        finally:
            if proc is not None:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                if proc.stdin:
                    proc.stdin.close()
                if proc.stdout:
                    proc.stdout.close()

        if not out_vtt.exists():
            raise HTTPException(status_code=500, detail="translator did not output translated VTT")
        translated_vtt = out_vtt.read_text(encoding="utf-8")
        if out_vtt.with_suffix(".incomplete").exists():
            warnings.append(INCOMPLETE_WARNING)
            return translated_vtt, warnings, False

        # Publish the complete file before removing the last recoverable batches.
        with tempfile.TemporaryDirectory(dir=CACHE_DIR) as staging:
            staged = Path(staging) / "complete.vtt"
            staged.write_text(translated_vtt, encoding="utf-8")
            os.replace(staged, cache_file)
        if progress_dir.exists():
            shutil.rmtree(progress_dir, ignore_errors=True)
        return translated_vtt, warnings, False


def cleanup_jobs_locked(now: int | None = None) -> None:
    now = now or int(time.time())
    removable_statuses = {"completed", "failed", "cancelled", "interrupted"}
    for job_id, job in list(_jobs.items()):
        if job.get("status") in removable_statuses and now - int(job.get("updated_at", now)) > JOB_TTL_SECONDS:
            del _jobs[job_id]
    overflow = len(_jobs) - JOB_MAX_COUNT
    if overflow <= 0:
        return
    completed = sorted(
        (
            (int(job.get("updated_at", now)), job_id)
            for job_id, job in _jobs.items()
            if job.get("status") in removable_statuses
        )
    )
    for _, job_id in completed[:overflow]:
        _jobs.pop(job_id, None)


@app.get("/health")
def health() -> dict:
    return {"ok": True}


@app.post("/translate")
def translate(req: TranslateRequest) -> dict:
    translated_vtt, warnings, cache_hit = run_translation(req.vtt_text, req)
    return translation_result(translated_vtt, warnings, cache_hit)


def translation_result(translated_vtt: str, warnings: list[str], cache_hit: bool) -> dict:
    return {
        "translated_vtt": translated_vtt,
        "warnings": warnings,
        "cache_hit": cache_hit,
        "incomplete": INCOMPLETE_WARNING in warnings,
    }


def _run_job(job_id: str, req: TranslateRequest) -> None:
    def on_progress(current: int, total: int, line: str) -> None:
        with _jobs_lock:
            job = _jobs.get(job_id)
            if not job:
                return
            job["status"] = "running"
            job["progress"] = {"current": current, "total": total, "line": line}
            job["updated_at"] = int(time.time())

    try:
        with _jobs_lock:
            job = _jobs.get(job_id)
            cancel_event = job.get("cancel_event") if job else None
        translated_vtt, warnings, cache_hit = run_translation(
            req.vtt_text,
            req,
            progress_callback=on_progress,
            cancel_event=cancel_event,
        )
        with _jobs_lock:
            job = _jobs.get(job_id)
            if not job:
                return
            if job.get("status") == "cancelled" or (cancel_event and cancel_event.is_set()):
                return
            job["status"] = "completed"
            job["result"] = translation_result(translated_vtt, warnings, cache_hit)
            job["updated_at"] = int(time.time())
    except TranslationCancelled:
        with _jobs_lock:
            job = _jobs.get(job_id)
            if job:
                job["status"] = "cancelled"
                job["error"] = "translation cancelled"
                job["error_code"] = "TRANSLATION_CANCELLED"
                job["updated_at"] = int(time.time())
    except Exception as exc:
        status_code = getattr(exc, "status_code", None)
        error_text = getattr(exc, "detail", None) or str(exc) or exc.__class__.__name__
        error_code = f"HTTP_{status_code}" if status_code else exc.__class__.__name__.upper()
        with _jobs_lock:
            job = _jobs.get(job_id)
            if not job:
                return
            job["status"] = "failed"
            job["error"] = error_text
            job["error_code"] = error_code
            job["status_code"] = status_code
            job["updated_at"] = int(time.time())


@app.post("/translate-async")
def translate_async(req: TranslateRequest) -> dict:
    job_id = uuid.uuid4().hex
    with _jobs_lock:
        cleanup_jobs_locked()
        _jobs[job_id] = {
            "id": job_id,
            "status": "queued",
            "progress": {"current": 0, "total": 0, "line": ""},
            "result": None,
            "error": "",
            "error_code": "",
            "status_code": None,
            "created_at": int(time.time()),
            "updated_at": int(time.time()),
            "cancel_event": threading.Event(),
        }
    worker = threading.Thread(target=_run_job, args=(job_id, req), daemon=True)
    worker.start()
    return {"job_id": job_id}


@app.get("/translate-async/{job_id}")
def translate_async_status(job_id: str) -> dict:
    with _jobs_lock:
        cleanup_jobs_locked()
        job = _jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="job not found")
        return public_job(job)


def public_job(job: dict) -> dict:
    return {key: value for key, value in job.items() if key != "cancel_event"}


@app.delete("/translate-async/{job_id}")
def cancel_translate_async(job_id: str) -> dict:
    with _jobs_lock:
        cleanup_jobs_locked()
        job = _jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="job not found")
        if job.get("status") not in {"completed", "failed", "cancelled"}:
            job["status"] = "cancelled"
            job["error"] = "translation cancelled"
            job["error_code"] = "TRANSLATION_CANCELLED"
            job["updated_at"] = int(time.time())
            job["cancel_event"].set()
        return public_job(job)
