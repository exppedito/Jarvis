from src.brain.prompt import load_system_prompt
from src.tools import monitor, system_info
from src.voice.speaker import JarvisSpeaker


def test_load_system_prompt_formats_user_title():
    prompt = load_system_prompt()
    assert "J.A.R.V.I.S." in prompt
    assert "{user_title}" not in prompt
    assert "senhor" in prompt


def test_get_system_telemetry_structure(monkeypatch):
    monkeypatch.setattr(system_info.psutil, "cpu_percent", lambda interval=0.5: 12.5)
    result = system_info.get_system_telemetry()
    assert result["status"] == "ok"
    assert result["cpu_usage_percent"] == 12.5
    assert "ram_usage_percent" in result
    assert "disk_usage_percent" in result
    assert "uptime" in result


def test_background_monitor_and_self_health_lifecycle(monkeypatch):
    monkeypatch.setattr(monitor.psutil, "cpu_percent", lambda interval=0.2: 18.0)
    monkeypatch.setattr(monitor, "_sample_top_ram_processes", lambda limit=3: [("python.exe", 120.5)])
    # Evita espera real entre amostras durante o teste unitário
    monkeypatch.setattr(monitor._STOP_EVENT, "wait", lambda timeout=None: True)

    start_res = monitor.start_background_monitor(duration_minutes=1, interval_seconds=2)
    assert start_res["status"] in {"started", "already_running"}

    if monitor._MONITOR_THREAD:
        monitor._MONITOR_THREAD.join(timeout=2)

    report = monitor.get_monitoring_report()
    assert report["samples_collected"] >= 1
    assert "cpu_stats" in report
    assert "ram_stats" in report

    health = monitor.get_jarvis_health()
    assert health["status"] == "healthy"
    assert health["process_ram_mb"] > 0
    assert "llm_runtime" in health

    monitor.stop_background_monitor()


def test_speaker_clean_text_strips_markdown():
    raw = "**Status:** *CPU* em `15%`. Veja [GitHub](https://github.com/exppedito).\n- Item 1"
    cleaned = JarvisSpeaker._clean_text_for_speech(raw)
    assert cleaned == "Status: CPU em 15%. Veja GitHub. Item 1"
