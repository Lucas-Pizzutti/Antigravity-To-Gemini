"""CDP automation helper for controlling the user's real Chromium browser on Windows.

Automatically detects the Windows default browser via the registry (when it is
Chromium-based: Opera, Opera GX, Chrome, Edge, Brave, Vivaldi, Arc), falling
back gracefully to installed Chromium browsers. Uses Playwright's
connect_over_cdp against a dedicated persistent profile and supports both video
("Crie vídeos") and image ("Criar imagens") workflows in gemini.google.com.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shlex
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from playwright.async_api import async_playwright

DEFAULT_CDP_PORT = int(os.environ.get("GEMINI_VIDEO_CDP_PORT", "9222"))
FALLBACK_CDP_PORTS = (9222, 9223, 9224, 9225, 9226)
DEFAULT_BROWSER = os.environ.get("GEMINI_VIDEO_BROWSER", "auto").strip().lower() or "auto"
GEMINI_APP_URL = "https://gemini.google.com/app"

BROWSER_CANDIDATES: dict[str, list[str]] = {
    "opera": [
        str(Path.home() / r"AppData\Local\Programs\Opera\opera.exe"),
        r"C:\Program Files\Opera\opera.exe",
    ],
    "opera_gx": [
        str(Path.home() / r"AppData\Local\Programs\Opera GX\opera.exe"),
        r"C:\Program Files\Opera GX\opera.exe",
    ],
    "chrome": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        str(Path.home() / r"AppData\Local\Google\Chrome\Application\chrome.exe"),
    ],
    "edge": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ],
    "brave": [
        r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
        str(Path.home() / r"AppData\Local\BraveSoftware\Brave-Browser\Application\brave.exe"),
    ],
    "vivaldi": [
        str(Path.home() / r"AppData\Local\Vivaldi\Application\vivaldi.exe"),
        r"C:\Program Files\Vivaldi\Application\vivaldi.exe",
    ],
}

CHROMIUM_EXE_MAP: dict[str, str] = {
    "opera.exe": "opera",
    "msedge.exe": "edge",
    "chrome.exe": "chrome",
    "brave.exe": "brave",
    "vivaldi.exe": "vivaldi",
    "arc.exe": "arc",
    "chromium.exe": "chromium",
}

TOOL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "video": ("crie vídeos", "criar vídeo", "create video", "create videos"),
    "image": ("criar imagens", "criar imagem", "create images", "create image"),
}

DESELECT_TOOL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "video": ("desmarcar a opção de criar vídeo", "deselect create video", "remove create video"),
    "image": ("desmarcar a opção de criar imagem", "desmarcar a opção de criar imagens", "deselect create image", "remove create image"),
}

MODEL_ALIASES: dict[str, tuple[str, ...]] = {
    "auto": ("auto",),
    "helio": ("hélio", "helio", "helium"),
    "neon": ("neon",),
    "carbon": ("carbon", "carbono"),
    "fast": ("fast", "rápido", "flash"),
    "thinking": ("thinking", "raciocínio"),
    "pro": ("pro",),
}

EFFORT_ALIASES: dict[str, tuple[str, ...]] = {
    "baixo": ("baixo", "low"),
    "medio": ("médio", "medio", "medium"),
    "alto": ("alto", "high"),
    "extra": ("extra", "máximo", "max"),
}


def _extract_exe_from_command(command: str) -> Path | None:
    if not command:
        return None
    cleaned = command.strip()
    if cleaned.startswith('"'):
        end = cleaned.find('"', 1)
        if end > 1:
            p = Path(cleaned[1:end])
            return p if p.is_file() else None
    try:
        parts = shlex.split(cleaned, posix=False)
        if parts:
            p = Path(parts[0].strip('"'))
            return p if p.is_file() else None
    except ValueError:
        pass
    return None


def detect_windows_default_browser() -> dict[str, Any] | None:
    """Reads the Windows default HTTPS browser from the registry."""
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
        ) as key:
            prog_id, _ = winreg.QueryValueEx(key, "ProgId")

        if not prog_id:
            return None

        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"{prog_id}\shell\open\command") as cmd_key:
            cmd, _ = winreg.QueryValueEx(cmd_key, "")

        exe = _extract_exe_from_command(str(cmd))
        if not exe:
            return None

        exe_lower = exe.name.lower()
        is_chromium = exe_lower in CHROMIUM_EXE_MAP
        family = CHROMIUM_EXE_MAP.get(exe_lower, exe.stem.lower())
        if family == "opera" and "opera gx" in str(exe).lower():
            family = "opera_gx"

        return {
            "prog_id": str(prog_id),
            "browser": family,
            "executable": str(exe),
            "is_chromium": is_chromium,
        }
    except Exception:
        return None


def list_installed_browsers() -> dict[str, str]:
    found: dict[str, str] = {}
    default_info = detect_windows_default_browser()
    if default_info and default_info.get("is_chromium") and default_info.get("executable"):
        found[default_info["browser"]] = default_info["executable"]

    for name, paths in BROWSER_CANDIDATES.items():
        if name in found:
            continue
        for raw_path in paths:
            p = Path(raw_path)
            if p.is_file():
                found[name] = str(p)
                break
    return found


def find_browser_executable(preferred: str = DEFAULT_BROWSER) -> tuple[str, Path, bool]:
    """Returns (browser_name, exe_path, used_system_default)."""
    pref = (preferred or DEFAULT_BROWSER).strip().lower()
    default_info = detect_windows_default_browser()

    if pref in ("", "auto", "default", "padrao", "padrão"):
        if default_info and default_info.get("is_chromium"):
            exe = Path(default_info["executable"])
            if exe.is_file():
                return default_info["browser"], exe, True
        order = ["opera", "opera_gx", "chrome", "edge", "brave", "vivaldi"]
    else:
        if default_info and default_info.get("is_chromium") and default_info.get("browser") == pref:
            exe = Path(default_info["executable"])
            if exe.is_file():
                return pref, exe, True
        order = [pref] + [k for k in ("opera", "opera_gx", "chrome", "edge", "brave", "vivaldi") if k != pref]

    for name in order:
        for raw_path in BROWSER_CANDIDATES.get(name, []):
            p = Path(raw_path)
            if p.is_file():
                return name, p, False

    raise FileNotFoundError(
        "Nenhum navegador Chromium (Opera, Chrome, Edge, Brave ou Vivaldi) foi encontrado no Windows."
    )


def _runtime_file(data_dir: Path) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "runtime.json"


def load_runtime_state(data_dir: Path) -> dict[str, Any]:
    path = _runtime_file(data_dir)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_runtime_state(data_dir: Path, state: dict[str, Any]) -> None:
    path = _runtime_file(data_dir)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _is_port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def get_cdp_version(cdp_port: int = DEFAULT_CDP_PORT, timeout: float = 1.5) -> dict[str, Any] | None:
    url = f"http://127.0.0.1:{cdp_port}/json/version"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return None


def resolve_active_cdp_port(data_dir: Path | None = None, preferred_port: int = DEFAULT_CDP_PORT) -> int:
    """Returns the port of an already-running CDP browser if found, else preferred_port."""
    candidates: list[int] = [preferred_port]
    if data_dir is not None:
        saved = load_runtime_state(data_dir).get("cdp_port")
        if isinstance(saved, int) and saved not in candidates:
            candidates.insert(0, saved)
    for p in FALLBACK_CDP_PORTS:
        if p not in candidates:
            candidates.append(p)
    for port in candidates:
        if get_cdp_version(port, timeout=0.8):
            return port
    return preferred_port


def _pick_free_cdp_port(preferred_port: int = DEFAULT_CDP_PORT) -> int:
    candidates = [preferred_port] + [p for p in FALLBACK_CDP_PORTS if p != preferred_port]
    for port in candidates:
        if not _is_port_open(port):
            return port
    return preferred_port


def launch_browser(
    data_dir: Path,
    browser: str = DEFAULT_BROWSER,
    cdp_port: int = DEFAULT_CDP_PORT,
    url: str = GEMINI_APP_URL,
) -> dict[str, Any]:
    active_port = resolve_active_cdp_port(data_dir=data_dir, preferred_port=cdp_port)
    existing = get_cdp_version(active_port)
    if existing:
        runtime = load_runtime_state(data_dir)
        return {
            "already_running": True,
            "browser": runtime.get("browser", "chromium"),
            "used_system_default": bool(runtime.get("used_system_default", False)),
            "cdp_port": active_port,
            "cdp_url": f"http://127.0.0.1:{active_port}",
            "browser_version": existing.get("Browser", ""),
            "message": f"Navegador já está ativo na porta CDP {active_port} ({existing.get('Browser', 'Chromium')}).",
        }

    browser_name, exe_path, used_default = find_browser_executable(browser)
    chosen_port = _pick_free_cdp_port(cdp_port)
    profile_dir = (data_dir / f"browser-profile-{browser_name}").resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)

    args = [
        str(exe_path),
        f"--remote-debugging-port={chosen_port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        url,
    ]

    if os.name == "nt":
        base_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        breakaway_flag = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        try:
            subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=base_flags | breakaway_flag,
                close_fds=True,
            )
        except OSError:
            subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=base_flags,
                close_fds=True,
            )
    else:
        subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )

    deadline = time.monotonic() + 20.0
    version_info: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        version_info = get_cdp_version(chosen_port, timeout=1.0)
        if version_info:
            break
        time.sleep(0.4)

    if not version_info:
        raise RuntimeError(
            f"{browser_name} foi iniciado, mas a porta CDP 127.0.0.1:{chosen_port} não respondeu em 20s. "
            "Verifique se o antivírus/firewall bloqueou a porta local ou tente informar outro navegador (ex.: browser='edge')."
        )

    save_runtime_state(
        data_dir,
        {
            "browser": browser_name,
            "executable": str(exe_path),
            "used_system_default": used_default,
            "profile_dir": str(profile_dir),
            "cdp_port": chosen_port,
        },
    )

    origin_note = " (navegador padrão do Windows)" if used_default else ""
    return {
        "already_running": False,
        "browser": browser_name,
        "used_system_default": used_default,
        "executable": str(exe_path),
        "profile_dir": str(profile_dir),
        "cdp_port": chosen_port,
        "cdp_url": f"http://127.0.0.1:{chosen_port}",
        "browser_version": version_info.get("Browser", ""),
        "message": f"{browser_name.capitalize()}{origin_note} aberto com perfil persistente na porta CDP {chosen_port}.",
    }


def _detect_image_ext_and_mime(data: bytes, content_type: str = "") -> tuple[str, str]:
    ct = (content_type or "").split(";")[0].strip().lower()
    if data.startswith(b"\x89PNG\r\n\x1a\n") or ct == "image/png":
        return ".png", "image/png"
    if data.startswith(b"\xff\xd8\xff") or ct in ("image/jpeg", "image/jpg"):
        return ".jpg", "image/jpeg"
    if (data[:4] == b"RIFF" and data[8:12] == b"WEBP") or ct == "image/webp":
        return ".webp", "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")) or ct == "image/gif":
        return ".gif", "image/gif"
    return ".png", "image/png"


def _looks_like_html_or_text(data: bytes) -> bool:
    head = data[:256].lstrip().lower()
    return head.startswith((b"<!doctype", b"<html", b"<head", b"<body", b"<?xml", b"{"))


def _is_valid_image_bytes(data: bytes) -> bool:
    if not data or len(data) < 256 or _looks_like_html_or_text(data):
        return False
    return (
        data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith(b"\xff\xd8\xff")
        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
        or data.startswith((b"GIF87a", b"GIF89a"))
    )


def _is_valid_video_bytes(data: bytes) -> bool:
    if not data or len(data) < 4096 or _looks_like_html_or_text(data):
        return False
    # MP4/MOV ftyp box or WebM/MKV EBML header
    return b"ftyp" in data[:32] or data.startswith(b"\x1a\x45\xdf\xa3")


async def _cleanup_extra_tabs(
    ctx: Any,
    keep_page: Any,
    protected_urls: set[str] | None = None,
) -> int:
    """Closes idle/old tabs in the dedicated browser window, keeping keep_page and active jobs."""
    protected = {u.rstrip("/") for u in (protected_urls or set()) if u}
    closed = 0
    for pg in list(ctx.pages):
        if pg is keep_page:
            continue
        url = (pg.url or "").rstrip("/")
        if url in protected or "accounts.google.com" in url:
            continue
        try:
            await pg.close()
            closed += 1
        except Exception:
            continue
    return closed


async def _find_or_open_gemini_page(
    browser_obj: Any,
    navigate_new_chat: bool = False,
    target_url: str = "",
    protected_urls: set[str] | None = None,
    cleanup_extras: bool = False,
) -> Any:
    contexts = browser_obj.contexts
    if not contexts:
        ctx = await browser_obj.new_context(accept_downloads=True)
    else:
        ctx = contexts[0]

    protected = {u.rstrip("/") for u in (protected_urls or set()) if u}
    gemini_page = None
    if target_url:
        for page in ctx.pages:
            if (page.url or "").rstrip("/") == target_url.rstrip("/"):
                gemini_page = page
                break

    if gemini_page is None:
        gemini_pages = [pg for pg in ctx.pages if "gemini.google.com" in (pg.url or "")]
        if gemini_pages:
            if not navigate_new_chat:
                chat_pages = [pg for pg in gemini_pages if "/app/" in (pg.url or "")]
                gemini_page = chat_pages[-1] if chat_pages else gemini_pages[-1]
            else:
                # Never overwrite a tab that belongs to another job still generating
                reusable_gemini = [pg for pg in gemini_pages if (pg.url or "").rstrip("/") not in protected]
                if reusable_gemini:
                    gemini_page = reusable_gemini[0]

    if gemini_page is None:
        reusable = [
            pg
            for pg in ctx.pages
            if (pg.url or "") in ("about:blank", "edge://newtab/", "chrome://newtab/", "opera://startpage/")
        ]
        gemini_page = reusable[0] if reusable else await ctx.new_page()
        dest = target_url or GEMINI_APP_URL
        await gemini_page.goto(dest, wait_until="domcontentloaded", timeout=30000)
    elif target_url and (gemini_page.url or "").rstrip("/") != target_url.rstrip("/"):
        await gemini_page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
    elif navigate_new_chat:
        await gemini_page.goto(GEMINI_APP_URL, wait_until="domcontentloaded", timeout=30000)

    if cleanup_extras:
        await _cleanup_extra_tabs(ctx, keep_page=gemini_page, protected_urls=protected)

    try:
        await gemini_page.bring_to_front()
    except Exception:
        pass
    await asyncio.sleep(1.0)
    return gemini_page


async def _wait_for_gemini_ready(page: Any, timeout: float = 12.0) -> dict[str, Any]:
    """Waits until either the composer or a sign-in prompt is visible."""
    deadline = time.monotonic() + timeout
    last_state: dict[str, Any] = {"signed_in": False, "url": page.url or ""}
    while time.monotonic() < deadline:
        last_state = await _inspect_gemini_state(page)
        if last_state.get("signed_in") or last_state.get("has_sign_in_button") or "accounts.google.com" in (last_state.get("url") or ""):
            return last_state
        await asyncio.sleep(0.6)
    return last_state


async def _inspect_gemini_state(page: Any) -> dict[str, Any]:
    url = page.url or ""
    if "accounts.google.com" in url:
        return {"signed_in": False, "url": url, "has_sign_in_button": True, "reason": "Página de login do Google aberta."}

    info = await page.evaluate(
        """() => {
            const signInBtn = Array.from(document.querySelectorAll('a, button')).find((el) => {
                const t = (el.innerText || el.getAttribute('aria-label') || '').trim().toLowerCase();
                return t === 'fazer login' || t === 'sign in';
            });
            const composer = document.querySelector(
                'div[role="textbox"][contenteditable="true"], rich-textarea div[contenteditable="true"], [contenteditable="true"][aria-label]'
            );
            return {
                hasSignInButton: Boolean(signInBtn),
                hasComposer: Boolean(composer),
                title: document.title || '',
            };
        }"""
    )
    signed_in = bool(info.get("hasComposer")) and not bool(info.get("hasSignInButton"))
    return {
        "signed_in": signed_in,
        "url": url,
        "title": info.get("title", ""),
        "has_composer": bool(info.get("hasComposer")),
        "has_sign_in_button": bool(info.get("hasSignInButton")),
    }


async def _is_media_tool_already_active(page: Any, media_type: str) -> bool:
    keywords = DESELECT_TOOL_KEYWORDS.get(media_type, ())
    if not keywords:
        return False
    return bool(
        await page.evaluate(
            """(kws) => {
                return Array.from(document.querySelectorAll('button')).some((el) => {
                    if (el.offsetParent === null) return false;
                    const aria = (el.getAttribute('aria-label') || '').toLowerCase();
                    return kws.some((k) => aria.includes(k));
                });
            }""",
            list(keywords),
        )
    )


async def _open_plus_menu(page: Any) -> bool:
    selectors = [
        'button[aria-label*="Abrir o menu de entrada" i]',
        'button[aria-label*="Open input menu" i]',
        'button[aria-label*="Adicionar arquivos" i]',
        'button[aria-label*="Upload" i]',
        'button[aria-label*="Adicionar" i]',
        'uploader button',
        '.input-area-container button[mat-icon-button]',
    ]
    for sel in selectors:
        loc = page.locator(sel)
        count = await loc.count()
        for i in range(min(count, 4)):
            btn = loc.nth(i)
            try:
                if await btn.is_visible():
                    await btn.click(timeout=3000)
                    await asyncio.sleep(0.5)
                    menu_visible = await page.locator('[role="menu"], .mat-mdc-menu-panel').first.is_visible()
                    if menu_visible:
                        return True
            except Exception:
                continue
    return False


async def _check_media_tools_in_menu(page: Any) -> dict[str, dict[str, Any]]:
    opened = await _open_plus_menu(page)
    if not opened:
        empty = {"menu_opened": False, "available": False, "found": False, "disabled": False, "label": ""}
        return {"video_tool": dict(empty), "image_tool": dict(empty)}

    result = await page.evaluate(
        """(toolKeywords) => {
            const items = Array.from(document.querySelectorAll('[role="menuitem"], [role="menuitemcheckbox"], button, .mat-mdc-menu-item'));
            const findTool = (keywords) => {
                for (const el of items) {
                    const txt = (el.innerText || '').trim();
                    const low = txt.toLowerCase();
                    if (keywords.some((k) => low.includes(k))) {
                        const disabled = el.disabled || el.getAttribute('aria-disabled') === 'true' || el.classList.contains('mat-mdc-menu-item-disabled');
                        return { found: true, disabled: Boolean(disabled), label: txt.replace(/\\s+/g, ' ') };
                    }
                }
                return { found: false, disabled: false, label: '' };
            };
            return {
                video: findTool(toolKeywords.video),
                image: findTool(toolKeywords.image),
            };
        }""",
        {k: list(v) for k, v in TOOL_KEYWORDS.items()},
    )
    try:
        await page.keyboard.press("Escape")
    except Exception:
        pass

    def _fmt(entry: dict[str, Any]) -> dict[str, Any]:
        return {
            "menu_opened": True,
            "available": bool(entry.get("found")) and not bool(entry.get("disabled")),
            "found": bool(entry.get("found")),
            "disabled": bool(entry.get("disabled")),
            "label": entry.get("label", ""),
        }

    return {
        "video_tool": _fmt(result.get("video") or {}),
        "image_tool": _fmt(result.get("image") or {}),
    }


async def inspect_browser_status(
    cdp_port: int = DEFAULT_CDP_PORT,
    data_dir: Path | None = None,
    protected_urls: set[str] | None = None,
) -> dict[str, Any]:
    default_sys = detect_windows_default_browser()
    active_port = resolve_active_cdp_port(data_dir=data_dir, preferred_port=cdp_port)
    version = get_cdp_version(active_port)
    if not version:
        return {
            "connected": False,
            "cdp_port": active_port,
            "system_default_browser": default_sys,
            "installed_browsers": list_installed_browsers(),
            "message": f"Nenhum navegador com CDP ativo em 127.0.0.1:{active_port}. Use launch_gemini_browser.",
        }

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{active_port}")
        try:
            page = await _find_or_open_gemini_page(
                browser,
                navigate_new_chat=False,
                protected_urls=protected_urls,
                cleanup_extras=True,
            )
            state = await _wait_for_gemini_ready(page, timeout=8.0)
            tools_info = await _check_media_tools_in_menu(page) if state.get("signed_in") else {}
            tabs = [pg.url for ctx in browser.contexts for pg in ctx.pages]
            return {
                "connected": True,
                "cdp_port": active_port,
                "browser_version": version.get("Browser", ""),
                "system_default_browser": default_sys,
                "tabs_count": len(tabs),
                "gemini": state,
                "video_tool": tools_info.get("video_tool"),
                "image_tool": tools_info.get("image_tool"),
            }
        finally:
            await browser.close()


def _normalize_alias(raw: str, alias_map: dict[str, tuple[str, ...]]) -> tuple[str, tuple[str, ...]]:
    cleaned = (raw or "").strip().lower()
    if not cleaned or cleaned in ("current", "atual", "default", "padrao", "padrão"):
        return "", ()
    for canonical, variants in alias_map.items():
        if cleaned == canonical or cleaned in variants:
            return canonical, variants
    return cleaned, (cleaned,)


async def _open_model_menu(page: Any) -> Any | None:
    btn = page.locator(
        'button[aria-label*="Modelo selecionado" i], button[aria-label*="Selected model" i]'
    ).first
    if await btn.count() == 0 or not await btn.is_visible():
        return None
    await btn.click(timeout=5000)
    await asyncio.sleep(0.5)
    return btn


async def _select_model_and_effort(
    page: Any,
    model: str = "",
    effort: str = "",
) -> dict[str, Any]:
    """Selects the user-chosen Gemini model and thinking effort in the composer dropdown."""
    m_canon, m_terms = _normalize_alias(model, MODEL_ALIASES)
    e_canon, e_terms = _normalize_alias(effort, EFFORT_ALIASES)
    result: dict[str, Any] = {
        "model_requested": m_canon or None,
        "effort_requested": e_canon or None,
        "model_applied": None,
        "effort_applied": None,
        "warning": None,
    }
    if not m_terms and not e_terms:
        return result

    # 1. Select model if requested
    if m_terms:
        btn = await _open_model_menu(page)
        if btn is None:
            result["warning"] = "Seletor de modelo não encontrado nesta tela do Gemini."
            return result

        items = page.locator('[role="menu"] [role="menuitemradio"], [role="menu"] [role="menuitem"]')
        count = await items.count()
        matched = False
        for i in range(count):
            item = items.nth(i)
            try:
                if not await item.is_visible():
                    continue
                txt = (await item.inner_text() or "").strip()
            except Exception:
                continue
            low = txt.lower()
            if "nível de raciocínio" in low or "thinking level" in low:
                continue
            if any(term in low for term in m_terms):
                if "lock" in low and (await item.get_attribute("role")) != "menuitemradio":
                    result["warning"] = f"O modelo '{model}' está bloqueado no seu plano atual do Gemini."
                    matched = True
                    break
                if (await item.get_attribute("aria-checked")) != "true":
                    await item.click(timeout=5000)
                    await asyncio.sleep(0.5)
                result["model_applied"] = m_canon
                matched = True
                break
        try:
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.25)
        except Exception:
            pass
        if not matched:
            result["warning"] = f"Modelo '{model}' não encontrado no menu do Gemini."

    # 2. Select thinking effort if requested
    if e_terms:
        btn = await _open_model_menu(page)
        if btn is None:
            return result
        effort_trigger = page.locator('[role="menu"] [role="menuitem"]').filter(has_text="Nível de raciocínio").first
        if await effort_trigger.count() == 0:
            effort_trigger = page.locator('[role="menu"] [role="menuitem"]').filter(has_text="Thinking level").first
        if await effort_trigger.count() > 0 and await effort_trigger.is_visible():
            await effort_trigger.click(timeout=5000)
            await asyncio.sleep(0.5)
            radios = page.locator('[role="menu"] [role="menuitemradio"]')
            rcount = await radios.count()
            for i in range(rcount):
                r_item = radios.nth(i)
                try:
                    if not await r_item.is_visible():
                        continue
                    r_txt = (await r_item.inner_text() or "").strip()
                except Exception:
                    continue
                r_low = r_txt.lower()
                if any(term in r_low for term in e_terms):
                    if (await r_item.get_attribute("aria-checked")) != "true":
                        await r_item.click(timeout=5000)
                        await asyncio.sleep(0.4)
                    result["effort_applied"] = e_canon
                    break
        try:
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.2)
            await page.keyboard.press("Escape")
        except Exception:
            pass

    return result


async def _find_and_click_tool_item(page: Any, keywords: tuple[str, ...]) -> dict[str, Any] | None:
    items = page.locator('[role="menuitem"], [role="menuitemcheckbox"], .mat-mdc-menu-item')
    count = await items.count()
    for i in range(count):
        target = items.nth(i)
        try:
            if not await target.is_visible():
                continue
            raw_txt = (await target.inner_text()).strip()
        except Exception:
            continue
        low = raw_txt.lower()
        if any(k in low for k in keywords):
            label_text = " · ".join(line.strip() for line in raw_txt.splitlines() if line.strip())
            try:
                tag_disabled = await target.evaluate(
                    "el => Boolean(el.disabled) || el.getAttribute('aria-disabled') === 'true'"
                )
            except Exception:
                tag_disabled = False
            is_disabled = (
                bool(tag_disabled)
                or "limite" in low
                or "limit" in low
            )
            if is_disabled:
                await page.keyboard.press("Escape")
                return {"selected": False, "quota_limit": True, "label": label_text}
            await target.click(timeout=5000)
            await asyncio.sleep(0.7)
            return {"selected": True, "quota_limit": False, "label": label_text}
    return None


async def _open_more_tools_submenu(page: Any) -> bool:
    more_kws = ("mais ferramentas", "more tools")
    items = page.locator('[role="menuitem"], [role="menuitemcheckbox"], .mat-mdc-menu-item, button')
    count = await items.count()
    for i in range(count):
        el = items.nth(i)
        try:
            if not await el.is_visible():
                continue
            raw_txt = (await el.inner_text()).strip().lower()
        except Exception:
            continue
        if any(k in raw_txt for k in more_kws):
            try:
                await el.hover(timeout=3000)
                await asyncio.sleep(0.45)
                return True
            except Exception:
                try:
                    await el.click(timeout=3000)
                    await asyncio.sleep(0.45)
                    return True
                except Exception:
                    continue
    return False


async def _select_media_tool(page: Any, media_type: str) -> dict[str, Any]:
    if await _is_media_tool_already_active(page, media_type):
        return {"selected": True, "quota_limit": False, "label": "já ativo"}

    keywords = TOOL_KEYWORDS.get(media_type, TOOL_KEYWORDS["video"])
    opened = await _open_plus_menu(page)
    if not opened:
        # Try direct visible sidebar/pill button for "Imagens" if media_type == "image"
        if media_type == "image":
            pill = page.locator('a, button').filter(has_text="Imagens").first
            if await pill.count() > 0 and await pill.is_visible():
                try:
                    await pill.click(timeout=3000)
                    await asyncio.sleep(0.6)
                    return {"selected": True, "quota_limit": False, "label": "Imagens"}
                except Exception:
                    pass
        return {"selected": False, "quota_limit": False, "label": ""}

    # 1. Look at top-level '+' menu items
    hit = await _find_and_click_tool_item(page, keywords)
    if hit is not None:
        return hit

    # 2. Newer Gemini UI nests "Crie vídeos" under "Mais ferramentas" / "More tools"
    if await _open_more_tools_submenu(page):
        hit = await _find_and_click_tool_item(page, keywords)
        if hit is not None:
            return hit

    await page.keyboard.press("Escape")
    return {"selected": False, "quota_limit": False, "label": ""}


async def _upload_file_to_composer(page: Any, upload_file: Path, media_type: str) -> bool:
    # 1. If in image mode, check direct "Enviar uma foto" button first
    if media_type == "image":
        photo_btn = page.locator('button[aria-label*="Enviar uma foto" i], button[aria-label*="Upload a photo" i]').first
        if await photo_btn.count() > 0 and await photo_btn.is_visible():
            try:
                async with page.expect_file_chooser(timeout=6000) as fc_info:
                    await photo_btn.click(timeout=4000)
                fc = await fc_info.value
                await fc.set_files(str(upload_file))
                return True
            except Exception:
                pass

    # 2. Try "+" menu -> "Enviar arquivos" / "Upload files"
    opened = await _open_plus_menu(page)
    if opened:
        upload_btn = page.locator('[role="menuitem"], button, .mat-mdc-menu-item').filter(has_text="Enviar arquivos")
        if await upload_btn.count() == 0:
            upload_btn = page.locator('[role="menuitem"], button, .mat-mdc-menu-item').filter(has_text="Upload files")
        if await upload_btn.count() > 0:
            try:
                async with page.expect_file_chooser(timeout=8000) as fc_info:
                    await upload_btn.first.click(timeout=5000)
                fc = await fc_info.value
                await fc.set_files(str(upload_file))
                return True
            except Exception:
                pass
        else:
            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass

    # 3. Direct hidden input[type="file"] fallback
    file_input = page.locator('input[type="file"]').first
    if await file_input.count() > 0:
        try:
            await file_input.set_input_files(str(upload_file))
            return True
        except Exception:
            pass
    return False


async def _wait_for_upload_ready(page: Any, file_size: int) -> None:
    # Wait dynamically: larger files (e.g. MP4) need more time for upload + processing
    min_wait = 2.0 if file_size < 1_000_000 else 4.0
    max_wait = 10.0 if file_size < 2_000_000 else 18.0
    await asyncio.sleep(min_wait)
    deadline = time.monotonic() + (max_wait - min_wait)
    while time.monotonic() < deadline:
        uploading = await page.evaluate(
            """() => {
                const spinners = document.querySelectorAll('[role="progressbar"], mat-progress-spinner, .uploading');
                return Array.from(spinners).some((el) => el.offsetParent !== null);
            }"""
        )
        if not uploading:
            break
        await asyncio.sleep(0.6)


async def _collect_current_media_srcs(page: Any) -> list[str]:
    return await page.evaluate(
        """() => {
            const srcs = [];
            for (const img of document.querySelectorAll('img')) {
                const s = img.currentSrc || img.src || '';
                if (s && s.includes('lh3.google.com/gg-dl/')) srcs.push(s);
            }
            for (const v of document.querySelectorAll('video')) {
                const s = v.currentSrc || v.src || '';
                if (s) srcs.push(s);
            }
            return srcs;
        }"""
    )


async def _type_prompt(page: Any, prompt: str) -> Any:
    composer = page.locator(
        'div[role="textbox"][contenteditable="true"], rich-textarea div[contenteditable="true"], [contenteditable="true"][aria-label]'
    ).first
    await composer.wait_for(state="visible", timeout=12000)
    await composer.click(timeout=5000)
    try:
        await composer.fill(prompt)
    except Exception:
        pass

    current_txt = ((await composer.inner_text()) or "").strip()
    if not current_txt:
        await composer.click(timeout=5000)
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Backspace")
        await page.keyboard.insert_text(prompt)
    return composer


async def _click_submit(page: Any, composer: Any, initial_url: str) -> bool:
    send_selectors = [
        'button[aria-label="Enviar mensagem" i]',
        'button[aria-label="Send message" i]',
        'button[aria-label*="Enviar mensagem" i]',
        'button[aria-label*="Send message" i]',
        'button.send-button',
        'button:has-text("arrow_upward")',
    ]

    clicked = False
    for sel in send_selectors:
        loc = page.locator(sel)
        count = await loc.count()
        for i in range(count):
            btn = loc.nth(i)
            try:
                if await btn.is_visible() and not await btn.is_disabled():
                    aria = (await btn.get_attribute("aria-label") or "").lower()
                    if "foto" in aria or "photo" in aria or "arquivo" in aria or "file" in aria:
                        continue
                    await btn.click(timeout=5000)
                    clicked = True
                    break
            except Exception:
                continue
        if clicked:
            break

    if not clicked:
        await composer.press("Enter")

    # Verify submission actually triggered (URL changed, composer cleared, or stop button visible)
    for _ in range(10):
        await asyncio.sleep(0.5)
        try:
            comp_text = ((await composer.inner_text()) or "").strip()
        except Exception:
            comp_text = ""
        stop_vis = await page.locator(
            'button[aria-label*="Parar" i], button[aria-label*="Stop" i], button[aria-label*="Interromper" i]'
        ).count()
        if page.url != initial_url or not comp_text or stop_vis > 0:
            return True

    # One clean retry with Enter if still sitting in the composer
    try:
        await composer.focus()
        await composer.press("Enter")
        await asyncio.sleep(1.2)
    except Exception:
        pass
    return True


async def submit_gemini_prompt(
    prompt: str,
    file_path: str = "",
    use_video_tool: bool = True,
    media_type: str = "video",
    new_chat: bool = True,
    cdp_port: int = DEFAULT_CDP_PORT,
    data_dir: Path | None = None,
    protected_urls: set[str] | None = None,
    model: str = "",
    effort: str = "",
) -> dict[str, Any]:
    active_port = resolve_active_cdp_port(data_dir=data_dir, preferred_port=cdp_port)
    version = get_cdp_version(active_port)
    if not version:
        return {
            "ok": False,
            "reason": "browser_not_running",
            "message": f"Navegador CDP não está rodando na porta {active_port}. Chame launch_gemini_browser primeiro.",
        }

    upload_file: Path | None = None
    if file_path.strip():
        upload_file = Path(file_path).expanduser().resolve()
        if not upload_file.is_file():
            return {
                "ok": False,
                "reason": "file_not_found",
                "message": f"Arquivo de referência não encontrado: {file_path}",
            }

    norm_media = "image" if (media_type or "").strip().lower() == "image" else "video"

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{active_port}")
        try:
            page = await _find_or_open_gemini_page(
                browser,
                navigate_new_chat=new_chat,
                protected_urls=protected_urls,
                cleanup_extras=True,
            )
            state = await _wait_for_gemini_ready(page, timeout=12.0)
            if not state.get("signed_in"):
                return {
                    "ok": False,
                    "reason": "waiting_login",
                    "url": state.get("url", ""),
                    "cdp_port": active_port,
                    "message": "Faça login na sua conta Google na janela aberta do navegador e tente novamente.",
                }

            baseline_srcs = await _collect_current_media_srcs(page)

            # 1. Select video or image generation tool if requested
            tool_selected = False
            if use_video_tool:
                sel_res = await _select_media_tool(page, norm_media)
                if sel_res.get("quota_limit"):
                    tool_name = "criação de imagem" if norm_media == "image" else "criação de vídeo"
                    return {
                        "ok": False,
                        "reason": "quota_limit",
                        "cdp_port": active_port,
                        "message": f"A ferramenta de {tool_name} está temporariamente indisponível na sua conta: {sel_res.get('label')}",
                    }
                tool_selected = bool(sel_res.get("selected"))

            # 1b. Apply user-selected model & thinking effort if configured
            model_res = await _select_model_and_effort(page, model=model, effort=effort)

            # 2. Upload local file if provided
            file_uploaded = False
            if upload_file is not None:
                file_uploaded = await _upload_file_to_composer(page, upload_file, norm_media)
                if not file_uploaded:
                    return {
                        "ok": False,
                        "reason": "upload_failed",
                        "cdp_port": active_port,
                        "message": "Não foi possível anexar o arquivo no compositor do Gemini.",
                    }
                await _wait_for_upload_ready(page, upload_file.stat().st_size)

            # 3. Type prompt and submit reliably
            initial_url = page.url
            composer = await _type_prompt(page, prompt)
            await asyncio.sleep(0.3)
            await _click_submit(page, composer, initial_url)

            # Wait briefly for chat URL to transition from /app to /app/<id>
            for _ in range(8):
                if "/app/" in (page.url or ""):
                    break
                await asyncio.sleep(0.4)

            kind_label = "imagem" if norm_media == "image" else "vídeo"
            return {
                "ok": True,
                "url": page.url,
                "chat_url": page.url if "/app/" in (page.url or "") else "",
                "baseline_srcs": baseline_srcs,
                "cdp_port": active_port,
                "media_type": norm_media,
                "tool_selected": tool_selected,
                "video_tool_selected": tool_selected if norm_media == "video" else False,
                "image_tool_selected": tool_selected if norm_media == "image" else False,
                "file_uploaded": file_uploaded,
                "model_selection": model_res,
                "message": f"Prompt enviado no app do Gemini. Aguarde a geração da {kind_label}.",
            }
        finally:
            await browser.close()


async def poll_or_download_gemini_video(
    dest_path: Path,
    cdp_port: int = DEFAULT_CDP_PORT,
    data_dir: Path | None = None,
    chat_url: str = "",
    baseline_srcs: list[str] | None = None,
    protected_urls: set[str] | None = None,
) -> dict[str, Any]:
    active_port = resolve_active_cdp_port(data_dir=data_dir, preferred_port=cdp_port)
    version = get_cdp_version(active_port)
    if not version:
        return {
            "state": "error",
            "message": f"Navegador CDP não está ativo na porta {active_port}.",
        }

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    ignore = set(baseline_srcs or [])

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{active_port}")
        try:
            page = await _find_or_open_gemini_page(
                browser,
                navigate_new_chat=False,
                target_url=chat_url,
                protected_urls=protected_urls,
                cleanup_extras=True,
            )

            status = await page.evaluate(
                """(ignoredSrcs) => {
                    const ignoreSet = new Set(ignoredSrcs || []);
                    const videos = Array.from(document.querySelectorAll('video')).filter((v) => {
                        const rect = v.getBoundingClientRect();
                        const src = v.currentSrc || v.src || (v.querySelector('source')?.src || '');
                        return rect.width > 80 && rect.height > 60 && src && !ignoreSet.has(src);
                    });
                    const stopBtn = document.querySelector('button[aria-label*="Parar" i], button[aria-label*="Stop" i], button[aria-label*="Interromper" i]');
                    const responses = Array.from(document.querySelectorAll('model-response, .model-response-text, message-content'));
                    const lastText = responses.length ? (responses[responses.length - 1].innerText || '').trim() : '';
                    return {
                        videoCount: videos.length,
                        lastVideoSrc: videos.length ? (videos[videos.length - 1].currentSrc || videos[videos.length - 1].src || videos[videos.length - 1].querySelector('source')?.src || '') : '',
                        isGenerating: Boolean(stopBtn),
                        lastText: lastText.slice(0, 1200),
                        url: location.href,
                    };
                }""",
                list(ignore),
            )

            if status.get("videoCount", 0) > 0:
                video_src = status.get("lastVideoSrc", "")
                if video_src and video_src.startswith(("http://", "https://")):
                    try:
                        resp = await page.context.request.get(video_src, timeout=30000)
                        if resp.ok:
                            raw = await resp.body()
                            if _is_valid_video_bytes(raw):
                                dest_path.write_bytes(raw)
                                return {
                                    "state": "ready",
                                    "video_path": str(dest_path),
                                    "file_size": len(raw),
                                    "message": "Vídeo baixado do app do Gemini.",
                                }
                    except Exception:
                        pass

                dl_buttons = page.locator(
                    'button[aria-label*="Fazer o download" i], button[aria-label*="Download" i], button[aria-label*="Baixar vídeo" i]'
                )
                count = await dl_buttons.count()
                for idx in range(count - 1, -1, -1):
                    btn = dl_buttons.nth(idx)
                    try:
                        if await btn.is_visible():
                            txt = ((await btn.inner_text()) or "").lower()
                            if "baixar app" in txt or "download app" in txt:
                                continue
                            async with page.expect_download(timeout=20000) as dl_info:
                                await btn.click(timeout=5000)
                            dl = await dl_info.value
                            await dl.save_as(str(dest_path))
                            if dest_path.is_file() and _is_valid_video_bytes(dest_path.read_bytes()[:64]):
                                return {
                                    "state": "ready",
                                    "video_path": str(dest_path),
                                    "file_size": dest_path.stat().st_size,
                                    "message": "Vídeo baixado do app do Gemini.",
                                }
                    except Exception:
                        continue

                if video_src:
                    b64_data = await page.evaluate(
                        """async (src) => {
                            try {
                                const res = await fetch(src);
                                if (!res.ok) return '';
                                const buf = await res.arrayBuffer();
                                const bytes = new Uint8Array(buf);
                                let bin = '';
                                const step = 0x8000;
                                for (let i = 0; i < bytes.length; i += step) {
                                    bin += String.fromCharCode(...bytes.subarray(i, i + step));
                                }
                                return btoa(bin);
                            } catch { return ''; }
                        }""",
                        video_src,
                    )
                    if b64_data:
                        raw = base64.b64decode(b64_data)
                        if _is_valid_video_bytes(raw):
                            dest_path.write_bytes(raw)
                            return {
                                "state": "ready",
                                "video_path": str(dest_path),
                                "file_size": len(raw),
                                "message": "Vídeo capturado do player do Gemini.",
                            }

            if status.get("isGenerating"):
                return {
                    "state": "generating",
                    "message": "O Gemini ainda está renderizando o vídeo...",
                    "last_text": status.get("lastText", ""),
                }

            return {
                "state": "text_reply",
                "message": status.get("lastText") or "Nenhum vídeo encontrado na resposta atual do Gemini.",
                "url": status.get("url", ""),
            }
        finally:
            await browser.close()


def _read_image_dimensions(data: bytes) -> tuple[int | None, int | None]:
    """Reads (width, height) from PNG, JPEG, or WebP headers without external deps."""
    import struct

    try:
        # PNG
        if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
            w, h = struct.unpack(">II", data[16:24])
            return int(w), int(h)
        # JPEG
        if data[:2] == b"\xff\xd8":
            i = 2
            n = len(data)
            while i < n - 9:
                while i < n and data[i] == 0xFF:
                    i += 1
                if i >= n:
                    break
                marker = data[i]
                i += 1
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                    return int(w), int(h)
                if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                    continue
                if i + 2 > n:
                    break
                seg_len = struct.unpack(">H", data[i : i + 2])[0]
                i += seg_len
        # WebP
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
            fmt = data[12:16]
            if fmt == b"VP8X" and len(data) >= 30:
                w = 1 + int.from_bytes(data[24:27], "little")
                h = 1 + int.from_bytes(data[27:30], "little")
                return w, h
            if fmt == b"VP8 " and len(data) >= 30:
                w, h = struct.unpack("<HH", data[26:30])
                return w & 0x3FFF, h & 0x3FFF
            if fmt == b"VP8L" and len(data) >= 25:
                bits = int.from_bytes(data[21:25], "little")
                w = (bits & 0x3FFF) + 1
                h = ((bits >> 14) & 0x3FFF) + 1
                return w, h
    except Exception:
        pass
    return None, None


def _finalize_downloaded_image(
    dest_dir: Path,
    job_id: str,
    dest: Path,
    raw_data: bytes,
    status: dict[str, Any],
    message: str,
) -> dict[str, Any]:
    det_ext, mime = _detect_image_ext_and_mime(raw_data[:16])
    if dest.suffix.lower() != det_ext:
        fixed = (dest_dir / f"{job_id}{det_ext}").resolve()
        dest.replace(fixed)
        dest = fixed
    w, h = _read_image_dimensions(raw_data)
    return {
        "state": "ready",
        "image_path": str(dest),
        "file_size": dest.stat().st_size,
        "mime_type": mime,
        "width": w or status.get("width") or None,
        "height": h or status.get("height") or None,
        "message": message,
    }


async def poll_or_download_gemini_image(
    dest_dir: Path,
    job_id: str,
    cdp_port: int = DEFAULT_CDP_PORT,
    data_dir: Path | None = None,
    chat_url: str = "",
    baseline_srcs: list[str] | None = None,
    protected_urls: set[str] | None = None,
) -> dict[str, Any]:
    active_port = resolve_active_cdp_port(data_dir=data_dir, preferred_port=cdp_port)
    version = get_cdp_version(active_port)
    if not version:
        return {
            "state": "error",
            "message": f"Navegador CDP não está ativo na porta {active_port}.",
        }

    dest_dir.mkdir(parents=True, exist_ok=True)
    ignore = set(baseline_srcs or [])

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{active_port}")
        try:
            page = await _find_or_open_gemini_page(
                browser,
                navigate_new_chat=False,
                target_url=chat_url,
                protected_urls=protected_urls,
                cleanup_extras=True,
            )

            status = await page.evaluate(
                """(ignoredSrcs) => {
                    const ignoreSet = new Set(ignoredSrcs || []);
                    const responses = Array.from(document.querySelectorAll('model-response'));
                    const scope = responses.length ? responses[responses.length - 1] : document;
                    const imgs = Array.from(scope.querySelectorAll('img')).filter((img) => {
                        const src = img.currentSrc || img.src || '';
                        if (!src || ignoreSet.has(src)) return false;
                        if (
                            src.startsWith('data:image/svg') ||
                            src.includes('/a/') ||
                            src.includes('/ogw/') ||
                            src.includes('gstatic.com') ||
                            src.includes('media_gen_templates')
                        ) {
                            return false;
                        }
                        if (img.closest('nav, aside')) return false;
                        const rect = img.getBoundingClientRect();
                        const w = Math.max(img.naturalWidth || 0, rect.width || 0);
                        const h = Math.max(img.naturalHeight || 0, rect.height || 0);
                        return img.complete && w >= 200 && h >= 200;
                    });
                    const lastImg = imgs.length ? imgs[imgs.length - 1] : null;
                    const stopBtn = document.querySelector('button[aria-label*="Parar" i], button[aria-label*="Stop" i], button[aria-label*="Interromper" i]');
                    const lastText = responses.length ? (responses[responses.length - 1].innerText || '').trim() : '';
                    return {
                        imageCount: imgs.length,
                        lastImageSrc: lastImg ? (lastImg.currentSrc || lastImg.src || '') : '',
                        width: lastImg ? (lastImg.naturalWidth || Math.round(lastImg.getBoundingClientRect().width)) : 0,
                        height: lastImg ? (lastImg.naturalHeight || Math.round(lastImg.getBoundingClientRect().height)) : 0,
                        isGenerating: Boolean(stopBtn),
                        lastText: lastText.slice(0, 1200),
                        url: location.href,
                    };
                }""",
                list(ignore),
            )

            if status.get("imageCount", 0) > 0:
                img_src = status.get("lastImageSrc", "")

                # Hover the latest generated image briefly in case Gemini only reveals action buttons on hover
                last_resp = page.locator("model-response").last
                dl_scope = last_resp if await last_resp.count() > 0 else page
                try:
                    imgs_in_resp = dl_scope.locator("img")
                    img_cnt = await imgs_in_resp.count()
                    for img_idx in range(img_cnt - 1, -1, -1):
                        cand = imgs_in_resp.nth(img_idx)
                        if await cand.is_visible():
                            box = await cand.bounding_box()
                            if box and box.get("width", 0) >= 200 and box.get("height", 0) >= 200:
                                await cand.hover(timeout=3000)
                                await page.wait_for_timeout(300)
                                break
                except Exception:
                    pass

                # 1. Preferred (current Gemini UI): "Mais opções" / "More options" menu -> "Baixar" / "Download"
                more_btns = dl_scope.locator(
                    'button[aria-label="Mais opções" i], button[aria-label="More options" i]'
                )
                more_count = await more_btns.count()
                for m_idx in range(more_count - 1, -1, -1):
                    more_btn = more_btns.nth(m_idx)
                    try:
                        if not await more_btn.is_visible():
                            continue
                        await more_btn.click(timeout=5000)
                        await page.wait_for_timeout(350)
                        dl_item = page.locator(
                            '[role="menuitem"]'
                        ).filter(has_text=re.compile(r"(baixar|fazer o download|download)", re.I)).first
                        if await dl_item.count() > 0 and await dl_item.is_visible():
                            item_txt = ((await dl_item.inner_text()) or "").lower()
                            if "baixar app" not in item_txt and "download app" not in item_txt:
                                async with page.expect_download(timeout=25000) as dl_info:
                                    await dl_item.click(timeout=5000)
                                dl = await dl_info.value
                                suggested = dl.suggested_filename or f"{job_id}.jpg"
                                ext = Path(suggested).suffix.lower()
                                if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
                                    ext = ".jpg"
                                dest = (dest_dir / f"{job_id}{ext}").resolve()
                                await dl.save_as(str(dest))
                                if dest.is_file():
                                    raw_data = dest.read_bytes()
                                    if _is_valid_image_bytes(raw_data):
                                        return _finalize_downloaded_image(
                                            dest_dir,
                                            job_id,
                                            dest,
                                            raw_data,
                                            status,
                                            "Imagem baixada em resolução original do app do Gemini.",
                                        )
                        await page.keyboard.press("Escape")
                        await page.wait_for_timeout(150)
                    except Exception:
                        try:
                            await page.keyboard.press("Escape")
                        except Exception:
                            pass
                        continue

                # 2. Fallback (older Gemini UI): direct Download button (excluding sidebar "Baixar app")
                dl_buttons = dl_scope.locator(
                    'button[aria-label*="Fazer o download" i], button[aria-label*="Download" i], button[aria-label*="Baixar imagem" i]'
                )
                count = await dl_buttons.count()
                for idx in range(count - 1, -1, -1):
                    btn = dl_buttons.nth(idx)
                    try:
                        if await btn.is_visible():
                            txt = ((await btn.inner_text()) or "").lower()
                            if "baixar app" in txt or "download app" in txt:
                                continue
                            async with page.expect_download(timeout=20000) as dl_info:
                                await btn.click(timeout=5000)
                            dl = await dl_info.value
                            suggested = dl.suggested_filename or f"{job_id}.png"
                            ext = Path(suggested).suffix.lower()
                            if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
                                ext = ".png"
                            dest = (dest_dir / f"{job_id}{ext}").resolve()
                            await dl.save_as(str(dest))
                            if dest.is_file():
                                raw_data = dest.read_bytes()
                                if _is_valid_image_bytes(raw_data):
                                    return _finalize_downloaded_image(
                                        dest_dir,
                                        job_id,
                                        dest,
                                        raw_data,
                                        status,
                                        "Imagem baixada em resolução original do app do Gemini.",
                                    )
                    except Exception:
                        continue

                # 3. Fallback: Playwright authenticated browser context request (try =s0 before raw preview src)
                if img_src and img_src.startswith(("http://", "https://")):
                    candidate_urls = [img_src]
                    if "googleusercontent.com" in img_src or "lh3.google.com" in img_src:
                        base_url = img_src.split("=", 1)[0]
                        if base_url != img_src:
                            candidate_urls = [f"{base_url}=s0", img_src]
                    for cand_url in candidate_urls:
                        try:
                            resp = await page.context.request.get(cand_url, timeout=20000)
                            if resp.ok:
                                raw = await resp.body()
                                if _is_valid_image_bytes(raw):
                                    ct = resp.headers.get("content-type", "")
                                    ext, mime = _detect_image_ext_and_mime(raw, ct)
                                    dest = (dest_dir / f"{job_id}{ext}").resolve()
                                    dest.write_bytes(raw)
                                    w, h = _read_image_dimensions(raw)
                                    return {
                                        "state": "ready",
                                        "image_path": str(dest),
                                        "file_size": len(raw),
                                        "mime_type": mime,
                                        "width": w or status.get("width") or None,
                                        "height": h or status.get("height") or None,
                                        "message": "Imagem baixada do app do Gemini (fallback).",
                                    }
                        except Exception:
                            continue

                # 3. Last fallback: data:/blob: URL fetch inside page
                if img_src:
                    fetched = await page.evaluate(
                        """async (src) => {
                            try {
                                const res = await fetch(src, { credentials: 'include' });
                                if (!res.ok) return { error: 'HTTP ' + res.status };
                                const ct = res.headers.get('content-type') || '';
                                const buf = await res.arrayBuffer();
                                const bytes = new Uint8Array(buf);
                                let bin = '';
                                const step = 0x8000;
                                for (let i = 0; i < bytes.length; i += step) {
                                    bin += String.fromCharCode(...bytes.subarray(i, i + step));
                                }
                                return { b64: btoa(bin), contentType: ct };
                            } catch (e) {
                                return { error: String(e) };
                            }
                        }""",
                        img_src,
                    )
                    if fetched and fetched.get("b64"):
                        raw = base64.b64decode(fetched["b64"])
                        if _is_valid_image_bytes(raw):
                            ext, mime = _detect_image_ext_and_mime(raw, fetched.get("contentType", ""))
                            dest = (dest_dir / f"{job_id}{ext}").resolve()
                            dest.write_bytes(raw)
                            return {
                                "state": "ready",
                                "image_path": str(dest),
                                "file_size": len(raw),
                                "mime_type": mime,
                                "width": status.get("width") or None,
                                "height": status.get("height") or None,
                                "message": "Imagem capturada do app do Gemini.",
                            }

            if status.get("isGenerating"):
                return {
                    "state": "generating",
                    "message": "O Gemini ainda está gerando a imagem...",
                    "last_text": status.get("lastText", ""),
                }

            return {
                "state": "text_reply",
                "message": status.get("lastText") or "Nenhuma imagem encontrada na resposta atual do Gemini.",
                "url": status.get("url", ""),
            }
        finally:
            await browser.close()
