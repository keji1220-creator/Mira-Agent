from __future__ import annotations

from agent.redact import redact_sensitive_text


def test_redact_sensitive_text_masks_provider_account_identifiers():
    raw = (
        "HTTP 429: account org-1887366241239789568 is suspended; "
        "key ak-1888888888888888888 exhausted; Authorization: Bearer sk-secret"
    )

    redacted = redact_sensitive_text(raw, force=True)

    assert "org-1887366241239789568" not in redacted
    assert "ak-1888888888888888888" not in redacted
    assert "sk-secret" not in redacted
    assert "org-18...9568" in redacted
    assert "ak-188...8888" in redacted
