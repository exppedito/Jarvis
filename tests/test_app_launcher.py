import subprocess
import webbrowser
from datetime import datetime, timedelta, timezone
import pytest
from src.tools import app_launcher
from src.tools.security_store import SecurityStore


@pytest.fixture(autouse=True)
def isolated_security_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SECURITY_DB_PATH", str(tmp_path / "jarvis_security.db"))
    monkeypatch.setenv("TIMED_APPROVAL_TTL_MINUTES", "30")
    app_launcher.set_approval_handler(None)
    yield
    app_launcher.set_approval_handler(None)


def test_list_allowed_applications():
    result = app_launcher.list_allowed_applications()
    assert result["status"] == "ok"
    assert "calculadora" in result["allowed_applications"]
    assert "github" in result["allowed_applications"]
    assert result["temporary_permissions"] == []


@pytest.mark.parametrize("blocked", ["regedit", "cmd", "powershell", "bash", "python", "wscript"])
def test_open_application_blocks_denylist_even_with_approval_handler(blocked):
    prompted = []
    app_launcher.set_approval_handler(lambda req: prompted.append(req) or True)

    res = app_launcher.open_application(blocked)
    assert res["status"] == "denied_by_policy"
    assert prompted == []


@pytest.mark.parametrize("unsafe_name", ["", "cmd /c dir", "app;calc", "../notepad", "C:\\Windows\\notepad.exe"])
def test_open_application_rejects_invalid_identifiers(unsafe_name):
    res = app_launcher.open_application(unsafe_name)
    assert res["status"] == "denied"


def test_open_application_normalizes_and_uses_shell_false(monkeypatch):
    calls = []

    def fake_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))

    monkeypatch.setattr(app_launcher.shutil, "which", lambda target: f"C:/Windows/System32/{target}")
    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    res = app_launcher.open_application("Bloco de Notas")
    assert res["status"] == "launched"
    assert res["app"] == "bloco_de_notas"
    assert res["permission_source"] == "static_whitelist"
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


def test_timed_approval_fails_closed_without_handler(monkeypatch, tmp_path):
    fake_exe = tmp_path / "mspaint.exe"
    fake_exe.write_text("binary", encoding="utf-8")
    monkeypatch.setattr(app_launcher, "_resolve_safe_executable", lambda name: str(fake_exe))

    res = app_launcher.open_application("paint")
    assert res["status"] == "approval_required"
    assert res["resolved_path"] == str(fake_exe)


def test_timed_approval_user_denial_does_not_persist_or_launch(monkeypatch, tmp_path):
    fake_exe = tmp_path / "mspaint.exe"
    fake_exe.write_text("binary", encoding="utf-8")
    monkeypatch.setattr(app_launcher, "_resolve_safe_executable", lambda name: str(fake_exe))

    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: calls.append(cmd))
    app_launcher.set_approval_handler(lambda req: False)

    res = app_launcher.open_application("paint")
    assert res["status"] == "denied_by_user"
    assert calls == []
    assert SecurityStore().list_active_approvals() == []


def test_timed_approval_grant_reuse_expiry_and_revoke(monkeypatch, tmp_path):
    fake_exe = tmp_path / "mspaint.exe"
    fake_exe.write_text("binary", encoding="utf-8")
    monkeypatch.setattr(app_launcher, "_resolve_safe_executable", lambda name: str(fake_exe))

    popen_calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: popen_calls.append((cmd, kw)))

    prompts = []
    app_launcher.set_approval_handler(lambda req: prompts.append(req) or True)

    # 1ª vez: solicita confirmação e grava no sqlite3
    first = app_launcher.open_application("paint")
    assert first["status"] == "launched"
    assert first["permission_source"] == "timed_approval"
    assert first["granted_just_now"] is True
    assert len(prompts) == 1
    assert prompts[0]["status_reason"] == "not_found"
    assert popen_calls[0][1].get("shell") is False

    # 2ª vez dentro do TTL: reutiliza sem perguntar novamente
    second = app_launcher.open_application("paint")
    assert second["status"] == "launched"
    assert second["permission_source"] == "timed_approval"
    assert "granted_just_now" not in second
    assert len(prompts) == 1

    # Listagem inclui permissão temporária ativa
    listed = app_launcher.list_allowed_applications()
    assert len(listed["temporary_permissions"]) == 1
    assert listed["temporary_permissions"][0]["app_name"] == "paint"

    # Simula expiração no banco -> volta a solicitar confirmação
    store = SecurityStore()
    past = datetime.now(timezone.utc) - timedelta(minutes=5)
    with store._connect() as conn:
        conn.execute(
            "UPDATE timed_approvals SET expires_at = ? WHERE app_name = ?",
            (past.isoformat(), "paint"),
        )
        conn.commit()

    third = app_launcher.open_application("paint")
    assert third["status"] == "launched"
    assert len(prompts) == 2
    assert prompts[1]["status_reason"] == "expired"

    # Revogação explícita remove a permissão ativa
    revoked = app_launcher.revoke_temporary_permission("paint")
    assert revoked["status"] == "revoked"
    assert SecurityStore().list_active_approvals() == []


def test_resolve_safe_executable_rejects_scripts_and_denylisted_binaries(monkeypatch, tmp_path):
    bat_file = tmp_path / "custom.bat"
    bat_file.write_text("@echo off", encoding="utf-8")
    monkeypatch.setattr(app_launcher.shutil, "which", lambda exe: str(bat_file))
    monkeypatch.setattr(app_launcher, "_lookup_windows_app_path", lambda exe: None)
    monkeypatch.setattr(app_launcher, "_lookup_common_install_dirs", lambda exe: None)
    assert app_launcher._resolve_safe_executable("custom") is None

    cmd_exe = tmp_path / "cmd.exe"
    cmd_exe.write_text("binary", encoding="utf-8")
    monkeypatch.setattr(app_launcher.shutil, "which", lambda exe: str(cmd_exe))
    assert app_launcher._resolve_safe_executable("apelido_qualquer") is None


def test_resolve_uwp_app_discovers_whatsapp_and_blocks_denylisted_store_pkgs(monkeypatch):
    fake_registry = {
        r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages": (
            [
                "5319275A.WhatsAppDesktop_2.2645.101.0_x64__cv1g1gvanyjgm",
                "CanonicalGroupLimited.Ubuntu_2404.1.0_x64__79rhkp1fndgsc",
                "Microsoft.Windows.CloudExperienceHost_10.0.26100.1_neutral_neutral_cw5n1h2txyewy",
            ],
            {},
        ),
        r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages\5319275A.WhatsAppDesktop_2.2645.101.0_x64__cv1g1gvanyjgm": (
            ["App"],
            {"DisplayName": "WhatsApp"},
        ),
        r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages\CanonicalGroupLimited.Ubuntu_2404.1.0_x64__79rhkp1fndgsc": (
            ["ubuntu"],
            {"DisplayName": "Ubuntu"},
        ),
        r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages\Microsoft.Windows.CloudExperienceHost_10.0.26100.1_neutral_neutral_cw5n1h2txyewy": (
            ["Applications"],
            {"DisplayName": "CloudExperienceHost"},
        ),
    }

    class FakeKey:
        def __init__(self, path):
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeWinreg:
        HKEY_CURRENT_USER = "HKCU"

        @staticmethod
        def OpenKey(hive, subkey):
            if subkey not in fake_registry:
                raise OSError("not found")
            return FakeKey(subkey)

        @staticmethod
        def QueryInfoKey(key):
            subkeys, _ = fake_registry[key.path]
            return (len(subkeys), 0, 0)

        @staticmethod
        def EnumKey(key, index):
            subkeys, _ = fake_registry[key.path]
            return subkeys[index]

        @staticmethod
        def QueryValueEx(key, name):
            _, values = fake_registry[key.path]
            if name not in values:
                raise FileNotFoundError(name)
            return (values[name], 1)

    monkeypatch.setattr(app_launcher, "winreg", FakeWinreg)
    assert app_launcher._resolve_uwp_app("whatsapp") == "uwp:5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App"
    assert app_launcher._resolve_uwp_app("ubuntu") is None
    assert app_launcher._resolve_uwp_app("app") is None
    assert app_launcher._resolve_uwp_app("cloudexperiencehost") is None


def test_open_application_launches_uwp_via_explorer_with_shell_false(monkeypatch):
    monkeypatch.setattr(
        app_launcher,
        "_resolve_safe_executable",
        lambda name: "uwp:5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App",
    )
    monkeypatch.setattr(app_launcher.shutil, "which", lambda exe: r"C:\Windows\explorer.exe")

    popen_calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: popen_calls.append((cmd, kw)))
    app_launcher.set_approval_handler(lambda req: True)

    res = app_launcher.open_application("whatsapp")
    assert res["status"] == "launched"
    assert res["target"] == "uwp:5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App"
    assert popen_calls == [
        (
            [r"C:\Windows\explorer.exe", r"shell:AppsFolder\5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App"],
            {"shell": False},
        )
    ]

    with pytest.raises(ValueError, match="AUMID inválido"):
        app_launcher._launch_resolved_target("uwp:bad;id!App")


