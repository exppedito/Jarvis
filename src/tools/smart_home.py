import importlib
import json
import os
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import yaml

from src.utils.logger import get_logger

logger = get_logger("jarvis.tools.smart_home")

DEFAULT_HOME_MAP_PATH = Path(__file__).resolve().parents[2] / "config" / "home_map.yaml"

ALLOWED_HA_DOMAINS = frozenset(
    {
        "light",
        "switch",
        "fan",
        "climate",
        "cover",
        "sensor",
        "binary_sensor",
        "scene",
        "script",
    }
)

ALLOWED_ACTIONS = frozenset({"turn_on", "turn_off", "toggle", "status"})


def _normalize_key(value: str) -> str:
    """Normaliza identificadores de dispositivos/ações para comparação segura."""
    decomposed = unicodedata.normalize("NFKD", value or "")
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", ascii_only.strip().lower()).strip("_")
    return cleaned


def _get_home_map_path() -> Path:
    env_path = os.getenv("HOME_MAP_PATH", "").strip()
    return Path(env_path) if env_path else DEFAULT_HOME_MAP_PATH


def _load_home_map() -> dict[str, dict[str, Any]]:
    path = _get_home_map_path()
    if not path.exists():
        logger.warning("Arquivo de mapa residencial não encontrado em %s.", path)
        return {}

    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    devices = raw.get("devices", {})
    if not isinstance(devices, dict):
        return {}
    return devices


def _resolve_device(
    devices: dict[str, dict[str, Any]], query: str
) -> tuple[str | None, dict[str, Any] | None]:
    norm_query = _normalize_key(query)
    if not norm_query:
        return None, None

    for key, cfg in devices.items():
        if _normalize_key(key) == norm_query:
            return key, cfg
        friendly = str(cfg.get("name", ""))
        if friendly and _normalize_key(friendly) == norm_query:
            return key, cfg

    return None, None


def _is_valid_ha_config() -> tuple[bool, str, str]:
    ha_url = os.getenv("HA_URL", "").strip().rstrip("/")
    ha_token = os.getenv("HA_TOKEN", "").strip()

    if not ha_url or ha_url.startswith("http://seu_") or not ha_token or ha_token.startswith("seu_token"):
        return False, "", ""

    parsed = urllib.parse.urlparse(ha_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False, "", ""

    return True, ha_url, ha_token


def _execute_home_assistant(entity_id: str, action: str, ha_url: str, ha_token: str) -> dict[str, Any]:
    if "." not in entity_id:
        return {"status": "denied_by_policy", "details": f"entity_id inválido: '{entity_id}'."}

    domain = entity_id.split(".", 1)[0].strip().lower()
    if domain not in ALLOWED_HA_DOMAINS:
        logger.warning("Domínio Home Assistant bloqueado por política: %s (%s)", domain, entity_id)
        return {
            "status": "denied_by_policy",
            "details": f"Domínio '{domain}' não é permitido pela política de segurança.",
        }

    headers = {
        "Authorization": f"Bearer {ha_token}",
        "Content-Type": "application/json",
    }

    if action == "status":
        url = f"{ha_url}/api/states/{urllib.parse.quote(entity_id, safe='._')}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=6) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return {
            "status": "ok",
            "protocol": "home_assistant",
            "entity_id": entity_id,
            "state": payload.get("state", "unknown"),
            "attributes": payload.get("attributes", {}),
        }

    url = f"{ha_url}/api/services/{domain}/{action}"
    body = json.dumps({"entity_id": entity_id}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=6) as resp:
        resp.read()

    return {
        "status": "ok",
        "protocol": "home_assistant",
        "entity_id": entity_id,
        "action": action,
    }


def _execute_mqtt(device_cfg: dict[str, Any], action: str) -> dict[str, Any]:
    broker = os.getenv("MQTT_BROKER", "").strip()
    if not broker or broker.startswith("seu_broker"):
        return {
            "status": "not_configured",
            "details": "Broker MQTT não configurado no .env (defina MQTT_BROKER).",
        }

    topic = str(device_cfg.get("command_topic", "")).strip()
    if not topic:
        return {"status": "error", "details": "Dispositivo MQTT sem 'command_topic' configurado."}

    payload_map = device_cfg.get("payload_map", {})
    payload = str(payload_map.get(action, action.upper()))
    port = int(os.getenv("MQTT_PORT", "1883"))

    try:
        mqtt_publish = importlib.import_module("paho.mqtt.publish")
    except ImportError:
        return {
            "status": "not_configured",
            "details": "Biblioteca 'paho-mqtt' não instalada no ambiente virtual.",
        }

    mqtt_publish.single(topic, payload=payload, hostname=broker, port=port)
    return {
        "status": "ok",
        "protocol": "mqtt",
        "topic": topic,
        "payload": payload,
        "action": action,
    }


def list_smart_home_devices() -> dict:
    """Lista os cômodos, dispositivos residenciais e ações permitidas na whitelist home_map.yaml."""
    devices = _load_home_map()
    ha_ready, _, _ = _is_valid_ha_config()
    mqtt_ready = bool(os.getenv("MQTT_BROKER", "").strip())

    catalog = []
    for key, cfg in devices.items():
        catalog.append(
            {
                "device": key,
                "name": cfg.get("name", key),
                "room": cfg.get("room", "Geral"),
                "protocol": cfg.get("protocol", "home_assistant"),
                "allowed_actions": cfg.get("allowed_actions", []),
            }
        )

    return {
        "status": "ok",
        "home_assistant_configured": ha_ready,
        "mqtt_configured": mqtt_ready,
        "total_devices": len(catalog),
        "devices": catalog,
    }


def control_smart_home_device(device: str, action: str = "status") -> dict:
    """Consulta o estado ou aciona um dispositivo residencial autorizado em config/home_map.yaml.

    Args:
        device: Identificador ou nome amigável do dispositivo (ex: 'luz_quarto', 'tomada_bancada').
        action: Ação desejada ('turn_on', 'turn_off', 'toggle' ou 'status').
    """
    devices = _load_home_map()
    device_key, cfg = _resolve_device(devices, device)
    if not device_key or not cfg:
        logger.warning("Tentativa de acesso a dispositivo residencial não autorizado: '%s'", device)
        return {
            "status": "denied_by_policy",
            "details": f"Dispositivo '{device}' não está autorizado em config/home_map.yaml.",
        }

    norm_action = _normalize_key(action) or "status"
    allowed = [_normalize_key(a) for a in cfg.get("allowed_actions", [])]
    if norm_action not in ALLOWED_ACTIONS or norm_action not in allowed:
        logger.warning(
            "Ação '%s' negada para dispositivo '%s' (permitidas=%s)",
            norm_action,
            device_key,
            allowed,
        )
        return {
            "status": "denied_by_policy",
            "details": f"A ação '{norm_action}' não é permitida para '{device_key}'. Permitidas: {allowed}.",
        }

    protocol = str(cfg.get("protocol", "home_assistant")).strip().lower()

    try:
        if protocol == "home_assistant":
            ha_ready, ha_url, ha_token = _is_valid_ha_config()
            if not ha_ready:
                return {
                    "status": "not_configured",
                    "details": "Integração Home Assistant não configurada no .env (defina HA_URL e HA_TOKEN).",
                }
            entity_id = str(cfg.get("entity_id", "")).strip()
            result = _execute_home_assistant(entity_id, norm_action, ha_url, ha_token)
            logger.info("Smart home HA executado: device=%s, action=%s, status=%s", device_key, norm_action, result.get("status"))
            return result

        if protocol == "mqtt":
            result = _execute_mqtt(cfg, norm_action)
            logger.info("Smart home MQTT executado: device=%s, action=%s, status=%s", device_key, norm_action, result.get("status"))
            return result

        return {"status": "error", "details": f"Protocolo residencial não suportado: '{protocol}'."}

    except urllib.error.HTTPError as e:
        logger.warning("Erro HTTP no Home Assistant (%s): %s", device_key, e)
        return {"status": "error", "details": f"Home Assistant retornou HTTP {e.code}."}
    except Exception as e:
        logger.warning("Falha de comunicação residencial (%s): %s", device_key, e)
        return {"status": "error", "details": f"Falha ao comunicar com '{device_key}': {e}"}
