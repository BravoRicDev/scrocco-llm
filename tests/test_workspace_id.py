"""Colonna opzionale `workspace_id` -> header `anthropic-workspace-id`."""
from app import csv_store
from app.protocols import apply_auth


def _dep(style, ws=None):
    d = {"api_style": style, "api_key": "k"}
    if ws is not None:
        d["workspace_id"] = ws
    return d


def test_messages_con_workspace_imposta_header():
    out = apply_auth(_dep("messages", " wrkspc_abc "), {"Authorization": "Bearer k"})
    assert out["anthropic-workspace-id"] == "wrkspc_abc"
    assert out["x-api-key"] == "k"
    assert "Authorization" not in out


def test_messages_senza_workspace_nessun_header():
    for ws in (None, "", "   "):
        out = apply_auth(_dep("messages", ws), {})
        assert "anthropic-workspace-id" not in out


def test_header_gia_presente_non_sovrascritto():
    out = apply_auth(_dep("messages", "wrkspc_abc"), {"anthropic-workspace-id": "x"})
    assert out["anthropic-workspace-id"] == "x"


def test_altri_stili_ignorano_workspace():
    for style in ("chat", "google", "responses", "conversations"):
        out = apply_auth(_dep(style, "wrkspc_abc"), {})
        assert "anthropic-workspace-id" not in out


def test_ensure_workspace_column_idempotente():
    h = csv_store.ensure_workspace_column(["modello"])
    assert h == ["modello", "workspace_id"]
    assert csv_store.ensure_workspace_column(h) == ["modello", "workspace_id"]


def test_workspace_id_e_campo_payload_scrivibile():
    assert csv_store.PAYLOAD_FIELDS["workspace_id"] == "workspace_id"
    row = {"modello": "m", "workspace_id": "", "agenti": ""}
    csv_store.apply_payload(row, {"workspace_id": "wrkspc_1"}, "", None)
    assert row["workspace_id"] == "wrkspc_1"
