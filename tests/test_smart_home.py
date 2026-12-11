import io
import json
import sys
import types
from unittest.mock import MagicMock

from src.tools.smart_home import control_smart_home_device, list_smart_home_devices


SAMPLE_MAP = """
devices:
  luz_quarto:
    name: "Luz do Quarto"
    room: "Quarto"
    protocol: "home_assistant"
    entity_id: "light.quarto"
    allowed_actions: ["turn_on", "turn_off", "status"]
  sensor_temp:
    name: "Sensor Temperatura"
    room: "Quarto"
    protocol: "home_assistant"
    entity_id: "sensor.temperatura_quarto"
    allowed_actions: ["status"]
  comando_perigoso:
    name: "Shell Proibido"
    room: "Sistema"
    protocol: "home_assistant"
    entity_id: "shell_command.reboot_host"
    allowed_actions: ["turn_on"]
  ventilador_mqtt:
    name: "Ventilador MQTT"
    room: "Sala"
    protocol: "mqtt"
    command_topic: "casa/sala/ventilador/set"
    payload_map:
      turn_on: "ON"
      turn_off: "OFF"
    allowed_actions: ["turn_on", "turn_off"]
"""


def test_list_smart_home_devices_reads_whitelist(monkeypatch, tmp_path):
    map_file = tmp_path / "home_map.yaml"
    map_file.write_text(SAMPLE_MAP, encoding="utf-8")
    monkeypatch.setenv("HOME_MAP_PATH", str(map_file))

    res = list_smart_home_devices()
    assert res["status"] == "ok"
    assert res["total_devices"] == 4
    names = {d["device"] for d in res["devices"]}
    assert "luz_quarto" in names
    assert "ventilador_mqtt" in names


def test_control_smart_home_blocks_unmapped_device_and_disallowed_action(monkeypatch, tmp_path):
    map_file = tmp_path / "home_map.yaml"
    map_file.write_text(SAMPLE_MAP, encoding="utf-8")
    monkeypatch.setenv("HOME_MAP_PATH", str(map_file))

    unmapped = control_smart_home_device("fechadura_porta", "turn_off")
    assert unmapped["status"] == "denied_by_policy"

    readonly = control_smart_home_device("sensor_temp", "turn_on")
    assert readonly["status"] == "denied_by_policy"


def test_control_smart_home_blocks_dangerous_ha_domain(monkeypatch, tmp_path):
    map_file = tmp_path / "home_map.yaml"
    map_file.write_text(SAMPLE_MAP, encoding="utf-8")
    monkeypatch.setenv("HOME_MAP_PATH", str(map_file))
    monkeypatch.setenv("HA_URL", "http://192.168.1.50:8123")
    monkeypatch.setenv("HA_TOKEN", "valid_ha_token_xyz")

    res = control_smart_home_device("comando_perigoso", "turn_on")
    assert res["status"] == "denied_by_policy"
    assert "shell_command" in res["details"]


def test_control_smart_home_returns_not_configured_without_ha_env(monkeypatch, tmp_path):
    map_file = tmp_path / "home_map.yaml"
    map_file.write_text(SAMPLE_MAP, encoding="utf-8")
    monkeypatch.setenv("HOME_MAP_PATH", str(map_file))
    monkeypatch.delenv("HA_URL", raising=False)
    monkeypatch.delenv("HA_TOKEN", raising=False)

    res = control_smart_home_device("luz_quarto", "turn_on")
    assert res["status"] == "not_configured"


def test_control_smart_home_executes_home_assistant_rest_calls(monkeypatch, tmp_path):
    map_file = tmp_path / "home_map.yaml"
    map_file.write_text(SAMPLE_MAP, encoding="utf-8")
    monkeypatch.setenv("HOME_MAP_PATH", str(map_file))
    monkeypatch.setenv("HA_URL", "http://192.168.1.50:8123")
    monkeypatch.setenv("HA_TOKEN", "valid_ha_token_xyz")

    captured = []

    class DummyResp:
        def __init__(self, body: str):
            self._buf = io.BytesIO(body.encode("utf-8"))

        def read(self):
            return self._buf.read()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=6):
        captured.append((req.get_method(), req.full_url, req.get_header("Authorization")))
        if req.get_method() == "GET":
            return DummyResp(json.dumps({"state": "on", "attributes": {"brightness": 200}}))
        return DummyResp("[]")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    on_res = control_smart_home_device("Luz do Quarto", "turn_on")
    assert on_res["status"] == "ok"
    assert captured[0] == (
        "POST",
        "http://192.168.1.50:8123/api/services/light/turn_on",
        "Bearer valid_ha_token_xyz",
    )

    st_res = control_smart_home_device("luz_quarto", "status")
    assert st_res["status"] == "ok"
    assert st_res["state"] == "on"
    assert captured[1][0] == "GET"


def test_control_smart_home_executes_mqtt_publish(monkeypatch, tmp_path):
    map_file = tmp_path / "home_map.yaml"
    map_file.write_text(SAMPLE_MAP, encoding="utf-8")
    monkeypatch.setenv("HOME_MAP_PATH", str(map_file))
    monkeypatch.setenv("MQTT_BROKER", "192.168.1.60")
    monkeypatch.setenv("MQTT_PORT", "1883")

    fake_single = MagicMock()
    fake_publish_mod = types.SimpleNamespace(single=fake_single)
    monkeypatch.setitem(sys.modules, "paho", types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "paho.mqtt", types.SimpleNamespace(publish=fake_publish_mod))
    monkeypatch.setitem(sys.modules, "paho.mqtt.publish", fake_publish_mod)

    res = control_smart_home_device("ventilador_mqtt", "turn_on")
    assert res["status"] == "ok"
    assert res["payload"] == "ON"
    fake_single.assert_called_once_with(
        "casa/sala/ventilador/set",
        payload="ON",
        hostname="192.168.1.60",
        port=1883,
    )
