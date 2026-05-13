"""
Tests for the PII redaction processor.

Coverage points:
  - Italian and international phone numbers redacted in string values.
  - Email addresses redacted.
  - Sensitive field names (patient_phone, patient_name, secrets, tokens)
    fully replaced regardless of value.
  - Nested dicts and lists are walked.

NOTE: the review report flagged that common Italian first names are NOT
redacted by the regex layer. We document that here as a TODO and assert the
limitation explicitly so any future regression is loud.
"""

from __future__ import annotations

from app.core.logging import _redact_pii, pii_redaction_processor


def test_phone_e164_redacted():
    out = _redact_pii("Call +393381234567 today")
    assert "+393381234567" not in out
    assert "[PHONE_REDACTED]" in out


def test_phone_italian_no_prefix_redacted():
    out = _redact_pii("Numero: 3381234567")
    assert "3381234567" not in out
    assert "[PHONE_REDACTED]" in out


def test_phone_with_dashes_redacted():
    out = _redact_pii("Reach me at 333-123-4567")
    assert "[PHONE_REDACTED]" in out


def test_email_redacted():
    out = _redact_pii("Email mario.rossi@example.com please")
    assert "mario.rossi@example.com" not in out
    assert "[EMAIL_REDACTED]" in out


def test_sensitive_field_name_replaced_entirely():
    out = _redact_pii({"patient_phone": "+393381234567"})
    assert out == {"patient_phone": "[REDACTED]"}


def test_token_field_redacted_regardless_of_content():
    out = _redact_pii({"token": "anything", "Authorization": "Bearer abc"})
    assert out == {"token": "[REDACTED]", "Authorization": "[REDACTED]"}


def test_nested_dict_redaction():
    payload = {
        "user": {
            "patient_phone": "+393381234567",
            "note": "ha chiamato il +393389999999 ieri",
        },
    }
    out = _redact_pii(payload)
    assert out["user"]["patient_phone"] == "[REDACTED]"
    assert "+393389999999" not in out["user"]["note"]
    assert "[PHONE_REDACTED]" in out["user"]["note"]


def test_list_redaction():
    out = _redact_pii(["+393381234567", "ok", "test@x.com"])
    assert out[0] == "[PHONE_REDACTED]"
    assert out[1] == "ok"
    assert out[2] == "[EMAIL_REDACTED]"


def test_pii_processor_processes_event_dict():
    """Verifies that the structlog processor walks string values via regex
    and nested dicts via field-name matching.

    Documented inconsistency: `pii_redaction_processor` does NOT check the
    top-level event_dict keys against _SENSITIVE_FIELDS — it just runs
    _redact_pii on each value. So a phone number stored under the key
    `patient_phone` is redacted via the phone regex (becomes
    [PHONE_REDACTED]), not the field-name path ([REDACTED]).

    Either output is non-leaking, but the format depends on how the value
    is shaped. Tracked as future work in the HARDENING_REPORT.
    """
    event = {
        "event": "booking_created",
        "patient_phone": "+393381234567",
        "extra": {"email": "x@y.com"},
    }
    out = pii_redaction_processor(None, "info", event)
    assert out["event"] == "booking_created"
    # Top-level scalar phone goes through the regex path:
    assert "+393381234567" not in out["patient_phone"]
    assert out["patient_phone"] in ("[PHONE_REDACTED]", "[REDACTED]")
    # Nested dict goes through the field-name path:
    assert out["extra"]["email"] == "[EMAIL_REDACTED]"


def test_known_limitation_first_name_not_redacted():
    """Documented gap: bare Italian first names in free-form text are NOT
    redacted by the regex layer. Sensitive field names ARE redacted, so the
    ingestion path through structured fields is safe — but unstructured
    `logger.info("...", note=f"Mario chiamato")` is not.

    Tracked in HARDENING_REPORT as future work.
    """
    out = _redact_pii("Mario Rossi ha prenotato")
    # If this ever stops being true, replace with a positive assertion:
    # the new behaviour is what we want, just update the test.
    assert (
        "Mario" in out and "Rossi" in out
    ), "Surprise: first/last names started being redacted. Update this test."
