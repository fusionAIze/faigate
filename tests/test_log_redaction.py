import io
import logging

from faigate.log_redaction import SecretRedactionFilter, redact_secrets

URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini:generateContent?key=AIzaSECRET123&alt=json"


def test_redact_secrets_masks_key_param():
    out = redact_secrets(URL)
    assert "AIzaSECRET123" not in out
    assert "key=REDACTED&alt=json" in out


def test_redact_leaves_other_text_alone():
    assert redact_secrets("GET /v1/models?keyword=abc&limit=2") == "GET /v1/models?keyword=abc&limit=2"


def test_filter_scrubs_httpx_style_record():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretRedactionFilter())
    log = logging.getLogger("httpx-test")
    log.propagate = False
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.info('HTTP Request: %s %s "%s"', "POST", URL, "HTTP/1.1 200 OK")
    assert "AIzaSECRET123" not in stream.getvalue()
    assert "key=REDACTED" in stream.getvalue()
