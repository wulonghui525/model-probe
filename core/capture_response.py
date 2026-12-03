#!/usr/bin/env python3
"""Capture one tool-free Responses or Chat Completions request without internal retries."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import math
import os
from pathlib import Path
import signal
import sqlite3
import threading
import time

import httpx

from provider_inventory import DEFAULT_DB, Provider, api_base_url, endpoint_reason, load_providers, select_providers
from privacy import redact_text, redact_value


USER_AGENT = "lm-monitor/0.2 (model capture)"
ERROR_LIMIT = 8192


class CaptureFailure(Exception):
    """An explicit transport/protocol failure, with no automatic retry side effect."""

    def __init__(self, code, message, retryable=False):
        """Keep retry eligibility separate from permission or a decision to retry."""
        super().__init__(message)
        self.code = code
        self.retryable = retryable


@contextmanager
def total_deadline(seconds, *, supervised=False):
    """Use Unix interruption when available; Windows workers require a supervising parent."""
    if threading.current_thread() is not threading.main_thread() or not hasattr(signal, "setitimer"):
        if not supervised:
            raise CaptureFailure("deadline_unavailable", "Capture requires a supervising worker process")
        # The desktop parent enforces the hard limit even while a Windows socket is blocked.
        yield
        return
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    if previous_timer[0] > 0 or previous_timer[1] > 0:
        raise CaptureFailure("deadline_in_use", "An existing process timer prevents isolated capture")
    previous_handler = signal.getsignal(signal.SIGALRM)

    def expire(signum, frame):
        """Interrupt blocked reads rather than only checking elapsed time between chunks."""
        raise CaptureFailure("total_timeout", "Total request deadline exceeded", True)

    signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)


def retry_after_seconds(value, now=None):
    """Parse standard delta seconds, HTTP dates, or a JSON numeric delay."""
    if value is None or isinstance(value, bool):
        return None
    now = now or datetime.now(timezone.utc)
    try:
        seconds = float(value)
        return max(0.0, seconds) if math.isfinite(seconds) else None
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(str(value))
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(0.0, (date - now).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


def sse_payloads(lines):
    """Join multi-line SSE data fields; httpx handles UTF-8 and byte chunk boundaries."""
    data = []
    first = True
    for line in lines:
        if first:
            line = line.lstrip("\ufeff")
            first = False
        if line == "":
            if data:
                yield "\n".join(data)
                data = []
        elif line.startswith("data:"):
            value = line[5:]
            data.append(value[1:] if value.startswith(" ") else value)
    if data:
        yield "\n".join(data)


def contains_tool(value):
    """Recognize call items without executing their arguments or returning them as text."""
    if isinstance(value, dict):
        if value.get("tool_calls") or value.get("function_call"):
            return True
        kind = value.get("type", "")
        if isinstance(kind, str) and (kind.endswith(("_call", "_call_output")) or "function_call" in kind
                                      or "tool_call" in kind or kind.startswith(("mcp_", "response.mcp_"))):
            return True
        return any(contains_tool(child) for child in value.values())
    return isinstance(value, list) and any(contains_tool(child) for child in value)


def response_text(response):
    """Extract only assistant output_text from a final Responses object."""
    return "".join(
        part.get("text", "")
        for item in response.get("output", []) if isinstance(item, dict) and item.get("type") == "message"
        for part in item.get("content", []) if isinstance(part, dict)
        and part.get("type") == "output_text" and isinstance(part.get("text"), str)
    )


def chat_usage(usage):
    """Map Chat token names to the existing summary schema, preserving unknown fields and zeroes."""
    if not isinstance(usage, dict):
        return None
    result = dict(usage)
    for original, normalized in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens"),
                                 ("prompt_tokens_details", "input_tokens_details"),
                                 ("completion_tokens_details", "output_tokens_details")):
        if original in usage:
            result[normalized] = usage[original]
    return result


def capture_response(provider: Provider, expected_base_url, prompt, out_dir, *,
                     timeout=240.0, idle_timeout=90.0, max_output_tokens=20000, client=None, supervised=False):
    """Send one selected-provider request, persisting owner-only text and safe attempt metadata.

    An injected httpx client is for offline MockTransport tests. Production creates a TLS-verifying
    client, disables redirects and SDK retries, and does not impersonate another application.
    On Windows the worker parent must enforce the hard deadline and finalize interrupted evidence.
    """
    if provider.reason or not provider.api_key or not provider.id or not provider.model:
        raise ValueError("Selected provider is not ready")
    if provider.api not in {"responses", "chat_completions"} or provider.base_url != expected_base_url:
        raise ValueError("Selected provider protocol or endpoint does not match the requested snapshot")
    if endpoint_reason(provider.base_url):
        raise ValueError("Selected provider endpoint is not permitted")
    is_chat = provider.api == "chat_completions"
    suffix = "/chat/completions" if is_chat else "/responses"
    base_url = provider.base_url.rstrip("/")
    if base_url != api_base_url(base_url) and not base_url.endswith(suffix):
        raise ValueError("Configured endpoint path does not match the selected protocol")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Prompt must be nonempty text")
    if any(not math.isfinite(v) or v <= 0 for v in (timeout, idle_timeout)) or max_output_tokens < 1:
        raise ValueError("Timeouts and output limit must be positive")
    # Check support before creating artifacts or sending any paid request.
    if not supervised and (threading.current_thread() is not threading.main_thread() or not hasattr(signal, "setitimer")):
        raise ValueError("Capture requires a supervising worker process on this platform")
    out_dir = Path(out_dir)
    out_dir.mkdir(mode=0o700, parents=False, exist_ok=False)
    key = provider.api_key
    redacted = False

    def safe(value):
        """Redact the selected credential before any persisted metadata or output."""
        nonlocal redacted
        value = str(value)
        sanitized = redact_text(value, key)
        if sanitized != value:
            redacted = True
        return sanitized

    def save_json(record):
        """Keep an interrupted attempt visible without serializing private provider fields."""
        nonlocal redacted
        sanitized = redact_value(record, key)
        redacted = redacted or sanitized != record
        record["redacted"] = sanitized["redacted"] = redacted
        target = out_dir / "attempt.json"
        temporary = target.with_suffix(".json.tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(json.dumps(sanitized, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        temporary.replace(target)

    prompt_fd = os.open(out_dir / "prompt.txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(prompt_fd, "w", encoding="utf-8") as output:
        output.write(safe(prompt))
    reply_fd = os.open(out_dir / "reply.raw.txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    started = time.monotonic()

    def check_deadline():
        """Reject late completion between reads; the parent also bounds blocked Windows reads."""
        if time.monotonic() - started >= timeout:
            raise CaptureFailure("total_timeout", "Total request deadline exceeded", True)

    if is_chat:
        # Chat providers disagree on token-limit field names; use their default, as lmfpd does.
        payload = {"model": provider.model, "messages": [{"role": "user", "content": prompt}],
                   "stream": True, "stream_options": {"include_usage": True}}
        if provider.reasoning_effort is not None:
            payload["reasoning_effort"] = provider.reasoning_effort
    else:
        payload = {"model": provider.model, "input": prompt, "stream": True, "store": False,
                   "tools": [], "tool_choice": "none", "max_output_tokens": max_output_tokens}
        if provider.reasoning_effort is not None:
            payload["reasoning"] = {"effort": provider.reasoning_effort}
    record = {
        "provider": provider.metadata(), "transport": "httpx_chat_completions_stream" if is_chat else "httpx_responses_stream", "status": "running",
        "started_at": datetime.now(timezone.utc).isoformat(), "finished_at": None,
        "request_count": 0, "retryable": False, "http_status": None, "error_code": None,
        "httpx_version": httpx.__version__, "headers_received_seconds": None,
        "first_text_seconds": None,
        "cf_ray": None, "retry_after_seconds": None, "response_status": None,
        "response_model_reported": None, "response_id": None, "usage": None,
        "prompt_file": "prompt.txt", "reply_file": "reply.raw.txt", "redacted": redacted,
        "parameters": {**{name: value for name, value in payload.items() if name not in {"input", "messages"}},
                       "total_timeout_seconds": timeout, "idle_timeout_seconds": idle_timeout,
                       "user_agent": USER_AGENT},
    }
    save_json(record)
    text = ""
    completed = False
    chat_stopped = False
    error = None
    http_timeout = httpx.Timeout(connect=min(15.0, idle_timeout), read=idle_timeout,
                                 write=min(15.0, idle_timeout), pool=min(15.0, idle_timeout))
    owns_client = client is None
    if owns_client:
        client = httpx.Client(follow_redirects=False, timeout=http_timeout)
    url = base_url if base_url.endswith(suffix) else base_url + suffix

    with os.fdopen(reply_fd, "w", encoding="utf-8", newline="") as reply:
        def persist(final=False):
            """Flush each delta while withholding any trailing prefix of a split credential."""
            if text and record["first_text_seconds"] is None:
                record["first_text_seconds"] = round(time.monotonic() - started, 3)
            rendered = safe(text)
            if not final:
                for size in range(min(len(key) - 1, len(rendered)), 0, -1):
                    if rendered.endswith(key[:size]):
                        rendered = rendered[:-size]
                        break
            # ponytail: rewrite this bounded response snapshot to redact secrets split across deltas.
            reply.seek(0)
            reply.write(rendered)
            reply.truncate()
            reply.flush()

        def finish(response):
            """Accept a terminal completed object and reconcile its authoritative final text once."""
            nonlocal text, completed
            if contains_tool(response):
                raise CaptureFailure("unexpected_tool_call", "Upstream returned a tool call despite tool-free capture")
            record["response_status"] = response.get("status")
            record["response_model_reported"] = response.get("model")
            record["response_id"] = response.get("id")
            record["usage"] = response.get("usage")
            final_text = response_text(response)
            if final_text:
                record["final_text_reconciled"] = bool(text and text != final_text)
                text = final_text
                persist()
            if response.get("status") != "completed":
                raise CaptureFailure("response_incomplete", "Response did not report status completed")
            completed = True

        def accept_chat(data, streaming):
            """Collect only choice zero's assistant text and require a normal stop reason."""
            nonlocal text, chat_stopped
            if contains_tool(data):
                raise CaptureFailure("unexpected_tool_call", "Upstream returned a tool call despite tool-free capture")
            if data.get("error"):
                raise CaptureFailure("response_incomplete", "Upstream returned a Chat Completions error")
            record["response_id"] = data.get("id") or record["response_id"]
            record["response_model_reported"] = data.get("model") or record["response_model_reported"]
            if data.get("usage") is not None:
                record["usage"] = chat_usage(data["usage"])
            choices = data.get("choices", [])
            if not isinstance(choices, list):
                raise CaptureFailure("invalid_response", "Chat choices is not an array")
            for choice in choices:
                if not isinstance(choice, dict):
                    raise CaptureFailure("invalid_response", "Chat choice is not an object")
                if choice.get("index", 0) != 0:
                    continue
                message = choice.get("delta" if streaming else "message") or {}
                if not isinstance(message, dict):
                    raise CaptureFailure("invalid_response", "Chat message is not an object")
                if message.get("refusal"):
                    raise CaptureFailure("response_refusal", "Upstream refused the generation request")
                content = message.get("content")
                if content is not None:
                    if not isinstance(content, str) or (chat_stopped and content):
                        raise CaptureFailure("invalid_response", "Chat text is malformed or arrived after stop")
                    text += content
                    persist()
                reason = choice.get("finish_reason")
                if reason is not None:
                    record["finish_reason"] = reason
                    record["response_status"] = "completed" if reason == "stop" else "incomplete"
                    if reason != "stop":
                        raise CaptureFailure("response_incomplete", "Chat generation did not finish normally")
                    chat_stopped = True

        try:
            with total_deadline(timeout, supervised=supervised):
                record["request_count"] = 1
                save_json(record)
                with client.stream("POST", url, json=payload, timeout=http_timeout,
                                   follow_redirects=False,
                                   headers={"Authorization": "Bearer " + key,
                                            "Content-Type": "application/json", "Accept": "text/event-stream",
                                            "User-Agent": USER_AGENT}) as response:
                    record["http_status"] = response.status_code
                    record["headers_received_seconds"] = round(time.monotonic() - started, 3)
                    record["cf_ray"] = response.headers.get("cf-ray")
                    record["retry_after_seconds"] = retry_after_seconds(response.headers.get("retry-after"))
                    save_json(record)
                    if not 200 <= response.status_code < 300:
                        body = bytearray()
                        for chunk in response.iter_bytes():
                            check_deadline()
                            body.extend(chunk[:max(0, ERROR_LIMIT - len(body))])
                            if len(body) >= ERROR_LIMIT:
                                break
                        detail = body.decode("utf-8", "replace")
                        try:
                            parsed = json.loads(detail)
                        except ValueError:
                            parsed = {}
                        if isinstance(parsed, dict):
                            nested = parsed.get("error") if isinstance(parsed.get("error"), dict) else {}
                            record["upstream_error_code"] = parsed.get("error_code") or nested.get("code")
                            record["cf_ray"] = record["cf_ray"] or parsed.get("ray_id")
                            json_delay = retry_after_seconds(parsed.get("retry_after"))
                            delays = [v for v in (record["retry_after_seconds"], json_delay) if v is not None]
                            record["retry_after_seconds"] = max(delays) if delays else None
                        retryable = response.status_code in (408, 429, 500, 502, 503, 504)
                        if isinstance(parsed, dict) and parsed.get("retryable") is False:
                            retryable = False
                        raise CaptureFailure("http_error", detail or "Non-success HTTP response", retryable)
                    if "text/event-stream" not in response.headers.get("content-type", "").lower():
                        # Some compatible servers ignore stream=True and return one JSON object.
                        data = json.loads(response.read())
                        if not isinstance(data, dict):
                            raise CaptureFailure("invalid_response", "JSON response is not an object")
                        if is_chat:
                            accept_chat(data, False)
                        else:
                            finish(data)
                    else:
                        response.encoding = "utf-8"
                        for event_data in sse_payloads(response.iter_lines()):
                            check_deadline()
                            if event_data.strip() == "[DONE]":
                                break
                            event = json.loads(event_data)
                            if not isinstance(event, dict):
                                raise CaptureFailure("invalid_response", "SSE event is not an object")
                            if contains_tool(event):
                                raise CaptureFailure("unexpected_tool_call", "Upstream returned a tool call despite tool-free capture")
                            if is_chat:
                                accept_chat(event, True)
                                continue
                            kind = event.get("type")
                            if kind == "response.output_text.delta":
                                delta = event.get("delta")
                                if not isinstance(delta, str):
                                    raise CaptureFailure("invalid_response", "Text delta is not a string")
                                text += delta
                                persist()
                            elif kind == "response.output_text.done" and not text:
                                done_text = event.get("text")
                                if isinstance(done_text, str):
                                    text = done_text
                                    persist()
                            elif kind == "response.completed":
                                terminal = event.get("response")
                                if not isinstance(terminal, dict):
                                    raise CaptureFailure("missing_terminal_status", "Completed event has no response object")
                                finish(terminal)
                                break
                            elif kind in ("response.failed", "response.incomplete", "error"):
                                terminal = event.get("response") or {}
                                record["response_status"] = terminal.get("status") if isinstance(terminal, dict) else None
                                raise CaptureFailure("response_incomplete", "Upstream reported a failed or incomplete response")
                    check_deadline()
                    if is_chat and chat_stopped:
                        completed = True
                    if not completed:
                        raise CaptureFailure("missing_terminal_status", "Stream ended without an explicit completed response", True)
                    if not text.strip():
                        raise CaptureFailure("empty_reply", "Completed response contains no output text")
            record["status"] = "completed"
        except CaptureFailure as failure:
            error = failure
        except KeyboardInterrupt:
            error = CaptureFailure("cancelled", "Capture was cancelled")
        except httpx.TimeoutException:
            error = CaptureFailure("idle_or_connect_timeout", "Connection or stream idle deadline exceeded", True)
        except httpx.TransportError as failure:
            error = CaptureFailure("network_error", str(failure), True)
        except (ValueError, TypeError, UnicodeError) as failure:
            error = CaptureFailure("invalid_response", str(failure))
        finally:
            persist(final=True)
            if owns_client:
                client.close()
            http_status = record["http_status"]
            if (error and http_status is not None and not 200 <= http_status < 300
                    and error.code not in ("http_error", "cancelled")):
                # A broken error body must not turn a known 403/404 into a retryable network failure.
                record["body_read_error"] = error.code
                error = CaptureFailure("http_error", f"HTTP {http_status}; error body could not be fully read",
                                       http_status in (408, 429, 500, 502, 503, 504))
            if safe(text) != text:
                error = CaptureFailure("credential_echo", "Reply echoed the selected credential; saved text was redacted")
                record["credential_echo_redacted"] = True
            if error:
                record.update(status="cancelled" if error.code == "cancelled" else "failed",
                              error_code=error.code, error=safe(error), retryable=error.retryable)
            record["reply_characters"] = len(safe(text))
            record["partial_reply"] = record["status"] != "completed" and bool(text)
            record["redacted"] = redacted
            record["elapsed_seconds"] = round(time.monotonic() - started, 3)
            record["finished_at"] = datetime.now(timezone.utc).isoformat()
            save_json(record)
    return redact_value(record, key)


def main():
    """Read one provider snapshot, then print only a safe status summary for one request."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--select", required=True, help="current or exact provider ID/name; never all")
    parser.add_argument("--expected-base-url", required=True)
    parser.add_argument("--prompt-file", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True, help="New directory whose parent already exists")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--timeout", type=float, default=240.0)
    parser.add_argument("--idle-timeout", type=float, default=90.0)
    parser.add_argument("--max-output-tokens", type=int, default=20000)
    args = parser.parse_args()
    try:
        if args.select == "all":
            raise ValueError("Capture requires a single provider selector")
        selected = select_providers(load_providers(args.db), args.select)
        if len(selected) != 1:
            raise ValueError("Capture requires exactly one provider")
        provider = selected[0]
        prompt = args.prompt_file.read_text(encoding="utf-8")
        result = capture_response(provider, args.expected_base_url, prompt, args.out_dir,
                                  timeout=args.timeout, idle_timeout=args.idle_timeout,
                                  max_output_tokens=args.max_output_tokens)
    except (ValueError, OSError, sqlite3.Error):
        print(json.dumps({"status": "failed", "error_code": "local_configuration_error",
                          "message": "Provider, endpoint, input or new output directory could not be validated"}))
        return 2
    print(json.dumps({key: result.get(key) for key in
                      ("status", "http_status", "error_code", "retryable", "retry_after_seconds",
                       "reply_characters", "partial_reply", "redacted")}, ensure_ascii=False))
    return 0 if result["status"] == "completed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
