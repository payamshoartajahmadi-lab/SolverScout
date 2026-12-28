"""Single native chat-completions dispatch; legacy JSON roles have their own parser."""
from time import monotonic

import httpx

from p_mc_optimizer.domain.models import strict_json_loads
from p_mc_optimizer.llm.dispatch_deadline import CALLER_DEADLINE_EXTENSION, DEADLINE_EXTENSION, USAGE_EXTENSION
from p_mc_optimizer.llm.provider import _http_error, _safe_usage, error_detail

MAX_RESPONSE = 2 * 1024 * 1024


def send_once(snapshot, key, messages, tools, output_tokens, timeout, *, transport, sanitize, before_send,
              execution_mode, on_dispatch=None, on_response=None):
    request = {
        "model": snapshot.model,
        "messages": messages,
        snapshot.token_limit_field: min(output_tokens, snapshot.max_output_tokens),
    }
    if tools is not None:
        request.update(tools=tools, tool_choice="auto")
    start = monotonic()
    response_body = bytearray()
    usage = None
    raw = None
    error = None
    status = "failed"
    dispatched = False
    responded = False
    deadline = None
    try:
        with httpx.Client(transport=transport if transport is not None else httpx.HTTPTransport(retries=0),
                          trust_env=False, follow_redirects=False, timeout=timeout) as client:
            before_send(request)
            if on_dispatch is not None:
                on_dispatch()
            dispatched = True
            with client.stream("POST", snapshot.base_url + "/chat/completions", json=request,
                               headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
                               extensions={CALLER_DEADLINE_EXTENSION: start + timeout}) as response:
                responded = True
                if on_response is not None:
                    on_response()
                deadline = response.extensions.get(DEADLINE_EXTENSION)
                usage = response.extensions.get(USAGE_EXTENSION)
                if deadline is not None:
                    deadline.check()
                for chunk in response.iter_bytes():
                    if monotonic() - start >= timeout:
                        raise httpx.ReadTimeout("agent provider deadline")
                    if len(response_body) + len(chunk) > MAX_RESPONSE:
                        raise ValueError("provider response too large")
                    response_body.extend(chunk)
                if response.is_error or response.is_redirect:
                    error = _http_error(response.status_code, response_body, response.headers.get("retry-after"))
                    hint = response_body.decode("utf-8", errors="replace").lower()
                    if response.status_code in {400, 422} and any(x in hint for x in ("tool", "function call")):
                        error = {"error_code": "TOOL_CALLING_UNSUPPORTED", "retryable": False,
                                 "message_fa": "این مدل یا ارائه‌دهنده فراخوانی بومی ابزار را نپذیرفت."}
                    if response.status_code == 408:
                        status = "outcome_unknown"
                else:
                    def parse():
                        return sanitize(strict_json_loads(bytes(response_body), limit=MAX_RESPONSE))

                    raw = parse() if deadline is None else deadline.run(parse)
                    if isinstance(raw, dict):
                        usage = _safe_usage(raw.get("usage"))
                    status = "received"
                if deadline is not None:
                    deadline.check()
    except httpx.TimeoutException:
        raw = None
        status, error = "outcome_unknown", error_detail("PROVIDER_TIMEOUT", retryable=True)
    except httpx.HTTPError:
        status, error = "outcome_unknown", error_detail("PROVIDER_UNREACHABLE", retryable=True)
    except (ValueError, UnicodeError, RecursionError):
        if not dispatched:
            raise
        error = error_detail("UNEXPECTED_PROVIDER_RESPONSE")
    outcome = {"status": status, "raw": raw, "error": error,
               "metadata": {"elapsed_seconds": monotonic() - start, "usage": usage, "cost": None,
                            "execution_mode": execution_mode, "dispatch_started": dispatched,
                            "response_received": responded}}
    if status == "received" and deadline is not None:
        outcome["dispatch_deadline"] = deadline
    return outcome


def assistant_message(raw):
    """Inspect the whole batch before admitting any invocation."""
    try:
        choices = raw["choices"]
        message = choices[0]["message"]
        if len(choices) != 1 or message.get("role") != "assistant":
            raise ValueError("INVALID_ASSISTANT_MESSAGE")
        if choices[0].get("finish_reason") in {"length", "content_filter"}:
            raise ValueError("INCOMPLETE_ASSISTANT_MESSAGE")
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise ValueError("INVALID_ASSISTANT_CONTENT")
        calls = message.get("tool_calls")
        if calls is None or calls == []:
            if message.get("function_call") is not None:
                raise ValueError("TOOL_CALLING_UNSUPPORTED")
            return {"role": "assistant", "content": content}
        if not isinstance(calls, list) or not 1 <= len(calls) <= 8:
            raise ValueError("INVALID_TOOL_BATCH_SIZE")
        normalized = []
        seen = set()
        for call in calls:
            identity = call["id"]
            if not isinstance(identity, str) or not 1 <= len(identity) <= 160 or identity in seen:
                raise ValueError("INVALID_TOOL_CALL_ID")
            seen.add(identity)
            function = call["function"]
            name = function["name"]
            arguments = function["arguments"]
            if call.get("type") != "function" or not isinstance(name, str) or not isinstance(arguments, str):
                raise ValueError("INVALID_TOOL_CALL_SHAPE")
            normalized.append({"id": identity, "type": "function", "function": {"name": name, "arguments": arguments}})
        return {"role": "assistant", "content": content, "tool_calls": normalized}
    except (KeyError, TypeError, IndexError, AttributeError):
        raise ValueError("INVALID_ASSISTANT_MESSAGE") from None
