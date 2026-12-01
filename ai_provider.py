# -*- coding: utf-8 -*-
"""Server-side DeepSeek (OpenAI-compatible) client for the AI Teacher Assistant.

The API key is read ONLY on the server, in this priority order:
    1. DEEPSEEK_API_KEY environment variable
    2. TEACHFLOW_AI_KEY environment variable (legacy)
    3. deepseek_api_key stored in the app's settings table (set by an admin)
It is NEVER sent to the browser. All calls go through the OpenAI-compatible
/chat/completions endpoint, so the provider (DeepSeek -> any OpenAI-compatible
service) can be swapped by changing DEEPSEEK_BASE_URL / DEEPSEEK_MODEL.
"""
import os
import json
import time
import urllib.request
import urllib.error

from db import get_setting

DEFAULT_BASE = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-chat"

MAX_RETRIES = 3
RETRY_BACKOFF = (1.0, 2.0, 4.0)  # seconds between attempts


# ---------------------------------------------------------------------------
# Typed errors
# ---------------------------------------------------------------------------
class AIError(Exception):
    """Base class for every AI client error."""


class AIAuthError(AIError):
    """401/403 — missing or invalid API key."""


class AIRateLimitError(AIError):
    """429 — provider rate limit exceeded."""


class AIServerError(AIError):
    """5xx — provider-side fault."""


class AITimeoutError(AIError):
    """Network timeout or retries exhausted."""


class AIBadResponseError(AIError):
    """Response was not parseable JSON or lacked the expected fields."""


def api_key():
    return (
        os.environ.get("DEEPSEEK_API_KEY")
        or os.environ.get("TEACHFLOW_AI_KEY")
        or os.environ.get("OPENAI_API_KEY")
        or get_setting("deepseek_api_key")
    )


def base_url():
    return os.environ.get("DEEPSEEK_BASE_URL", DEFAULT_BASE).rstrip("/")


def _resolve_model():
    return os.environ.get("DEEPSEEK_MODEL") or get_setting("deepseek_model") or DEFAULT_MODEL


def model():
    return _resolve_model()


def configured():
    return bool(api_key())


def _request(payload, timeout=120):
    req = urllib.request.Request(
        base_url() + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + api_key(),
        },
    )
    return urllib.request.urlopen(req, timeout=timeout)


def complete(messages, max_tokens=2000, temperature=0.7, json_mode=False,
             model=None, timeout=240):
    """Non-streaming completion. Returns the assistant text, or raises AIError.

    `model` overrides the globally-configured model for this one call.
    `json_mode=True` requests structured JSON output (prompt must contain "json").
    """
    if not configured():
        raise AIAuthError("no_key")
    use_model = model or _resolve_model()
    payload = {
        "model": use_model,
        "messages": messages,
        "stream": False,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    for attempt in range(MAX_RETRIES):
        try:
            with _request(payload, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, dict):
                raise AIBadResponseError("non_object_response")
            choices = data.get("choices") or []
            if not choices:
                raise AIBadResponseError("empty_choices")
            content = (choices[0].get("message") or {}).get("content")
            return (content or "").strip()
        except AIBadResponseError:
            raise
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise AIAuthError("auth_%d" % e.code)
            if e.code == 429 or (500 <= e.code < 600):
                if attempt < MAX_RETRIES - 1:
                    time.sleep(RETRY_BACKOFF[attempt])
                    continue
                if e.code == 429:
                    raise AIRateLimitError("rate_limited")
                raise AIServerError("server_%d" % e.code)
            raise AIError("http_%d" % e.code)
        except (TimeoutError, ConnectionError, urllib.error.URLError):
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_BACKOFF[attempt])
                continue
            raise AITimeoutError("timeout")
        except json.JSONDecodeError:
            raise AIBadResponseError("bad_json")
    raise AITimeoutError("retries_exhausted")


def stream_chat(messages, max_tokens=2000, temperature=0.7, model=None):
    """Generator yielding text deltas from a streaming completion."""
    if not configured():
        raise AIAuthError("no_key")
    payload = {
        "model": model or _resolve_model(),
        "messages": messages,
        "stream": True,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    with _request(payload) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            choices = obj.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            piece = delta.get("content")
            if piece:
                yield piece


# --------------------------------------------------------------------------
# Vision (optional, configurable provider — text-only DeepSeek cannot see)
# --------------------------------------------------------------------------
def vision_configured():
    """True when a vision-capable provider is configured."""
    return bool(os.environ.get("VISION_API_KEY") or os.environ.get("OPENAI_API_KEY")
                or get_setting("vision_api_key"))


def _vision_api_key():
    return os.environ.get("VISION_API_KEY") or os.environ.get("OPENAI_API_KEY") \
        or get_setting("vision_api_key")


def _vision_model():
    return os.environ.get("VISION_MODEL") or get_setting("vision_model") or "gpt-4o-mini"


def _vision_base():
    return (os.environ.get("VISION_BASE_URL") or "https://api.openai.com/v1").rstrip("/")


def analyze_image(image_data_url, prompt, timeout=90):
    """Analyse an image (data URL) via a compatible vision model.

    Returns the model's text, or None if no vision provider is configured or
    the call fails. Never fabricates an analysis.
    """
    if not vision_configured():
        return None
    payload = {
        "model": _vision_model(),
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": image_data_url}},
        ]}],
        "max_tokens": 1200,
    }
    req = urllib.request.Request(
        _vision_base() + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + _vision_api_key()},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return (data["choices"][0]["message"]["content"] or "").strip()
