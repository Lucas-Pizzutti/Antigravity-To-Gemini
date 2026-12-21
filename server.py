"""Gemini Video & Image MCP App Server.

Manages video and image generation jobs driven through the Gemini web app
using the computer's default Chromium browser (auto-detected on Windows, e.g.
Opera, Chrome, Edge, Brave, Vivaldi) via CDP, and renders an inline chat card
with live status updates, an HTML5 video player, and a high-resolution image viewer.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import mimetypes
import os
import re
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

import cdp_browser

PLUGIN_ROOT = Path(__file__).resolve().parent
APP_URI = "ui://gemini-video/card.html"
DEFAULT_HTML_PATH = PLUGIN_ROOT / "ui" / "card.html"

INLINE_META: dict[str, Any] = {
    "ui": {
        "resourceUri": APP_URI,
    }
}

APP_ONLY_META: dict[str, Any] = {
    "ui": {
        "visibility": ["app"],
    }
}

VALID_STATUSES = {"queued", "generating", "waiting_login", "ready", "error"}
VALID_JOB_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
MAX_CHUNK_BYTES = 512 * 1024  # 512 KiB raw -> ~683 KiB base64 (safely under 1 MiB)

MIN_COOLDOWN_SECONDS = 15
MAX_IMAGES_PER_PROMPT = 3
MAX_IMAGES_PER_HOUR = 20
MAX_VIDEOS_PER_HOUR = 8

_STORE_LOCK = threading.Lock()
_GENERATION_LOCK = asyncio.Lock()
_DATA_DIR = PLUGIN_ROOT / "data"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _jobs_file() -> Path:
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    return _DATA_DIR / "jobs.json"


def _videos_dir() -> Path:
    d = _DATA_DIR / "videos"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _images_dir() -> Path:
    d = _DATA_DIR / "images"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _prefs_file() -> Path:
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    return _DATA_DIR / "preferences.json"


def _rate_limit_file() -> Path:
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    return _DATA_DIR / "rate_limit.json"


def _load_preferences_unlocked() -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "model": os.environ.get("GEMINI_DEFAULT_MODEL", "").strip(),
        "effort": os.environ.get("GEMINI_DEFAULT_EFFORT", "").strip(),
        "cooldown_seconds": max(
            MIN_COOLDOWN_SECONDS,
            int(os.environ.get("GEMINI_COOLDOWN_SECONDS", str(MIN_COOLDOWN_SECONDS)) or MIN_COOLDOWN_SECONDS),
        ),
        "browser": cdp_browser.DEFAULT_BROWSER,
    }
    path = _prefs_file()
    if not path.is_file():
        return defaults
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            merged = dict(defaults)
            merged.update({k: v for k, v in raw.items() if k in defaults})
            merged["cooldown_seconds"] = max(MIN_COOLDOWN_SECONDS, int(merged.get("cooldown_seconds") or MIN_COOLDOWN_SECONDS))
            return merged
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return defaults


def _save_preferences_unlocked(prefs: dict[str, Any]) -> None:
    path = _prefs_file()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(prefs, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _load_rate_limit_unlocked() -> dict[str, Any]:
    path = _rate_limit_file()
    if not path.is_file():
        return {"last_request_ts": 0.0, "image_timestamps": [], "video_timestamps": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "last_request_ts": float(raw.get("last_request_ts") or 0.0),
                "image_timestamps": [float(x) for x in (raw.get("image_timestamps") or [])],
                "video_timestamps": [float(x) for x in (raw.get("video_timestamps") or [])],
            }
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return {"last_request_ts": 0.0, "image_timestamps": [], "video_timestamps": []}


def _save_rate_limit_unlocked(state: dict[str, Any]) -> None:
    path = _rate_limit_file()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _check_rate_limit(media_type: str, requested_count: int = 1) -> tuple[bool, str, dict[str, Any]]:
    now = time.time()
    cutoff = now - 3600.0
    with _STORE_LOCK:
        prefs = _load_preferences_unlocked()
        rl = _load_rate_limit_unlocked()
        cooldown = max(MIN_COOLDOWN_SECONDS, int(prefs.get("cooldown_seconds") or MIN_COOLDOWN_SECONDS))
        img_ts = [t for t in rl["image_timestamps"] if t >= cutoff]
        vid_ts = [t for t in rl["video_timestamps"] if t >= cutoff]
        last_ts = rl["last_request_ts"]

    elapsed = now - last_ts
    remaining_cd = max(0, int(round(cooldown - elapsed)))
    info = {
        "cooldown_seconds": cooldown,
        "cooldown_remaining": remaining_cd,
        "images_last_hour": len(img_ts),
        "max_images_per_hour": MAX_IMAGES_PER_HOUR,
        "videos_last_hour": len(vid_ts),
        "max_videos_per_hour": MAX_VIDEOS_PER_HOUR,
    }

    if remaining_cd > 0:
        return (
            False,
            f"Cooldown ativo para uso seguro: aguarde {remaining_cd}s antes da próxima requisição ao Gemini.",
            info,
        )

    if media_type == "image" and (len(img_ts) + requested_count) > MAX_IMAGES_PER_HOUR:
        return (
            False,
            f"Limite de segurança atingido ({len(img_ts)}/{MAX_IMAGES_PER_HOUR} imagens na última hora). Aguarde um pouco antes de gerar mais.",
            info,
        )
    if media_type == "video" and (len(vid_ts) + requested_count) > MAX_VIDEOS_PER_HOUR:
        return (
            False,
            f"Limite de segurança atingido ({len(vid_ts)}/{MAX_VIDEOS_PER_HOUR} vídeos na última hora). Aguarde um pouco antes de gerar mais.",
            info,
        )
    return True, "", info


def _record_request(media_type: str) -> None:
    now = time.time()
    cutoff = now - 3600.0
    with _STORE_LOCK:
        rl = _load_rate_limit_unlocked()
        rl["last_request_ts"] = now
        rl["image_timestamps"] = [t for t in rl["image_timestamps"] if t >= cutoff]
        rl["video_timestamps"] = [t for t in rl["video_timestamps"] if t >= cutoff]
        if media_type == "image":
            rl["image_timestamps"].append(now)
        else:
            rl["video_timestamps"].append(now)
        _save_rate_limit_unlocked(rl)


def _load_jobs_unlocked() -> dict[str, dict[str, Any]]:
    path = _jobs_file()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw
    except (OSError, json.JSONDecodeError):
        try:
            backup = path.with_suffix(".json.bak")
            shutil.copy2(path, backup)
        except OSError:
            pass
    return {}


def _save_jobs_unlocked(jobs: dict[str, dict[str, Any]]) -> None:
    path = _jobs_file()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(jobs, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _validate_job_id(job_id: str) -> str:
    cleaned = (job_id or "").strip()
    if not VALID_JOB_ID_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid job_id: {job_id!r}")
    return cleaned


def _public_job_view(job: dict[str, Any]) -> dict[str, Any]:
    view = dict(job)
    # Never expose internal baseline_srcs array to UI card payload
    view.pop("baseline_srcs", None)
    media_type = view.get("media_type") or "video"
    view["media_type"] = media_type

    media_path = view.get("media_path") or view.get("image_path") or view.get("video_path")
    has_media = False
    if media_path:
        p = Path(media_path)
        has_media = p.is_file() and p.stat().st_size > 0
        if has_media:
            view["file_size"] = p.stat().st_size
            uri = p.resolve().as_uri()
            view["media_path"] = str(p.resolve())
            view["media_uri"] = uri
            if media_type == "video":
                view["video_path"] = str(p.resolve())
                view["video_uri"] = uri
            else:
                view["image_path"] = str(p.resolve())
                view["image_uri"] = uri
    view["has_media"] = has_media
    view["has_video"] = has_media if media_type == "video" else False
    view["has_image"] = has_media if media_type == "image" else False
    return view


def _default_title(prompt: str, media_type: str = "video") -> str:
    words = [w for w in (prompt or "").strip().split() if w]
    if not words:
        return "Imagem do Gemini" if media_type == "image" else "Vídeo do Gemini"
    short = " ".join(words[:6])
    return short if len(short) <= 52 else short[:49].rstrip() + "..."


def _tool_result(text: str, structured: dict[str, Any], is_error: bool = False) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=structured,
        is_error=is_error,
    )


def _active_generating_chat_urls(exclude_job_id: str = "") -> set[str]:
    """Returns chat URLs of other jobs currently generating (within the last 20 minutes)."""
    now_ts = time.time()
    urls: set[str] = set()
    with _STORE_LOCK:
        jobs = _load_jobs_unlocked()
    for jid, job in jobs.items():
        if jid == exclude_job_id:
            continue
        if job.get("status") != "generating":
            continue
        chat_url = (job.get("chat_url") or "").strip()
        if not chat_url:
            continue
        updated_raw = job.get("updated_at") or job.get("created_at") or ""
        try:
            ts = datetime.fromisoformat(updated_raw.replace("Z", "+00:00")).timestamp()
            if (now_ts - ts) > 20 * 60:
                continue
        except ValueError:
            pass
        urls.add(chat_url)
    return urls


def _browser_label(browser_name: str) -> str:
    labels = {
        "opera": "Opera",
        "opera_gx": "Opera GX",
        "edge": "Edge",
        "chrome": "Chrome",
        "brave": "Brave",
        "vivaldi": "Vivaldi",
        "arc": "Arc",
    }
    key = (browser_name or "").strip().lower()
    return labels.get(key, key.capitalize() if key and key != "auto" else "Navegador padrão")


def _create_job(
    prompt: str,
    media_type: str = "video",
    title: str = "",
    aspect_ratio: str = "",
    stage_message: str = "",
    reference_image: str = "",
    browser_used: str = "",
) -> dict[str, Any]:
    norm_media = "image" if media_type == "image" else "video"
    prefix = "gi" if norm_media == "image" else "gv"
    job_id = f"{prefix}_{uuid.uuid4().hex[:10]}"
    now = _now_iso()
    default_ratio = "1:1" if norm_media == "image" else "16:9"
    default_stage = "Abrindo o app do Gemini..."
    job: dict[str, Any] = {
        "job_id": job_id,
        "media_type": norm_media,
        "title": title.strip() or _default_title(prompt, norm_media),
        "prompt": prompt.strip(),
        "aspect_ratio": aspect_ratio.strip() or default_ratio,
        "reference_image": reference_image.strip() or None,
        "browser_used": browser_used or None,
        "model_used": None,
        "effort_used": None,
        "chat_url": None,
        "cdp_port": None,
        "baseline_srcs": [],
        "status": "generating",
        "stage_message": stage_message.strip() or default_stage,
        "error_message": None,
        "notes": None,
        "media_path": None,
        "media_uri": None,
        "video_path": None,
        "video_uri": None,
        "image_path": None,
        "image_uri": None,
        "filename": None,
        "mime_type": "image/png" if norm_media == "image" else "video/mp4",
        "file_size": 0,
        "width": None,
        "height": None,
        "duration_seconds": None,
        "created_at": now,
        "updated_at": now,
        "completed_at": None,
    }
    with _STORE_LOCK:
        jobs = _load_jobs_unlocked()
        jobs[job_id] = job
        _save_jobs_unlocked(jobs)
    return job


mcp = MCPServer(
    name="gemini-video",
    title="Gemini Media (Vídeo & Imagem)",
    version="1.3.0",
    instructions=(
        "MCP App server for generating videos and images via the Gemini web app "
        "using the user's default Chromium browser, preferred model & thinking effort, "
        "mandatory 15s cooldown, and max 3 images per prompt."
    ),
)


@mcp.resource(
    APP_URI,
    name="Gemini Media Card",
    title="Gemini Video & Image Inline Card",
    description="Inline chat card displaying live generation status, an embedded MP4 player, or an image viewer.",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def card_html() -> str:
    override = os.environ.get("GEMINI_VIDEO_APP_HTML")
    html_path = Path(override) if override else DEFAULT_HTML_PATH
    if not html_path.is_file():
        return (
            "<!doctype html><html><body style='font-family:sans-serif;padding:16px'>"
            f"UI bundle not found at {html_path}. Run ui/build.py."
            "</body></html>"
        )
    return html_path.read_text(encoding="utf-8")


@mcp.tool(
    name="start_video_card",
    title="Iniciar card de vídeo do Gemini",
    description=(
        "Cria um novo job de geração de vídeo e exibe imediatamente o card inline "
        "no chat com status ao vivo enquanto o app do Gemini gera o vídeo."
    ),
    meta=INLINE_META,
    structured_output=False,
)
def start_video_card(
    prompt: str = "",
    title: str = "",
    aspect_ratio: str = "16:9",
    stage_message: str = "Abrindo o app do Gemini...",
    reference_image: str = "",
) -> CallToolResult:
    job = _create_job(
        prompt=prompt,
        media_type="video",
        title=title,
        aspect_ratio=aspect_ratio,
        stage_message=stage_message,
        reference_image=reference_image,
    )
    view = _public_job_view(job)
    return _tool_result(
        text=(
            f"Card inline criado (job_id: {job['job_id']}). "
            f"Status: generating — {job['stage_message']}"
        ),
        structured={"job": view},
    )


@mcp.tool(
    name="update_video_status",
    title="Atualizar status da mídia",
    description=(
        "Atualiza o status e a mensagem de progresso de um job de vídeo ou imagem em andamento "
        "(ex.: waiting_login, generating, error). O card inline já exibido no chat "
        "atualiza automaticamente."
    ),
    structured_output=False,
)
def update_video_status(
    job_id: str,
    status: str = "generating",
    stage_message: str = "",
    error_message: str = "",
) -> CallToolResult:
    try:
        clean_id = _validate_job_id(job_id)
    except ValueError as exc:
        return _tool_result(str(exc), {"error": str(exc)}, is_error=True)

    norm_status = (status or "generating").strip().lower()
    if norm_status not in VALID_STATUSES:
        msg = f"Status inválido: {status!r}. Use um de: {sorted(VALID_STATUSES)}"
        return _tool_result(msg, {"error": msg}, is_error=True)

    with _STORE_LOCK:
        jobs = _load_jobs_unlocked()
        job = jobs.get(clean_id)
        if not job:
            msg = f"Job não encontrado: {clean_id}"
            return _tool_result(msg, {"error": msg}, is_error=True)

        job["status"] = norm_status
        if stage_message.strip():
            job["stage_message"] = stage_message.strip()
        if error_message.strip():
            job["error_message"] = error_message.strip()
        elif norm_status != "error":
            job["error_message"] = None
        job["updated_at"] = _now_iso()
        if norm_status == "error":
            job["completed_at"] = job["updated_at"]

        jobs[clean_id] = job
        _save_jobs_unlocked(jobs)
        view = _public_job_view(job)

    return _tool_result(
        text=f"Job {clean_id} atualizado para '{norm_status}': {view.get('stage_message') or view.get('error_message') or ''}",
        structured={"job": view},
    )


@mcp.tool(
    name="complete_video_card",
    title="Concluir card com player de vídeo",
    description=(
        "Registra o arquivo de vídeo baixado do app do Gemini, copia para o "
        "armazenamento persistente do plugin e renderiza o card inline pronto com "
        "player HTML5 embutido."
    ),
    meta=INLINE_META,
    structured_output=False,
)
def complete_video_card(
    job_id: str,
    video_path: str,
    title: str = "",
    duration_seconds: float | None = None,
    notes: str = "",
) -> CallToolResult:
    try:
        clean_id = _validate_job_id(job_id)
    except ValueError as exc:
        return _tool_result(str(exc), {"error": str(exc)}, is_error=True)

    src = Path(video_path).expanduser()
    if not src.is_file():
        msg = f"Arquivo de vídeo não encontrado em: {video_path}"
        return _tool_result(msg, {"error": msg}, is_error=True)

    size = src.stat().st_size
    if size <= 0:
        msg = f"Arquivo de vídeo está vazio: {video_path}"
        return _tool_result(msg, {"error": msg}, is_error=True)

    ext = src.suffix.lower() if src.suffix else ".mp4"
    if ext not in {".mp4", ".webm", ".mov", ".m4v", ".mkv"}:
        ext = ".mp4"
    mime_type, _ = mimetypes.guess_type(f"video{ext}")
    if not mime_type or not mime_type.startswith("video/"):
        mime_type = "video/mp4"

    dest = (_videos_dir() / f"{clean_id}{ext}").resolve()
    if src.resolve() != dest:
        shutil.copy2(src, dest)

    now = _now_iso()
    with _STORE_LOCK:
        jobs = _load_jobs_unlocked()
        job = jobs.get(clean_id)
        if not job:
            job = {
                "job_id": clean_id,
                "media_type": "video",
                "title": title.strip() or src.stem or "Vídeo do Gemini",
                "prompt": "",
                "aspect_ratio": "16:9",
                "reference_image": None,
                "created_at": now,
            }
        job["media_type"] = "video"
        if title.strip():
            job["title"] = title.strip()
        if duration_seconds is not None:
            job["duration_seconds"] = round(float(duration_seconds), 1)
        if notes.strip():
            job["notes"] = notes.strip()

        job["status"] = "ready"
        job["stage_message"] = "Vídeo pronto"
        job["error_message"] = None
        job["media_path"] = str(dest)
        job["media_uri"] = dest.as_uri()
        job["video_path"] = str(dest)
        job["video_uri"] = dest.as_uri()
        job["filename"] = f"{clean_id}{ext}"
        job["mime_type"] = mime_type
        job["file_size"] = dest.stat().st_size
        job["updated_at"] = now
        job["completed_at"] = now

        jobs[clean_id] = job
        _save_jobs_unlocked(jobs)
        view = _public_job_view(job)

    size_mb = view["file_size"] / (1024 * 1024)
    return _tool_result(
        text=(
            f"Vídeo pronto no card inline (job_id: {clean_id}, {size_mb:.1f} MB). "
            f"Arquivo salvo em: {dest}"
        ),
        structured={"job": view},
    )


@mcp.tool(
    name="complete_image_card",
    title="Concluir card com imagem",
    description=(
        "Registra uma imagem baixada do app do Gemini, copia para o armazenamento "
        "persistente do plugin e renderiza o card inline pronto com visualizador."
    ),
    meta=INLINE_META,
    structured_output=False,
)
def complete_image_card(
    job_id: str,
    image_path: str,
    title: str = "",
    notes: str = "",
    width: int | None = None,
    height: int | None = None,
) -> CallToolResult:
    try:
        clean_id = _validate_job_id(job_id)
    except ValueError as exc:
        return _tool_result(str(exc), {"error": str(exc)}, is_error=True)

    src = Path(image_path).expanduser()
    if not src.is_file():
        msg = f"Arquivo de imagem não encontrado em: {image_path}"
        return _tool_result(msg, {"error": msg}, is_error=True)

    size = src.stat().st_size
    if size <= 0:
        msg = f"Arquivo de imagem está vazio: {image_path}"
        return _tool_result(msg, {"error": msg}, is_error=True)

    raw_head = src.read_bytes()[:16]
    ext, mime_type = cdp_browser._detect_image_ext_and_mime(raw_head)
    dest = (_images_dir() / f"{clean_id}{ext}").resolve()
    if src.resolve() != dest:
        shutil.copy2(src, dest)

    now = _now_iso()
    with _STORE_LOCK:
        jobs = _load_jobs_unlocked()
        job = jobs.get(clean_id)
        if not job:
            job = {
                "job_id": clean_id,
                "media_type": "image",
                "title": title.strip() or src.stem or "Imagem do Gemini",
                "prompt": "",
                "aspect_ratio": "1:1",
                "reference_image": None,
                "created_at": now,
            }
        job["media_type"] = "image"
        if title.strip():
            job["title"] = title.strip()
        if notes.strip():
            job["notes"] = notes.strip()
        if width is not None:
            job["width"] = int(width)
        if height is not None:
            job["height"] = int(height)

        job["status"] = "ready"
        job["stage_message"] = "Imagem pronta"
        job["error_message"] = None
        job["media_path"] = str(dest)
        job["media_uri"] = dest.as_uri()
        job["image_path"] = str(dest)
        job["image_uri"] = dest.as_uri()
        job["filename"] = f"{clean_id}{ext}"
        job["mime_type"] = mime_type
        job["file_size"] = dest.stat().st_size
        job["updated_at"] = now
        job["completed_at"] = now

        jobs[clean_id] = job
        _save_jobs_unlocked(jobs)
        view = _public_job_view(job)

    size_kb = view["file_size"] / 1024
    return _tool_result(
        text=(
            f"Imagem pronta no card inline (job_id: {clean_id}, {size_kb:.0f} KB). "
            f"Arquivo salvo em: {dest}"
        ),
        structured={"job": view},
    )


@mcp.tool(
    name="show_video_card",
    title="Exibir card de mídia",
    description=(
        "Exibe o card inline no chat para um job específico (vídeo ou imagem) ou, "
        "se job_id for omitido, para a mídia mais recente gerada."
    ),
    meta=INLINE_META,
    structured_output=False,
)
def show_video_card(job_id: str = "") -> CallToolResult:
    with _STORE_LOCK:
        jobs = _load_jobs_unlocked()
        if job_id.strip():
            try:
                clean_id = _validate_job_id(job_id)
            except ValueError as exc:
                return _tool_result(str(exc), {"error": str(exc)}, is_error=True)
            job = jobs.get(clean_id)
            if not job:
                msg = f"Job não encontrado: {clean_id}"
                return _tool_result(msg, {"error": msg}, is_error=True)
        else:
            if not jobs:
                empty_job = {
                    "job_id": "",
                    "media_type": "video",
                    "title": "Nenhuma mídia gerada ainda",
                    "prompt": "Peça para eu gerar um vídeo ou imagem no app do Gemini para começar.",
                    "aspect_ratio": "16:9",
                    "status": "error",
                    "error_message": "Ainda não há vídeos ou imagens salvos localmente.",
                    "has_media": False,
                    "has_video": False,
                    "has_image": False,
                }
                return _tool_result(
                    text="Ainda não há vídeos ou imagens salvos no histórico local.",
                    structured={"job": empty_job},
                )
            job = max(jobs.values(), key=lambda item: item.get("updated_at") or item.get("created_at") or "")
        view = _public_job_view(job)

    kind = "imagem" if view.get("media_type") == "image" else "vídeo"
    return _tool_result(
        text=f"Exibindo card ({kind}) '{view.get('title')}' (job_id: {view.get('job_id')}, status: {view.get('status')}).",
        structured={"job": view},
    )


@mcp.tool(
    name="list_video_jobs",
    title="Listar vídeos gerados",
    description="Lista os jobs de vídeo (e imagem) salvos localmente (mais recentes primeiro).",
    structured_output=False,
)
def list_video_jobs(limit: int = 10) -> CallToolResult:
    return list_media_jobs(media_type="all", limit=limit)


@mcp.tool(
    name="list_media_jobs",
    title="Listar mídias geradas",
    description="Lista os jobs de vídeo e/ou imagem salvos localmente (media_type: 'all', 'video' ou 'image').",
    structured_output=False,
)
def list_media_jobs(media_type: str = "all", limit: int = 10) -> CallToolResult:
    safe_limit = max(1, min(int(limit), 50))
    filt = (media_type or "all").strip().lower()
    with _STORE_LOCK:
        jobs = _load_jobs_unlocked()
        values = list(jobs.values())
        if filt in {"video", "image"}:
            values = [j for j in values if (j.get("media_type") or "video") == filt]
        ordered = sorted(
            values,
            key=lambda item: item.get("updated_at") or item.get("created_at") or "",
            reverse=True,
        )[:safe_limit]
        views = [_public_job_view(j) for j in ordered]

    if not views:
        return _tool_result("Nenhuma mídia salva ainda.", {"jobs": []})

    lines = [
        f"- {j['job_id']} | {j['media_type']} | {j['status']} | {j['title']} ({j.get('file_size', 0) // 1024} KB)"
        for j in views
    ]
    return _tool_result("\n".join(lines), {"jobs": views})


@mcp.tool(
    name="app_get_job",
    title="App: consultar job",
    description="App-only tool for polling the latest state of a media job.",
    meta=APP_ONLY_META,
    structured_output=False,
)
def app_get_job(job_id: str) -> CallToolResult:
    try:
        clean_id = _validate_job_id(job_id)
    except ValueError as exc:
        return _tool_result(str(exc), {"error": str(exc)}, is_error=True)

    with _STORE_LOCK:
        jobs = _load_jobs_unlocked()
        job = jobs.get(clean_id)
        if not job:
            return _tool_result("Not found", {"error": f"Job não encontrado: {clean_id}"}, is_error=True)
        view = _public_job_view(job)

    return _tool_result(f"Job {clean_id}: {view['status']}", {"job": view})


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _read_media_chunk(job_id: str, offset: int = 0, length: int = 393216) -> CallToolResult:
    try:
        clean_id = _validate_job_id(job_id)
    except ValueError as exc:
        return _tool_result(str(exc), {"error": str(exc)}, is_error=True)

    with _STORE_LOCK:
        jobs = _load_jobs_unlocked()
        job = jobs.get(clean_id)

    raw_path = (job or {}).get("media_path") or (job or {}).get("image_path") or (job or {}).get("video_path")
    if not job or not raw_path:
        return _tool_result("Media unavailable", {"error": "Mídia não disponível para este job."}, is_error=True)

    allowed_roots = [_videos_dir().resolve(), _images_dir().resolve()]
    target = Path(raw_path).resolve()
    if not any(_is_relative_to(target, root) for root in allowed_roots):
        return _tool_result("Invalid path", {"error": "Caminho de mídia fora do diretório do plugin."}, is_error=True)

    if not target.is_file():
        return _tool_result("Missing file", {"error": "Arquivo de mídia não encontrado em disco."}, is_error=True)

    total_size = target.stat().st_size
    safe_offset = max(0, min(int(offset), total_size))
    safe_len = max(1024, min(int(length), MAX_CHUNK_BYTES))

    with target.open("rb") as fh:
        fh.seek(safe_offset)
        chunk = fh.read(safe_len)

    eof = (safe_offset + len(chunk)) >= total_size
    encoded = base64.b64encode(chunk).decode("ascii")
    payload = {
        "job_id": clean_id,
        "offset": safe_offset,
        "bytes_read": len(chunk),
        "total_size": total_size,
        "mime_type": job.get("mime_type") or ("image/png" if job.get("media_type") == "image" else "video/mp4"),
        "eof": eof,
        "chunk_base64": encoded,
    }
    return _tool_result(
        f"Chunk {safe_offset}..{safe_offset + len(chunk)}/{total_size}",
        payload,
    )


@mcp.tool(
    name="app_get_video_chunk",
    title="App: carregar trecho do vídeo",
    description="App-only tool that streams base64 chunks of a persisted media file for in-card Blob playback.",
    meta=APP_ONLY_META,
    structured_output=False,
)
def app_get_video_chunk(
    job_id: str,
    offset: int = 0,
    length: int = 393216,
) -> CallToolResult:
    return _read_media_chunk(job_id=job_id, offset=offset, length=length)


@mcp.tool(
    name="app_get_media_chunk",
    title="App: carregar trecho de mídia",
    description="App-only tool that streams base64 chunks of a persisted video or image for in-card Blob rendering.",
    meta=APP_ONLY_META,
    structured_output=False,
)
def app_get_media_chunk(
    job_id: str,
    offset: int = 0,
    length: int = 393216,
) -> CallToolResult:
    return _read_media_chunk(job_id=job_id, offset=offset, length=length)


def _get_downloads_dir() -> Path:
    if os.name == "nt":
        try:
            import winreg

            key_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                raw_val, _ = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")
            expanded = os.path.expandvars(str(raw_val))
            if expanded:
                return Path(expanded)
        except OSError:
            pass
    return Path.home() / "Downloads"


def _sanitize_download_name(raw_name: str, fallback: str, suffix: str) -> str:
    clean_suffix = suffix if suffix.startswith(".") else f".{suffix}" if suffix else ""
    stem = raw_name or fallback
    if clean_suffix and stem.lower().endswith(clean_suffix.lower()):
        stem = stem[: -len(clean_suffix)]
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", stem).strip(" .-")
    stem = re.sub(r"\s+", " ", stem)[:80] or fallback
    return f"{stem}{clean_suffix}"


def _unique_dest_path(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for idx in range(1, 1000):
        next_candidate = directory / f"{stem} ({idx}){suffix}"
        if not next_candidate.exists():
            return next_candidate
    return directory / f"{stem}-{uuid.uuid4().hex[:6]}{suffix}"


@mcp.tool(
    name="app_save_media_to_downloads",
    title="App: salvar mídia em Downloads",
    description="App-only tool that copies a persisted media file directly into the user's Downloads folder.",
    meta=APP_ONLY_META,
    structured_output=False,
)
def app_save_media_to_downloads(job_id: str) -> CallToolResult:
    try:
        clean_id = _validate_job_id(job_id)
    except ValueError as exc:
        return _tool_result(str(exc), {"error": str(exc)}, is_error=True)

    with _STORE_LOCK:
        jobs = _load_jobs_unlocked()
        job = jobs.get(clean_id)

    raw_path = (job or {}).get("media_path") or (job or {}).get("image_path") or (job or {}).get("video_path")
    if not job or not raw_path:
        return _tool_result("Media unavailable", {"error": "Mídia não disponível para este job."}, is_error=True)

    allowed_roots = [_videos_dir().resolve(), _images_dir().resolve()]
    target = Path(raw_path).resolve()
    if not any(_is_relative_to(target, root) for root in allowed_roots):
        return _tool_result("Invalid path", {"error": "Caminho de mídia fora do diretório do plugin."}, is_error=True)

    if not target.is_file():
        return _tool_result("Missing file", {"error": "Arquivo de mídia não encontrado em disco."}, is_error=True)

    downloads_dir = _get_downloads_dir()
    try:
        downloads_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _tool_result("Downloads error", {"error": f"Não foi possível acessar Downloads: {exc}"}, is_error=True)

    is_img = (job.get("media_type") or "video") == "image"
    default_fallback = f"gemini-{'image' if is_img else 'video'}-{clean_id}"
    preferred = job.get("filename") or job.get("title") or default_fallback
    dest_name = _sanitize_download_name(preferred, default_fallback, target.suffix or (".png" if is_img else ".mp4"))
    dest = _unique_dest_path(downloads_dir, dest_name)

    try:
        shutil.copy2(target, dest)
    except OSError as exc:
        return _tool_result("Copy failed", {"error": f"Falha ao salvar arquivo: {exc}"}, is_error=True)

    payload = {
        "job_id": clean_id,
        "filename": dest.name,
        "saved_path": str(dest),
        "directory": str(downloads_dir),
        "file_size": dest.stat().st_size,
    }
    return _tool_result(f"Salvo em Downloads: {dest.name}", payload)


@mcp.tool(
    name="launch_gemini_browser",
    title="Abrir navegador padrão para o Gemini",
    description=(
        "Abre automaticamente o navegador padrão do Windows (se baseado em Chromium: "
        "Opera, Chrome, Edge, Brave, Vivaldi) ou o navegador especificado com perfil "
        "dedicado persistente e CDP ativo direto em https://gemini.google.com/app."
    ),
    structured_output=False,
)
async def launch_gemini_browser(
    browser: str = cdp_browser.DEFAULT_BROWSER,
    cdp_port: int = cdp_browser.DEFAULT_CDP_PORT,
) -> CallToolResult:
    try:
        info = await asyncio.to_thread(
            cdp_browser.launch_browser,
            _DATA_DIR,
            browser,
            cdp_port,
        )
    except Exception as exc:
        return _tool_result(f"Falha ao abrir navegador: {exc}", {"error": str(exc)}, is_error=True)

    return _tool_result(info["message"], info)


@mcp.tool(
    name="gemini_browser_status",
    title="Verificar status do navegador do Gemini",
    description=(
        "Verifica qual é o navegador padrão do Windows, se há uma janela CDP ativa, "
        "se a conta Google está logada no gemini.google.com e se 'Crie vídeos' e "
        "'Criar imagens' estão liberados."
    ),
    structured_output=False,
)
async def gemini_browser_status(
    cdp_port: int = cdp_browser.DEFAULT_CDP_PORT,
) -> CallToolResult:
    try:
        status = await cdp_browser.inspect_browser_status(
            cdp_port=cdp_port,
            data_dir=_DATA_DIR,
            protected_urls=_active_generating_chat_urls(),
        )
    except Exception as exc:
        return _tool_result(f"Erro ao inspecionar navegador: {exc}", {"error": str(exc)}, is_error=True)

    sys_def = status.get("system_default_browser") or {}
    def_txt = f"Padrão do Windows: {sys_def.get('browser') or 'desconhecido'}." if sys_def else ""

    if not status.get("connected"):
        return _tool_result(f"{def_txt} {status.get('message', 'Navegador desconectado.')}".strip(), status)

    gem = status.get("gemini") or {}
    vtool = status.get("video_tool") or {}
    itool = status.get("image_tool") or {}
    summary = (
        f"Conectado ({status.get('browser_version')}, porta {status.get('cdp_port')}). {def_txt} "
        f"Logado no Gemini: {'sim' if gem.get('signed_in') else 'não'}. "
        f"Criar imagens: {'disponível' if itool.get('available') else (itool.get('label') or 'indisponível/não verificado')}. "
        f"Crie vídeos: {'disponível' if vtool.get('available') else (vtool.get('label') or 'indisponível/não verificado')}."
    )
    return _tool_result(summary, status)


@mcp.tool(
    name="get_gemini_preferences",
    title="Consultar preferências do Gemini",
    description=(
        "Retorna o modelo padrão, nível de raciocínio (esforço), cooldown mínimo "
        "(>= 15s), navegador padrão e contadores de uso na última hora."
    ),
    structured_output=False,
)
def get_gemini_preferences() -> CallToolResult:
    with _STORE_LOCK:
        prefs = _load_preferences_unlocked()
    _, _, rl_info = _check_rate_limit("image", 0)
    payload = {
        "preferences": prefs,
        "limits": {
            **rl_info,
            "min_cooldown_seconds": MIN_COOLDOWN_SECONDS,
            "max_images_per_prompt": MAX_IMAGES_PER_PROMPT,
        },
    }
    model_txt = prefs["model"] or "(atual do Gemini / não definido)"
    effort_txt = prefs["effort"] or "(atual do Gemini / não definido)"
    text = (
        f"Preferências atuais — Modelo: {model_txt} | Esforço: {effort_txt} | "
        f"Cooldown: {prefs['cooldown_seconds']}s (mín. {MIN_COOLDOWN_SECONDS}s) | "
        f"Máx. fotos/pedido: {MAX_IMAGES_PER_PROMPT} | "
        f"Uso última hora: {rl_info['images_last_hour']}/{MAX_IMAGES_PER_HOUR} imagens, "
        f"{rl_info['videos_last_hour']}/{MAX_VIDEOS_PER_HOUR} vídeos."
    )
    return _tool_result(text, payload)


@mcp.tool(
    name="set_gemini_preferences",
    title="Definir modelo, esforço e cooldown padrão",
    description=(
        "Salva as preferências padrão do usuário para geração no app do Gemini: "
        "model ('auto', 'helio', 'neon', 'carbon' ou 'current'), effort ('baixo', "
        "'medio', 'alto' ou 'current'), cooldown_seconds (mínimo 15s) e browser ('auto', 'opera', 'edge', 'chrome')."
    ),
    structured_output=False,
)
def set_gemini_preferences(
    model: str = "",
    effort: str = "",
    cooldown_seconds: int | None = None,
    browser: str = "",
) -> CallToolResult:
    with _STORE_LOCK:
        prefs = _load_preferences_unlocked()
        if model.strip():
            m = model.strip().lower()
            prefs["model"] = "" if m in ("current", "atual", "none", "limpar") else model.strip()
        if effort.strip():
            e = effort.strip().lower()
            prefs["effort"] = "" if e in ("current", "atual", "none", "limpar") else effort.strip()
        if cooldown_seconds is not None:
            prefs["cooldown_seconds"] = max(MIN_COOLDOWN_SECONDS, int(cooldown_seconds))
        if browser.strip():
            prefs["browser"] = browser.strip().lower()
        _save_preferences_unlocked(prefs)

    return _tool_result(
        (
            f"Preferências salvas — Modelo: {prefs['model'] or 'atual do Gemini'} | "
            f"Esforço: {prefs['effort'] or 'atual do Gemini'} | "
            f"Cooldown: {prefs['cooldown_seconds']}s | Navegador: {prefs['browser']}."
        ),
        {"preferences": prefs},
    )


@mcp.tool(
    name="gemini_generate_in_browser",
    title="Gerar vídeo no Gemini (navegador padrão)",
    description=(
        "Cria o card inline no chat, abre (ou reutiliza) o navegador padrão do PC "
        "via CDP, aplica o modelo e esforço preferidos, ativa 'Crie vídeos', "
        "envia opcionalmente um arquivo de referência local (mp4/png/jpg) e submete "
        "o prompt no app do Gemini respeitando o cooldown mínimo de 15s."
    ),
    meta=INLINE_META,
    structured_output=False,
)
async def gemini_generate_in_browser(
    prompt: str,
    title: str = "",
    file_path: str = "",
    aspect_ratio: str = "16:9",
    model: str = "",
    effort: str = "",
    use_video_tool: bool = True,
    browser: str = "",
    cdp_port: int = cdp_browser.DEFAULT_CDP_PORT,
) -> CallToolResult:
    allowed, limit_msg, limit_info = _check_rate_limit("video", 1)
    if not allowed:
        err_job = {
            "job_id": "",
            "media_type": "video",
            "title": title.strip() or _default_title(prompt, "video"),
            "prompt": prompt.strip(),
            "aspect_ratio": aspect_ratio.strip() or "16:9",
            "status": "error",
            "error_message": limit_msg,
            "has_media": False,
        }
        return _tool_result(limit_msg, {"job": err_job, "limits": limit_info}, is_error=True)

    if _GENERATION_LOCK.locked():
        msg = "Já existe outra geração em andamento no navegador. Aguarde ela finalizar."
        return _tool_result(msg, {"error": msg}, is_error=True)

    with _STORE_LOCK:
        prefs = _load_preferences_unlocked()
    effective_model = model.strip() or prefs.get("model", "")
    effective_effort = effort.strip() or prefs.get("effort", "")
    effective_browser = browser.strip() or prefs.get("browser", cdp_browser.DEFAULT_BROWSER)

    job = _create_job(
        prompt=prompt,
        media_type="video",
        title=title,
        aspect_ratio=aspect_ratio,
        stage_message="Conectando ao navegador...",
        reference_image=file_path,
    )
    job_id = job["job_id"]

    resolved_browser = effective_browser
    active_port = cdp_port
    async with _GENERATION_LOCK:
        try:
            launch_info = await asyncio.to_thread(cdp_browser.launch_browser, _DATA_DIR, effective_browser, cdp_port)
            resolved_browser = launch_info.get("browser") or effective_browser
            active_port = int(launch_info.get("cdp_port") or cdp_port)
            res = await cdp_browser.submit_gemini_prompt(
                prompt=prompt.strip(),
                file_path=file_path.strip(),
                use_video_tool=use_video_tool,
                media_type="video",
                new_chat=True,
                cdp_port=active_port,
                data_dir=_DATA_DIR,
                protected_urls=_active_generating_chat_urls(exclude_job_id=job_id),
                model=effective_model,
                effort=effective_effort,
            )
            if res.get("ok"):
                _record_request("video")
        except Exception as exc:
            res = {"ok": False, "reason": "exception", "message": str(exc)}

    browser_display = _browser_label(resolved_browser)
    msel = res.get("model_selection") or {}
    with _STORE_LOCK:
        jobs = _load_jobs_unlocked()
        job = jobs[job_id]
        job["browser_used"] = browser_display
        job["model_used"] = msel.get("model_applied") or effective_model or None
        job["effort_used"] = msel.get("effort_applied") or effective_effort or None
        job["cdp_port"] = int(res.get("cdp_port") or active_port)
        if res.get("chat_url"):
            job["chat_url"] = res["chat_url"]
        if res.get("baseline_srcs"):
            job["baseline_srcs"] = res["baseline_srcs"]

        if res.get("ok"):
            job["status"] = "generating"
            job["stage_message"] = f"Prompt enviado no Gemini ({browser_display}). Renderizando vídeo..."
            notes_parts = []
            if res.get("file_uploaded"):
                notes_parts.append(f"Arquivo enviado automaticamente pelo {browser_display}.")
            if msel.get("warning"):
                notes_parts.append(msel["warning"])
            if notes_parts:
                job["notes"] = " ".join(notes_parts)
        elif res.get("reason") == "waiting_login":
            job["status"] = "waiting_login"
            job["stage_message"] = res.get("message")
        else:
            job["status"] = "error"
            job["error_message"] = res.get("message", "Erro ao enviar prompt no Gemini.")
            job["completed_at"] = _now_iso()
        job["updated_at"] = _now_iso()
        jobs[job_id] = job
        _save_jobs_unlocked(jobs)
        view = _public_job_view(job)

    if res.get("ok"):
        text = (
            f"Prompt de vídeo enviado no Gemini via {browser_display} (job_id: {job_id}). "
            "Use gemini_collect_video após aguardar a renderização para baixar e exibir o player."
        )
    else:
        text = f"Job {job_id} — {res.get('reason')}: {res.get('message')}"

    return _tool_result(text, {"job": view, "browser_result": res})


@mcp.tool(
    name="gemini_generate_image",
    title="Gerar imagens no Gemini (1 a 3 por pedido)",
    description=(
        "Cria o card inline no chat, abre (ou reutiliza) o navegador padrão do PC "
        "via CDP, aplica o modelo e nível de raciocínio (esforço) configurados pelo "
        "usuário, ativa 'Criar imagens', envia opcionalmente uma imagem de referência "
        "local e gera de 1 até 3 imagens por pedido respeitando o cooldown mínimo de 15s."
    ),
    meta=INLINE_META,
    structured_output=False,
)
async def gemini_generate_image(
    prompt: str,
    title: str = "",
    file_path: str = "",
    aspect_ratio: str = "1:1",
    count: int = 1,
    model: str = "",
    effort: str = "",
    use_image_tool: bool = True,
    wait_seconds: int = 45,
    browser: str = "",
    cdp_port: int = cdp_browser.DEFAULT_CDP_PORT,
) -> CallToolResult:
    try:
        req_count = int(count)
    except (TypeError, ValueError):
        req_count = 1
    if req_count < 1 or req_count > MAX_IMAGES_PER_PROMPT:
        msg = f"Quantidade inválida ({count}). Este plugin permite entre 1 e {MAX_IMAGES_PER_PROMPT} imagens por pedido."
        err_job = {
            "job_id": "",
            "media_type": "image",
            "title": title.strip() or _default_title(prompt, "image"),
            "prompt": prompt.strip(),
            "aspect_ratio": aspect_ratio.strip() or "1:1",
            "status": "error",
            "error_message": msg,
            "has_media": False,
        }
        return _tool_result(msg, {"job": err_job}, is_error=True)

    allowed, limit_msg, limit_info = _check_rate_limit("image", req_count)
    if not allowed:
        err_job = {
            "job_id": "",
            "media_type": "image",
            "title": title.strip() or _default_title(prompt, "image"),
            "prompt": prompt.strip(),
            "aspect_ratio": aspect_ratio.strip() or "1:1",
            "status": "error",
            "error_message": limit_msg,
            "has_media": False,
        }
        return _tool_result(limit_msg, {"job": err_job, "limits": limit_info}, is_error=True)

    if _GENERATION_LOCK.locked():
        msg = "Já existe outra geração em andamento no navegador. Aguarde ela finalizar."
        return _tool_result(msg, {"error": msg}, is_error=True)

    with _STORE_LOCK:
        prefs = _load_preferences_unlocked()
    effective_model = model.strip() or prefs.get("model", "")
    effective_effort = effort.strip() or prefs.get("effort", "")
    effective_browser = browser.strip() or prefs.get("browser", cdp_browser.DEFAULT_BROWSER)
    cooldown_secs = max(MIN_COOLDOWN_SECONDS, int(prefs.get("cooldown_seconds") or MIN_COOLDOWN_SECONDS))
    safe_wait = max(0, min(int(wait_seconds), 90))

    completed_views: list[dict[str, Any]] = []
    last_view: dict[str, Any] | None = None
    last_res: dict[str, Any] = {}
    stop_note = ""

    async with _GENERATION_LOCK:
        for idx in range(req_count):
            if idx > 0:
                # Enforce mandatory cooldown between images inside the same batch
                await asyncio.sleep(cooldown_secs)

            item_title = title.strip() or _default_title(prompt, "image")
            if req_count > 1:
                item_title = f"{item_title} ({idx + 1}/{req_count})"

            job = _create_job(
                prompt=prompt,
                media_type="image",
                title=item_title,
                aspect_ratio=aspect_ratio,
                stage_message="Conectando ao navegador...",
                reference_image=file_path,
            )
            job_id = job["job_id"]

            resolved_browser = effective_browser
            active_port = cdp_port
            try:
                launch_info = await asyncio.to_thread(cdp_browser.launch_browser, _DATA_DIR, effective_browser, cdp_port)
                resolved_browser = launch_info.get("browser") or effective_browser
                active_port = int(launch_info.get("cdp_port") or cdp_port)
                res = await cdp_browser.submit_gemini_prompt(
                    prompt=prompt.strip(),
                    file_path=file_path.strip(),
                    use_video_tool=use_image_tool,
                    media_type="image",
                    new_chat=True,
                    cdp_port=active_port,
                    data_dir=_DATA_DIR,
                    protected_urls=_active_generating_chat_urls(exclude_job_id=job_id),
                    model=effective_model,
                    effort=effective_effort,
                )
                if res.get("ok"):
                    _record_request("image")
            except Exception as exc:
                res = {"ok": False, "reason": "exception", "message": str(exc)}

            last_res = res
            browser_display = _browser_label(resolved_browser)
            msel = res.get("model_selection") or {}
            chat_url = res.get("chat_url") or ""
            baseline_srcs = res.get("baseline_srcs") or []
            active_port = int(res.get("cdp_port") or active_port)

            with _STORE_LOCK:
                jobs = _load_jobs_unlocked()
                job = jobs[job_id]
                job["browser_used"] = browser_display
                job["model_used"] = msel.get("model_applied") or effective_model or None
                job["effort_used"] = msel.get("effort_applied") or effective_effort or None
                job["cdp_port"] = active_port
                if chat_url:
                    job["chat_url"] = chat_url
                if baseline_srcs:
                    job["baseline_srcs"] = baseline_srcs

                if res.get("ok"):
                    job["status"] = "generating"
                    job["stage_message"] = f"Prompt enviado no Gemini ({browser_display}). Gerando imagem..."
                    notes_parts = []
                    if res.get("file_uploaded"):
                        notes_parts.append(f"Imagem de referência enviada pelo {browser_display}.")
                    if msel.get("warning"):
                        notes_parts.append(msel["warning"])
                    if notes_parts:
                        job["notes"] = " ".join(notes_parts)
                elif res.get("reason") == "waiting_login":
                    job["status"] = "waiting_login"
                    job["stage_message"] = res.get("message")
                else:
                    job["status"] = "error"
                    job["error_message"] = res.get("message", "Erro ao enviar prompt de imagem no Gemini.")
                    job["completed_at"] = _now_iso()
                job["updated_at"] = _now_iso()
                jobs[job_id] = job
                _save_jobs_unlocked(jobs)
                last_view = _public_job_view(job)

            if not res.get("ok"):
                stop_note = f"{res.get('reason')}: {res.get('message')}"
                break

            got_ready = False
            if safe_wait > 0:
                deadline = time.monotonic() + safe_wait
                await asyncio.sleep(3.5)
                consecutive_text_replies = 0
                while time.monotonic() < deadline:
                    poll = await cdp_browser.poll_or_download_gemini_image(
                        dest_dir=_images_dir(),
                        job_id=job_id,
                        cdp_port=active_port,
                        data_dir=_DATA_DIR,
                        chat_url=chat_url,
                        baseline_srcs=baseline_srcs,
                        protected_urls=_active_generating_chat_urls(exclude_job_id=job_id),
                    )
                    state = poll.get("state")
                    if state == "ready" and poll.get("image_path"):
                        done_res = complete_image_card(
                            job_id=job_id,
                            image_path=poll["image_path"],
                            notes=poll.get("message", f"Gerada no Gemini ({browser_display})."),
                            width=poll.get("width"),
                            height=poll.get("height"),
                        )
                        done_view = (done_res.structured_content or {}).get("job")
                        if done_view:
                            completed_views.append(done_view)
                            last_view = done_view
                        got_ready = True
                        break
                    if state == "error":
                        stop_note = poll.get("message", "Erro ao coletar imagem.")
                        break
                    if state == "text_reply" and poll.get("message") and "Nenhuma imagem encontrada" not in poll["message"]:
                        consecutive_text_replies += 1
                        if consecutive_text_replies >= 2:
                            with _STORE_LOCK:
                                jobs = _load_jobs_unlocked()
                                if job_id in jobs:
                                    jobs[job_id]["status"] = "error"
                                    jobs[job_id]["error_message"] = poll["message"]
                                    jobs[job_id]["updated_at"] = _now_iso()
                                    jobs[job_id]["completed_at"] = jobs[job_id]["updated_at"]
                                    _save_jobs_unlocked(jobs)
                                    last_view = _public_job_view(jobs[job_id])
                            stop_note = poll["message"]
                            break
                    else:
                        consecutive_text_replies = 0
                    await asyncio.sleep(2.5)

            if not got_ready and req_count > 1:
                break

    if completed_views:
        primary = completed_views[0]
        if len(completed_views) == 1 and req_count == 1:
            size_kb = (primary.get("file_size") or 0) / 1024
            return _tool_result(
                f"Imagem pronta no card inline (job_id: {primary['job_id']}, {size_kb:.0f} KB). Arquivo salvo em: {primary.get('media_path')}",
                {"job": primary},
            )
        summary_lines = [
            f"- {v['job_id']}: {v.get('media_path')} ({(v.get('file_size') or 0) // 1024} KB)"
            for v in completed_views
        ]
        extra = f"\nObservação: {stop_note}" if stop_note else ""
        return _tool_result(
            f"{len(completed_views)}/{req_count} imagens prontas no card inline:\n" + "\n".join(summary_lines) + extra,
            {"job": primary, "batch_jobs": completed_views},
        )

    if last_view and not last_res.get("ok"):
        return _tool_result(
            f"Job {last_view['job_id']} — {stop_note or last_res.get('message', '')}",
            {"job": last_view, "browser_result": last_res},
        )

    return _tool_result(
        f"Prompt de imagem enviado no Gemini (job_id: {(last_view or {}).get('job_id', '')}). "
        "Ainda está gerando — chame gemini_collect_image(job_id) em alguns segundos para baixar e exibir a imagem.",
        {"job": last_view, "browser_result": last_res},
    )


@mcp.tool(
    name="gemini_collect_video",
    title="Coletar vídeo pronto do Gemini",
    description=(
        "Verifica a aba aberta do Gemini no navegador. Se o vídeo terminou de "
        "renderizar, baixa o MP4 automaticamente e atualiza o card inline com o player."
    ),
    meta=INLINE_META,
    structured_output=False,
)
async def gemini_collect_video(
    job_id: str,
    cdp_port: int = cdp_browser.DEFAULT_CDP_PORT,
) -> CallToolResult:
    try:
        clean_id = _validate_job_id(job_id)
    except ValueError as exc:
        return _tool_result(str(exc), {"error": str(exc)}, is_error=True)

    with _STORE_LOCK:
        jobs = _load_jobs_unlocked()
        stored = jobs.get(clean_id) or {}
    chat_url = stored.get("chat_url") or ""
    baseline_srcs = stored.get("baseline_srcs") or []
    effective_port = int(stored.get("cdp_port") or cdp_port)

    dest = (_videos_dir() / f"{clean_id}.mp4").resolve()
    try:
        res = await cdp_browser.poll_or_download_gemini_video(
            dest_path=dest,
            cdp_port=effective_port,
            data_dir=_DATA_DIR,
            chat_url=chat_url,
            baseline_srcs=baseline_srcs,
            protected_urls=_active_generating_chat_urls(exclude_job_id=clean_id),
        )
    except Exception as exc:
        return _tool_result(f"Erro ao coletar vídeo: {exc}", {"error": str(exc)}, is_error=True)

    state = res.get("state")
    if state == "ready" and res.get("video_path"):
        return complete_video_card(
            job_id=clean_id,
            video_path=res["video_path"],
            notes=res.get("message", "Gerado no app do Gemini."),
        )

    with _STORE_LOCK:
        jobs = _load_jobs_unlocked()
        job = jobs.get(clean_id)
        if job:
            if state == "generating":
                job["status"] = "generating"
                job["stage_message"] = res.get("message", "Renderizando vídeo no Gemini...")
            elif state == "error":
                job["status"] = "error"
                job["error_message"] = res.get("message", "Erro ao coletar vídeo.")
                job["completed_at"] = _now_iso()
            job["updated_at"] = _now_iso()
            jobs[clean_id] = job
            _save_jobs_unlocked(jobs)
            view = _public_job_view(job)
        else:
            view = None

    return _tool_result(
        f"Status do job {clean_id} ({state}): {res.get('message', '')}",
        {"job": view, "poll_result": res},
    )


@mcp.tool(
    name="gemini_collect_image",
    title="Coletar imagem pronta do Gemini",
    description=(
        "Verifica a aba aberta do Gemini no navegador. Se a imagem terminou de "
        "gerar, baixa em resolução original e atualiza o card inline com o preview."
    ),
    meta=INLINE_META,
    structured_output=False,
)
async def gemini_collect_image(
    job_id: str,
    cdp_port: int = cdp_browser.DEFAULT_CDP_PORT,
) -> CallToolResult:
    try:
        clean_id = _validate_job_id(job_id)
    except ValueError as exc:
        return _tool_result(str(exc), {"error": str(exc)}, is_error=True)

    with _STORE_LOCK:
        jobs = _load_jobs_unlocked()
        stored = jobs.get(clean_id) or {}
    chat_url = stored.get("chat_url") or ""
    baseline_srcs = stored.get("baseline_srcs") or []
    effective_port = int(stored.get("cdp_port") or cdp_port)

    try:
        res = await cdp_browser.poll_or_download_gemini_image(
            dest_dir=_images_dir(),
            job_id=clean_id,
            cdp_port=effective_port,
            data_dir=_DATA_DIR,
            chat_url=chat_url,
            baseline_srcs=baseline_srcs,
            protected_urls=_active_generating_chat_urls(exclude_job_id=clean_id),
        )
    except Exception as exc:
        return _tool_result(f"Erro ao coletar imagem: {exc}", {"error": str(exc)}, is_error=True)

    state = res.get("state")
    if state == "ready" and res.get("image_path"):
        return complete_image_card(
            job_id=clean_id,
            image_path=res["image_path"],
            notes=res.get("message", "Gerada no app do Gemini."),
            width=res.get("width"),
            height=res.get("height"),
        )

    with _STORE_LOCK:
        jobs = _load_jobs_unlocked()
        job = jobs.get(clean_id)
        if job:
            if state == "generating":
                job["status"] = "generating"
                job["stage_message"] = res.get("message", "Gerando imagem no Gemini...")
            elif state == "error":
                job["status"] = "error"
                job["error_message"] = res.get("message", "Erro ao coletar imagem.")
                job["completed_at"] = _now_iso()
            job["updated_at"] = _now_iso()
            jobs[clean_id] = job
            _save_jobs_unlocked(jobs)
            view = _public_job_view(job)
        else:
            view = None

    return _tool_result(
        f"Status do job {clean_id} ({state}): {res.get('message', '')}",
        {"job": view, "poll_result": res},
    )


def main() -> None:
    global _DATA_DIR
    parser = argparse.ArgumentParser(description="Gemini Video & Image MCP App Server")
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("GEMINI_VIDEO_DATA_DIR", str(PLUGIN_ROOT / "data")),
        help="Directory for persisting jobs, videos, images, and browser profile.",
    )
    args = parser.parse_args()
    _DATA_DIR = Path(args.data_dir).expanduser()
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
