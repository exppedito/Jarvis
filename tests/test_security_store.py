from datetime import datetime, timedelta, timezone
from src.tools.security_store import SecurityStore, get_approval_ttl_minutes


def test_get_approval_ttl_minutes_clamps_and_handles_invalid(monkeypatch):
    monkeypatch.delenv("TIMED_APPROVAL_TTL_MINUTES", raising=False)
    assert get_approval_ttl_minutes() == 30

    monkeypatch.setenv("TIMED_APPROVAL_TTL_MINUTES", "abc")
    assert get_approval_ttl_minutes() == 30

    monkeypatch.setenv("TIMED_APPROVAL_TTL_MINUTES", "0")
    assert get_approval_ttl_minutes() == 1

    monkeypatch.setenv("TIMED_APPROVAL_TTL_MINUTES", "9999")
    assert get_approval_ttl_minutes() == 1440

    monkeypatch.setenv("TIMED_APPROVAL_TTL_MINUTES", "45")
    assert get_approval_ttl_minutes() == 45


def test_security_store_grant_active_expired_and_path_mismatch(tmp_path):
    db_file = tmp_path / "jarvis_security.db"
    store = SecurityStore(db_path=db_file)
    t0 = datetime(2026, 12, 8, 19, 0, tzinfo=timezone.utc)
    exe_path = r"C:\Apps\paint.exe"

    assert store.check_approval("paint", exe_path, now=t0).state == "not_found"

    record = store.grant_approval("paint", exe_path, ttl_minutes=15, now=t0)
    assert record.app_name == "paint"
    assert record.resolved_path == exe_path

    # Dentro do TTL: ativo
    active = store.check_approval("paint", exe_path, now=t0 + timedelta(minutes=10))
    assert active.state == "active"
    assert active.record is not None
    assert active.record.remaining_minutes(t0 + timedelta(minutes=10)) == 5

    # Caminho diferente: exige nova confirmação
    mismatch = store.check_approval("paint", r"C:\Outro\paint.exe", now=t0 + timedelta(minutes=5))
    assert mismatch.state == "path_mismatch"

    # Após expiração do TTL: expirado
    expired = store.check_approval("paint", exe_path, now=t0 + timedelta(minutes=16))
    assert expired.state == "expired"


def test_security_store_list_and_revoke(tmp_path):
    store = SecurityStore(db_path=tmp_path / "jarvis_security.db")
    t0 = datetime(2026, 12, 8, 19, 0, tzinfo=timezone.utc)

    store.grant_approval("app_ativo", r"C:\Apps\ativo.exe", ttl_minutes=20, now=t0)
    store.grant_approval("app_expirado", r"C:\Apps\expirado.exe", ttl_minutes=5, now=t0)

    active = store.list_active_approvals(now=t0 + timedelta(minutes=10))
    assert [item["app_name"] for item in active] == ["app_ativo"]

    assert store.revoke_approval("app_ativo") is True
    assert store.revoke_approval("app_ativo") is False
    assert store.list_active_approvals(now=t0 + timedelta(minutes=10)) == []


def test_security_store_supports_uwp_targets(tmp_path):
    store = SecurityStore(db_path=tmp_path / "jarvis_security.db")
    t0 = datetime(2026, 12, 8, 19, 30, tzinfo=timezone.utc)
    uwp_target = "uwp:5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App"

    store.grant_approval("whatsapp", uwp_target, ttl_minutes=30, now=t0)
    assert store.check_approval("whatsapp", uwp_target, now=t0 + timedelta(minutes=5)).state == "active"
    assert store.check_approval("whatsapp", "uwp:Outro.Pacote_123!App", now=t0 + timedelta(minutes=5)).state == "path_mismatch"

