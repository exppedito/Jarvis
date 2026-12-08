import json
import os
import re
import shutil
import subprocess
import webbrowser
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse
from src.tools.security_store import SecurityStore, get_approval_ttl_minutes
from src.utils.logger import get_logger

try:
    import winreg
except ImportError:
    winreg = None

logger = get_logger("jarvis.tools.app_launcher")

# Denylist imutável para impedir execução dinâmica de shells, interpretadores e binários críticos.
CRITICAL_SYSTEM_DENYLIST: frozenset[str] = frozenset(
    {
        "cmd",
        "powershell",
        "powershell_ise",
        "pwsh",
        "bash",
        "sh",
        "zsh",
        "fish",
        "wsl",
        "wslconfig",
        "conhost",
        "wt",
        "windowsterminal",
        "terminal",
        "terminal_administrativo",
        "prompt_de_comando",
        "powershell_admin",
        "git-bash",
        "mintty",
        "reg",
        "regedit",
        "regedt32",
        "edt32",
        "editor_de_registro",
        "wscript",
        "cscript",
        "mshta",
        "rundll32",
        "regsvr32",
        "certutil",
        "bitsadmin",
        "msiexec",
        "forfiles",
        "pcalua",
        "odbcconf",
        "installutil",
        "msbuild",
        "csc",
        "vbc",
        "mmc",
        "gpedit",
        "secpol",
        "lusrmgr",
        "diskpart",
        "format",
        "bcdedit",
        "bcdboot",
        "bootrec",
        "chkdsk",
        "sfc",
        "dism",
        "sc",
        "schtasks",
        "at",
        "net",
        "net1",
        "netsh",
        "route",
        "arp",
        "taskkill",
        "tskill",
        "takeown",
        "icacls",
        "cacls",
        "attrib",
        "cipher",
        "vssadmin",
        "wbadmin",
        "wevtutil",
        "wmic",
        "shutdown",
        "logoff",
        "runas",
        "psexec",
        "sudo",
        "su",
        "python",
        "python3",
        "pythonw",
        "py",
        "pip",
        "node",
        "npm",
        "npx",
    }
)

COMMON_APP_ALIASES: dict[str, tuple[str, ...]] = {
    "paint": ("mspaint.exe",),
    "mspaint": ("mspaint.exe",),
    "wordpad": ("wordpad.exe",),
    "edge": ("msedge.exe",),
    "microsoft_edge": ("msedge.exe",),
    "chrome": ("chrome.exe",),
    "google_chrome": ("chrome.exe",),
    "brave": ("brave.exe",),
    "firefox": ("firefox.exe",),
    "spotify": ("spotify.exe",),
    "discord": ("discord.exe",),
    "vlc": ("vlc.exe",),
    "obsidian": ("obsidian.exe",),
    "steam": ("steam.exe",),
    "notion": ("notion.exe",),
    "telegram": ("telegram.exe",),
    "snipping_tool": ("snippingtool.exe",),
    "ferramenta_de_captura": ("snippingtool.exe",),
}

_FORBIDDEN_NAME_CHARS = re.compile(r'[\\/:*?"<>|&;$`()\n\r\t{}]')
_APPROVAL_HANDLER: Callable[[dict], bool] | None = None


def set_approval_handler(handler: Callable[[dict], bool] | None) -> None:
    """Registra o callback humano de confirmação (sempre fora do controle do LLM)."""
    global _APPROVAL_HANDLER
    _APPROVAL_HANDLER = handler


def get_approval_handler() -> Callable[[dict], bool] | None:
    """Retorna o handler de confirmação atualmente configurado."""
    return _APPROVAL_HANDLER


def _load_permissions() -> dict:
    """Carrega a lista de aplicativos autorizados de config/permissions.json."""
    root_dir = Path(__file__).resolve().parents[2]
    perm_path = root_dir / "config" / "permissions.json"

    if not perm_path.exists():
        raise FileNotFoundError(f"Arquivo de permissões não encontrado em: {perm_path}")

    with open(perm_path, "r", encoding="utf-8") as file:
        return json.load(file).get("allowed_apps", {})


def _is_safe_http_url(url: str) -> bool:
    """Valida se a URI utiliza explicitamente esquema http:// ou https:// com host válido."""
    parsed = urlparse(url.strip())
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def _normalize_app_name(app_name: str) -> str | None:
    """Sanitiza e normaliza o identificador do aplicativo, rejeitando caracteres perigosos."""
    raw = app_name.strip()
    if not raw or len(raw) > 80 or _FORBIDDEN_NAME_CHARS.search(raw):
        return None
    normalized = re.sub(r"\s+", "_", raw.lower())
    return normalized


def _is_denylisted(normalized_name: str, resolved_path: str | None = None) -> bool:
    """Verifica se o identificador ou o binário resolvido consta na denylist crítica."""
    base_name = normalized_name.removesuffix(".exe")
    if normalized_name in CRITICAL_SYSTEM_DENYLIST or base_name in CRITICAL_SYSTEM_DENYLIST:
        return True

    if resolved_path:
        path_obj = Path(resolved_path)
        file_name = path_obj.name.lower()
        stem = path_obj.stem.lower()
        if file_name in CRITICAL_SYSTEM_DENYLIST or stem in CRITICAL_SYSTEM_DENYLIST:
            return True

    return False


def _lookup_windows_app_path(exe_name: str) -> str | None:
    """Consulta chaves App Paths no Registro do Windows em modo somente leitura."""
    if winreg is None:
        return None

    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                try:
                    raw_value = winreg.QueryValueEx(key, "")[0]
                    cleaned = os.path.expandvars(str(raw_value).strip().strip('"'))
                    if cleaned and Path(cleaned).is_file():
                        return str(Path(cleaned).resolve())
                except FileNotFoundError:
                    pass

                try:
                    dir_value = winreg.QueryValueEx(key, "Path")[0]
                    cleaned_dir = os.path.expandvars(str(dir_value).strip().strip('"'))
                    candidate = Path(cleaned_dir) / exe_name
                    if cleaned_dir and candidate.is_file():
                        return str(candidate.resolve())
                except FileNotFoundError:
                    pass
        except OSError:
            continue

    return None


def _lookup_common_install_dirs(exe_name: str) -> str | None:
    """Verifica diretórios padrão do Windows sem varredura recursiva pesada."""
    stem = Path(exe_name).stem
    base_dirs = [
        os.environ.get("LOCALAPPDATA", ""),
        os.environ.get("APPDATA", ""),
        os.environ.get("ProgramFiles", ""),
        os.environ.get("ProgramFiles(x86)", ""),
    ]
    folder_variants = {stem, stem.capitalize(), stem.upper()}
    for base in base_dirs:
        if not base:
            continue
        base_path = Path(base)
        for folder in folder_variants:
            for candidate in (
                base_path / "Programs" / folder / exe_name,
                base_path / folder / exe_name,
            ):
                if candidate.is_file():
                    return str(candidate.resolve())
    return None


def _resolve_safe_executable(normalized_name: str) -> str | None:
    """Resolve um executável .exe válido no sistema para aprovação dinâmica."""
    if normalized_name in COMMON_APP_ALIASES:
        candidates = COMMON_APP_ALIASES[normalized_name]
    elif normalized_name.endswith(".exe"):
        candidates = (normalized_name,)
    else:
        compact = normalized_name.replace("_", "")
        dashed = normalized_name.replace("_", "-")
        candidates = tuple(dict.fromkeys((f"{normalized_name}.exe", f"{compact}.exe", f"{dashed}.exe")))

    for exe_name in candidates:
        resolved = (
            shutil.which(exe_name)
            or _lookup_windows_app_path(exe_name)
            or _lookup_common_install_dirs(exe_name)
        )
        if not resolved:
            continue

        path_obj = Path(resolved)
        if not path_obj.is_file() or path_obj.suffix.lower() != ".exe":
            continue
        if _is_denylisted(normalized_name, str(path_obj)):
            logger.warning("Resolução bloqueada pela denylist para '%s' -> %s", normalized_name, path_obj)
            return None
        return str(path_obj)

    return None


def _launch_static_entry(normalized: str, entry: dict) -> dict:
    target = entry["command"]
    entry_type = entry.get("type", "app")

    if entry_type == "url":
        if not _is_safe_http_url(target):
            logger.warning("URL bloqueada por esquema inválido para '%s': %s", normalized, target)
            return {
                "status": "denied",
                "app": normalized,
                "reason": "URL bloqueada pela política de segurança: apenas esquemas http:// e https:// são permitidos.",
            }
        webbrowser.open(target)
        logger.info("URL autorizada aberta (whitelist): %s -> %s", normalized, target)
        return {
            "status": "launched",
            "app": normalized,
            "target": target,
            "permission_source": "static_whitelist",
        }

    resolved_bin = shutil.which(target) or target
    subprocess.Popen([resolved_bin], shell=False)
    logger.info("Aplicativo autorizado iniciado (whitelist): %s -> %s", normalized, resolved_bin)
    return {
        "status": "launched",
        "app": normalized,
        "target": resolved_bin,
        "permission_source": "static_whitelist",
    }


def list_allowed_applications() -> dict:
    """Lista os aplicativos permanentes da whitelist e as autorizações temporárias ativas."""
    allowed = _load_permissions()
    summary = {key: info.get("description", key) for key, info in allowed.items()}
    active_temp = SecurityStore().list_active_approvals()
    return {
        "status": "ok",
        "allowed_applications": summary,
        "temporary_permissions": active_temp,
    }


def revoke_temporary_permission(app_name: str) -> dict:
    """Revoga uma autorização temporária ativa no banco local de segurança.

    Args:
        app_name: Nome identificador do aplicativo cuja permissão temporária deve ser revogada.
    """
    normalized = _normalize_app_name(app_name)
    if not normalized:
        return {"status": "error", "reason": "Nome de aplicativo inválido."}

    removed = SecurityStore().revoke_approval(normalized)
    if not removed:
        return {
            "status": "not_found",
            "app": normalized,
            "reason": "Nenhuma permissão temporária encontrada para este aplicativo.",
        }
    return {"status": "revoked", "app": normalized}


def open_application(app_name: str) -> dict:
    """Abre um aplicativo ou link da whitelist ou solicita aprovação temporária segura para novos executáveis.

    Args:
        app_name: Nome identificador do aplicativo (ex: 'vscode', 'calculadora', 'paint', 'chrome', 'github').
    """
    normalized = _normalize_app_name(app_name)
    if not normalized:
        logger.warning("Solicitação com identificador inválido rejeitada: '%s'.", app_name)
        return {
            "status": "denied",
            "requested_app": app_name,
            "reason": "Identificador de aplicativo inválido ou contendo caracteres não permitidos.",
        }

    allowed = _load_permissions()
    if normalized in allowed:
        try:
            return _launch_static_entry(normalized, allowed[normalized])
        except Exception as e:
            logger.error("Erro ao abrir '%s' da whitelist: %s", normalized, e)
            return {"status": "error", "app": normalized, "details": str(e)}

    if _is_denylisted(normalized):
        logger.warning("Execução bloqueada pela denylist crítica para '%s' (normalizado='%s').", app_name, normalized)
        return {
            "status": "denied_by_policy",
            "requested_app": app_name,
            "app": normalized,
            "reason": "Aplicativo bloqueado pela denylist fixa de segurança do sistema.",
        }

    resolved_path = _resolve_safe_executable(normalized)
    if not resolved_path:
        permitted_list = [f"{k} ({v.get('description', k)})" for k, v in allowed.items()]
        logger.info("Executável não localizado para aprovação dinâmica: '%s'.", normalized)
        return {
            "status": "not_found",
            "requested_app": app_name,
            "app": normalized,
            "reason": "Executável não localizado no sistema e ausente da whitelist fixa.",
            "permitted_applications": permitted_list,
        }

    store = SecurityStore()
    check = store.check_approval(normalized, resolved_path)

    try:
        if check.state == "active" and check.record is not None:
            subprocess.Popen([resolved_path], shell=False)
            logger.info(
                "Aplicativo iniciado via permissão temporária ativa: %s -> %s (expira=%s)",
                normalized,
                resolved_path,
                check.record.expires_at,
            )
            return {
                "status": "launched",
                "app": normalized,
                "target": resolved_path,
                "permission_source": "timed_approval",
                "expires_at": check.record.expires_at,
                "remaining_minutes": check.record.remaining_minutes(),
            }

        ttl_minutes = get_approval_ttl_minutes()
        if _APPROVAL_HANDLER is None:
            logger.warning(
                "Solicitação pendente de aprovação humana para '%s' (%s; motivo=%s).",
                normalized,
                resolved_path,
                check.state,
            )
            return {
                "status": "approval_required",
                "app": normalized,
                "resolved_path": resolved_path,
                "ttl_minutes": ttl_minutes,
                "reason": "Permissão inédita ou expirada exige confirmação explícita do usuário fora do LLM.",
            }

        request_context = {
            "app": normalized,
            "requested_app": app_name,
            "resolved_path": resolved_path,
            "ttl_minutes": ttl_minutes,
            "status_reason": check.state,
        }
        approved = bool(_APPROVAL_HANDLER(request_context))
        if not approved:
            logger.warning("Permissão temporária recusada pelo usuário para '%s' (%s).", normalized, resolved_path)
            return {
                "status": "denied_by_user",
                "requested_app": app_name,
                "app": normalized,
                "resolved_path": resolved_path,
                "reason": "O usuário recusou a autorização temporária solicitada.",
            }

        record = store.grant_approval(normalized, resolved_path, ttl_minutes=ttl_minutes)
        subprocess.Popen([resolved_path], shell=False)
        logger.info("Aplicativo iniciado após aprovação temporária concedida: %s -> %s", normalized, resolved_path)
        return {
            "status": "launched",
            "app": normalized,
            "target": resolved_path,
            "permission_source": "timed_approval",
            "granted_just_now": True,
            "ttl_minutes": ttl_minutes,
            "expires_at": record.expires_at,
        }

    except Exception as e:
        logger.error("Erro ao abrir '%s': %s", normalized, e)
        return {"status": "error", "app": normalized, "details": str(e)}
