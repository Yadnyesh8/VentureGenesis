"""LLM client for OpenAI-compatible providers. No mock fallback.

Every reasoning agent calls a real model. Providers are tried in order and only those
with a key configured take part, so one free tier running dry moves on to the next:

    Groq -> OpenRouter -> Gemini -> Featherless

LLM_PROVIDER (env) or config.json "llm.provider" picks which one goes first. If no key
is set, or every candidate fails, an LLMError is raised and surfaced to the caller (the
UI shows the error). There is intentionally NO deterministic/mock substitute.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import deque
from typing import Any

import httpx

from app.core.config import get_config, get_prompt, settings

logger = logging.getLogger("venturegenesis.llm")

_WINDOW = 60.0
_calls: dict[Any, deque[float]] = {}
_lock = threading.Lock()


class LLMError(RuntimeError):
    pass


_last_good: tuple[str, str] | None = None

_ORDER = ["groq", "openrouter", "gemini", "featherless"]


def _all_providers() -> dict[str, dict[str, Any]]:
    """Every supported provider in one uniform shape.

    `rpm` is our own throttle, set to the free tier's per-minute cap. `account_quota`
    says whether limits cover the whole key (OpenRouter) or each model separately
    (Gemini, Groq), for both the throttle and a spent daily quota.
    `extras` are optional request fields, dropped if a model rejects them.
    """
    json_mode = {"response_format": {"type": "json_object"}}
    # These models think before answering and the thinking counts against
    # max_tokens, so keep it short or the JSON gets cut off.
    low_effort = {"reasoning_effort": "low"}
    feather = settings.FEATHERLESS_BASE_URL.rstrip("/")
    return {
        "gemini": {
            "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            "key": settings.GEMINI_API_KEY,
            "key_env": "GEMINI_API_KEY",
            "models": [settings.GEMINI_MODEL, "gemini-3.1-flash-lite", "gemini-flash-lite-latest"],
            "headers": {},
            "extras": {**json_mode, **low_effort},
            "rpm": settings.GEMINI_RPM,
            "account_quota": False,
        },
        "groq": {
            "url": "https://api.groq.com/openai/v1/chat/completions",
            "key": settings.GROQ_API_KEY,
            "key_env": "GROQ_API_KEY",
            # The free plan gives each model its own daily and per-minute allowance, so
            # three models is three times the budget.
            "models": [settings.GROQ_MODEL, "qwen/qwen3.8-27b", "openai/gpt-oss-20b"],
            "headers": {},
            "extras": {**json_mode, **low_effort},
            "rpm": settings.GROQ_RPM,
            "account_quota": False,
        },
        "openrouter": {
            "url": "https://openrouter.ai/api/v1/chat/completions",
            "key": settings.OPENROUTER_API_KEY,
            "key_env": "OPENROUTER_API_KEY",
            # openrouter/free routes to whichever free model is currently live, so
            # this does not go stale when individual ":free" models are withdrawn.
            "models": [settings.OPENROUTER_MODEL, "openrouter/free"],
            "headers": {"HTTP-Referer": "http://localhost:3000", "X-Title": "VENTUREGENESIS"},
            "extras": json_mode,
            "rpm": settings.OPENROUTER_RPM,
            "account_quota": True,
        },
        "featherless": {
            "url": f"{feather}/chat/completions",
            "key": settings.FEATHERLESS_API_KEY,
            "key_env": "FEATHERLESS_API_KEY",
            "models": [settings.FEATHERLESS_MODEL],
            "headers": {},
            "extras": {},  # doesn't take response_format; we parse tolerantly
            "rpm": 18,
            "account_quota": True,
        },
    }


def _providers() -> list[dict[str, Any]]:
    """Configured providers, preferred one first."""
    cfg = get_config().get("llm", {})
    preferred = (settings.LLM_PROVIDER or cfg.get("provider") or "groq").lower()
    names = sorted(_ORDER, key=lambda n: n != preferred)
    table = _all_providers()
    return [{"name": n, **table[n]} for n in names if table[n]["key"]]


def _candidates(providers: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
    """(provider, model) pairs to try. Ones with room in their per-minute budget come
    first, so a full one is only waited on when there is nowhere else to go. Among
    those, the most recently successful leads."""
    chain = [(p, m) for p in providers for m in dict.fromkeys(p["models"]) if m]
    chain.sort(key=lambda c: (_wait(*c) > 0, (c[0]["name"], c[1]) != _last_good))
    return chain


def _wait(provider: dict[str, Any], model: str, *, claim: bool = False) -> float:
    """Seconds until a request fits the per-minute budget; 0 means now. With `claim`,
    a free slot is taken."""
    key = provider["name"] if provider["account_quota"] else (provider["name"], model)
    with _lock:
        calls = _calls.setdefault(key, deque())
        now = time.monotonic()
        while calls and now - calls[0] > _WINDOW:
            calls.popleft()
        if len(calls) >= max(1, provider["rpm"]):
            return _WINDOW - (now - calls[0]) + 0.05
        if claim:
            calls.append(now)
        return 0.0


def _throttle(provider: dict[str, Any], model: str) -> None:
    while (wait := _wait(provider, model, claim=True)) > 0:
        logger.info("Rate-limit throttle (%s/%s): sleeping %.1fs", provider["name"], model, wait)
        time.sleep(wait)


# A per-DAY 429 will not clear by waiting, so that candidate is dropped for good.
# A per-MINUTE one clears in seconds and is worth a second pass. Providers spell the
# daily one differently: "free-models-per-day" (OpenRouter), "requests per day" (Groq),
# "...RequestsPerDayPerProject..." (Gemini). "Quota exceeded" is not a marker: Gemini
# uses that phrase for its per-minute limit too.
_DAILY_QUOTA_MARKERS = ("per-day", "per day", "perday", "daily limit")


def _is_daily_quota(body: str) -> bool:
    low = (body or "").lower()
    return any(marker in low for marker in _DAILY_QUOTA_MARKERS)


def _is_bad_key(status: int, body: str) -> bool:
    """Gemini answers an invalid key with 400 rather than 401."""
    return status in (401, 403) or (status == 400 and "api key" in body.lower())


def _extract_json(text: str) -> dict[str, Any]:
    """Parse a JSON object out of a model response (tolerant of prose/fences)."""
    text = (text or "").strip()
    text = re.sub(r"```(?:json)?|```", "", text).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
        # Smaller models sometimes wrap the object in a one-element list.
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
            return parsed[0]
    except Exception:
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if match:
            try:
                return json.loads(match.group(0))
            except Exception:
                pass
    raise LLMError(f"Model did not return valid JSON: {text[:200]}")


# Candidates known to be unusable, as (provider, model) -> (retry after, reason). Shared
# across calls: a board run makes about 32, and each would otherwise rediscover the same
# spent quota while waiting on the throttle.
_benched: dict[tuple[str, str], tuple[float, str]] = {}
_BENCH_SECONDS = 600.0


def _bench(provider: dict[str, Any], models: list[str], reason: str,
           seconds: float = _BENCH_SECONDS) -> None:
    until = time.monotonic() + seconds
    for m in models:
        _benched[(provider["name"], m)] = (until, reason)


_MAX_ATTEMPTS = 8  # hard cap so one logical call can't thrash for minutes
_RETRY_PAUSE = 8.0  # wait after a per-minute limit when the provider doesn't say how long
_MAX_PAUSE = 30.0


def _retry_after(resp: httpx.Response) -> float:
    try:
        return max(0.5, float(resp.headers["retry-after"]))
    except (KeyError, ValueError):
        return _RETRY_PAUSE


def _post(provider: dict[str, Any], payload: dict[str, Any]) -> httpx.Response:
    _throttle(provider, payload["model"])
    return httpx.post(
        provider["url"],
        json=payload,
        headers={
            "Authorization": f"Bearer {provider['key']}",
            "Content-Type": "application/json",
            **provider["headers"],
        },
        timeout=45,
    )


def complete(prompt: str, *, system: str | None = None, json_mode: bool = True) -> dict[str, Any]:
    """Run a chat completion on the first provider that answers and return parsed JSON."""
    global _last_good
    providers = _providers()
    if not providers:
        raise LLMError(
            "No AI provider key is configured. Set GROQ_API_KEY on the backend "
            "(free key: https://console.groq.com/keys)."
        )

    cfg = get_config().get("llm", {})
    messages = [
        {"role": "system", "content": system or get_prompt("system_base")},
        {"role": "user", "content": prompt},
    ]

    errors: dict[str, str] = {}  # last failure per candidate, for the final message
    attempts = 0
    for pass_no in range(2):
        pauses: list[float] = []  # how long until each rate-limited candidate frees up
        for provider, model in _candidates(providers):
            cand = (provider["name"], model)
            label = f"{cand[0]}/{model}"
            until, reason = _benched.get(cand, (0.0, ""))
            if time.monotonic() < until:
                errors[label] = reason
                pauses.append(until - time.monotonic())
                continue
            if attempts >= _MAX_ATTEMPTS:
                break
            attempts += 1
            payload = {
                "model": model,
                "messages": messages,
                "temperature": cfg.get("temperature", 0.4),
                "max_tokens": cfg.get("max_tokens", 2048),
            }
            extras = {k: v for k, v in provider["extras"].items()
                      if json_mode or k != "response_format"}
            try:
                resp = _post(provider, {**payload, **extras})
                if resp.status_code == 400 and extras and not _is_bad_key(400, resp.text):
                    # Usually a model that rejects an optional field; the prompt asks
                    # for JSON anyway, so try once more without them.
                    resp = _post(provider, payload)
            except httpx.HTTPError as exc:
                errors[label] = f"request failed/slow: {exc}"
                continue

            if resp.status_code != 200:
                errors[label] = f"{resp.status_code} {resp.text[:160]}"
                if _is_bad_key(resp.status_code, resp.text):
                    # Every model behind the key fails the same way.
                    errors[label] = f"provider rejected the API key ({provider['key_env']})"
                    _bench(provider, provider["models"], errors[label])
                elif resp.status_code == 429 and _is_daily_quota(resp.text):
                    errors[label] = "daily free quota used up"
                    _bench(provider, provider["models"] if provider["account_quota"] else [model],
                           errors[label])
                elif resp.status_code == 429:
                    pauses.append(_retry_after(resp))
                    _bench(provider, [model], "rate limited, try again in a minute", pauses[-1])
                elif resp.status_code == 404:
                    _bench(provider, [model], errors[label])  # model withdrawn
                continue

            try:
                text = resp.json()["choices"][0]["message"]["content"]
                parsed = _extract_json(text)
            except (ValueError, KeyError, IndexError, TypeError):
                errors[label] = f"unexpected response: {resp.text[:120]}"
                continue
            except LLMError as exc:
                # Models occasionally emit malformed JSON; retry (non-deterministic).
                errors[label] = str(exc)
                continue
            _last_good = cand
            return parsed
        # Nothing answered. If a rate limit clears soon, wait it out and go again.
        if pass_no == 0 and pauses and min(pauses) <= _MAX_PAUSE:
            time.sleep(min(pauses) + 0.1)

    detail = "; ".join(f"{k}: {v}" for k, v in errors.items())
    raise LLMError(f"No AI model could answer. {detail[:600]}")


def mode() -> str:
    providers = _providers()
    if providers:
        return f"{providers[0]['name']}:{providers[0]['models'][0]}"
    return "unconfigured"
