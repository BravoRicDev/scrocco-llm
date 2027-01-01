"""Policy presente ma illeggibile/invalida: default sì, ma segnalato."""
import logging

from app.policy import Policy


def test_unreadable_policy_is_flagged(tmp_path, monkeypatch, caplog):
    path = tmp_path / "gateway.yaml"
    path.write_text("capability_groups:\n  enabled: true\n", encoding="utf-8")

    def denied(cls, _path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Policy, "load", classmethod(denied))
    with caplog.at_level(logging.ERROR):
        policy = Policy.load_or_default(path)
    assert policy.load_error == "unreadable"
    assert policy.cap_groups_enabled is False
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_invalid_policy_is_flagged(tmp_path):
    path = tmp_path / "gateway.yaml"
    path.write_text("- not a map\n", encoding="utf-8")
    assert Policy.load_or_default(path).load_error == "invalid"


def test_good_and_missing_policy_have_no_error(tmp_path):
    path = tmp_path / "gateway.yaml"
    assert Policy.load_or_default(path).load_error == ""
    path.write_text("capability_groups:\n  enabled: true\n", encoding="utf-8")
    policy = Policy.load_or_default(path)
    assert policy.load_error == "" and policy.cap_groups_enabled is True
