import subprocess
import webbrowser
import pytest
from src.tools import app_launcher


def test_list_allowed_applications():
    result = app_launcher.list_allowed_applications()
    assert result["status"] == "ok"
    assert "calculadora" in result["allowed_applications"]
    assert "github" in result["allowed_applications"]


def test_open_application_denies_unlisted_apps():
    for blocked in ("regedit", "cmd", "powershell", "bash"):
        res = app_launcher.open_application(blocked)
        assert res["status"] == "denied"
        assert "permitted_applications" in res


def test_open_application_normalizes_and_uses_shell_false(monkeypatch):
    calls = []

    def fake_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))

    monkeypatch.setattr(app_launcher.shutil, "which", lambda target: f"C:/Windows/System32/{target}")
    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    res = app_launcher.open_application("Bloco de Notas")
    assert res["status"] == "launched"
    assert res["app"] == "bloco_de_notas"
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd == ["C:/Windows/System32/notepad.exe"]
    assert kwargs.get("shell") is False


@pytest.mark.parametrize(
    "unsafe_url",
    [
        "file:///C:/Windows/System32/cmd.exe",
        "javascript:alert(1)",
        "ftp://example.com/resource",
        "https://",
        "not-a-url",
    ],
)
def test_open_application_blocks_unsafe_url_schemes(monkeypatch, unsafe_url):
    opened = []
    monkeypatch.setattr(
        app_launcher,
        "_load_permissions",
        lambda: {"custom_link": {"command": unsafe_url, "type": "url", "description": "Link teste"}},
    )
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url))

    res = app_launcher.open_application("custom_link")
    assert res["status"] == "denied"
    assert opened == []


def test_open_application_allows_https_url(monkeypatch):
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url))

    res = app_launcher.open_application("github")
    assert res["status"] == "launched"
    assert opened == ["https://github.com/exppedito"]
