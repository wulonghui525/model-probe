"""Redact credential echoes without changing ordinary model output or numeric samples."""

import re


def redact_text(value, key=""):
    """Remove the selected credential and explicit authentication header values."""
    text = str(value)
    if key:
        text = text.replace(key, "[REDACTED]")
    text = re.sub(r"(?i)(\b(?:proxy-)?authorization\b[\"']?\s*[:=]\s*[\"']?(?:bearer|basic)\s+)[A-Za-z0-9._~+/-]+=*",
                  r"\1[REDACTED]", text)
    text = re.sub(r"(?i)(\b(?:x-api-key|api[_-]?key|openai_api_key)\b[\"']?\s*[:=]\s*[\"']?)[A-Za-z0-9._~+/-]{8,}",
                  r"\1[REDACTED]", text)
    return re.sub(r"(https?://)[^/\s:@]+:[^/\s@]+@", r"\1[REDACTED]@", text)


def redact_value(value, key=""):
    """Sanitize nested upstream metadata before JSON serialization adds escaping."""
    if isinstance(value, str):
        return redact_text(value, key)
    if isinstance(value, dict):
        return {redact_text(name, key): redact_value(item, key) for name, item in value.items()}
    if isinstance(value, list):
        return [redact_value(item, key) for item in value]
    return value
