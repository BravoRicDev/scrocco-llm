from app.forwarder import _opencode_upstream_headers

DEP = {"api_base": "https://opencode.ai/zen/go/v1", "provider": "opencode-go"}
EXTRA = {
    "x-session-affinity": "ses_a",
    "x-session-id": "ses_a",
    "x-opencode-session-id": "ses_a",
    "x-opencode-parent-session-id": "ses_p",
    "x-parent-session-id": "ses_p",
}


def test_client_opencode_headers_are_forwarded():
    client = {"user-agent": "opencode/latest/2.6.7/cli", **EXTRA}
    out = _opencode_upstream_headers(DEP, client_headers=client)
    assert {k: out[k] for k in EXTRA} == EXTRA


def test_absent_headers_are_not_invented():
    client = {"user-agent": "opencode/latest/2.6.7/cli"}
    out = _opencode_upstream_headers(DEP, client_headers=client)
    assert not set(EXTRA) & set(out)


def test_non_opencode_upstream_gets_nothing():
    client = {"user-agent": "opencode/latest/2.6.7/cli", **EXTRA}
    dep = {"api_base": "https://api.groq.com/openai/v1", "provider": "groq"}
    assert _opencode_upstream_headers(dep, client_headers=client) == {}
