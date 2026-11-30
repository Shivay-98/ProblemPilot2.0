"""
ProblemPilot AI — Resilient AI Provider Gateway
Centralizes LLM invocations across OpenRouter, Google AI Studio, and Anthropic with:
- Configurable request timeouts & exponential backoff retries on transient failures (429/5xx/network).
- Explicit max_tokens control and finish_reason truncation telemetry.
- Safe credential handling (never logs or surfaces API keys).
- Automatic fallback to secondary configured providers when primary provider fails transiently.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import httpx

from backend.config import settings

logger = logging.getLogger(__name__)

TRANSIENT_HTTP_STATUSES = {408, 429, 500, 502, 503, 504}


@dataclass
class AICallResult:
    """Structured result from an LLM completion attempt."""
    content: Optional[str] = None
    provider: str = "none"
    model: str = ""
    finish_reason: Optional[str] = None
    truncated: bool = False
    attempts: int = 0
    error: Optional[str] = None
    error_code: Optional[str] = None
    status_code: Optional[int] = None
    usage: Dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return bool(self.content and self.content.strip())


def _is_valid_secret(value: Optional[str], placeholders: tuple[str, ...]) -> bool:
    if not value:
        return False
    cleaned = value.strip()
    return bool(cleaned and cleaned not in placeholders)


def _detect_finish_truncation(finish_reason: Optional[str]) -> bool:
    if not finish_reason:
        return False
    return finish_reason.lower() in ("length", "max_tokens", "max_output_tokens")


async def _call_openrouter_detailed(
    messages: List[Dict[str, str]],
    *,
    temperature: float = 0.3,
    max_tokens: int = 8192,
    timeout_seconds: float = 90.0,
    max_retries: int = 2,
    json_mode: bool = False,
    model: Optional[str] = None,
) -> AICallResult:
    api_key = settings.OPENROUTER_API_KEY
    if not _is_valid_secret(api_key, ("your-openrouter-api-key-here", "your_openrouter_api_key_here", "")):
        return AICallResult(provider="openrouter", error="OpenRouter API key not configured", error_code="NOT_CONFIGURED")

    target_model = model or settings.OPENROUTER_MODEL or "meta-llama/llama-3.3-70b-instruct"
    url = "https://openrouter.ai/api/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key.strip()}",
        "HTTP-Referer": "https://problempilot.ai",
        "X-Title": "ProblemPilot AI",
        "Content-Type": "application/json",
    }

    use_json_format = json_mode
    attempts = 0
    last_error = "OpenRouter request failed"
    last_code = "AI_PROVIDER_ERROR"
    last_status: Optional[int] = None

    for attempt in range(max_retries + 1):
        attempts += 1
        payload: Dict[str, Any] = {
            "model": target_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if use_json_format:
            payload["response_format"] = {"type": "json_object"}

        try:
            async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                resp = await client.post(url, headers=headers, json=payload)

            last_status = resp.status_code
            if resp.status_code == 200:
                data = resp.json()
                choices = data.get("choices") or []
                if choices:
                    choice = choices[0]
                    content = (choice.get("message") or {}).get("content") or ""
                    finish_reason = choice.get("finish_reason") or choice.get("native_finish_reason")
                    return AICallResult(
                        content=content,
                        provider="openrouter",
                        model=data.get("model") or target_model,
                        finish_reason=finish_reason,
                        truncated=_detect_finish_truncation(finish_reason),
                        attempts=attempts,
                        status_code=200,
                        usage=data.get("usage") or {},
                    )
                last_error = "OpenRouter returned empty choices"
                last_code = "EMPTY_AI_RESPONSE"
            elif resp.status_code == 400 and use_json_format:
                # Some OpenRouter models reject response_format={"type": "json_object"} — retry without it cleanly.
                logger.info("OpenRouter model %s rejected response_format=json_object (400); retrying without it.", target_model)
                use_json_format = False
                continue
            elif resp.status_code in (401, 402, 403):
                # Auth/billing errors are non-retryable on this key.
                last_error = f"OpenRouter authentication/billing error (HTTP {resp.status_code})"
                last_code = "AI_AUTH_ERROR" if resp.status_code != 402 else "AI_QUOTA_ERROR"
                logger.error("%s", last_error)
                break
            elif resp.status_code in TRANSIENT_HTTP_STATUSES:
                last_error = f"OpenRouter temporary error (HTTP {resp.status_code})"
                last_code = "AI_RATE_LIMITED" if resp.status_code == 429 else "AI_TRANSIENT_ERROR"
                logger.warning("%s (attempt %d/%d)", last_error, attempt + 1, max_retries + 1)
            else:
                last_error = f"OpenRouter error (HTTP {resp.status_code})"
                last_code = "AI_PROVIDER_ERROR"
                logger.error("OpenRouter returned status %s: %s", resp.status_code, resp.text[:250])
                break
        except httpx.TimeoutException as exc:
            last_error = f"OpenRouter request timed out after {timeout_seconds:.0f}s"
            last_code = "AI_TIMEOUT"
            logger.warning("%s (attempt %d/%d): %s", last_error, attempt + 1, max_retries + 1, exc)
        except httpx.RequestError as exc:
            last_error = f"OpenRouter network error: {type(exc).__name__}"
            last_code = "AI_NETWORK_ERROR"
            logger.warning("%s (attempt %d/%d): %s", last_error, attempt + 1, max_retries + 1, exc)
        except Exception as exc:
            last_error = f"Unexpected OpenRouter client failure: {type(exc).__name__}"
            last_code = "AI_CLIENT_ERROR"
            logger.error("Unexpected OpenRouter failure: %s", exc, exc_info=True)
            break

        if attempt < max_retries:
            await asyncio.sleep(min(4.0, 0.75 * (2 ** attempt)))

    return AICallResult(
        provider="openrouter",
        model=target_model,
        attempts=attempts,
        error=last_error,
        error_code=last_code,
        status_code=last_status,
    )


async def _call_google_detailed(
    prompt: str,
    sys_msg: Optional[str] = None,
    *,
    temperature: float = 0.3,
    max_tokens: int = 8192,
    timeout_seconds: float = 90.0,
    max_retries: int = 1,
    json_mode: bool = False,
) -> AICallResult:
    api_key = settings.effective_google_api_key
    if not _is_valid_secret(api_key, ("your-google-api-key-here", "")):
        return AICallResult(provider="google", error="Google API key not configured", error_code="NOT_CONFIGURED")

    model_name = settings.GEMINI_MODEL or "gemini-2.0-flash"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key.strip()}"
    parts = []
    if sys_msg:
        parts.append({"text": f"System Directive: {sys_msg}\n\n"})
    parts.append({"text": prompt})
    gen_cfg: Dict[str, Any] = {"temperature": temperature, "maxOutputTokens": max_tokens}
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"

    attempts = 0
    last_error = "Google AI Studio call failed"
    last_code = "AI_PROVIDER_ERROR"
    last_status: Optional[int] = None

    for attempt in range(max_retries + 1):
        attempts += 1
        try:
            async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                res = await client.post(
                    url,
                    json={"contents": [{"parts": parts}], "generationConfig": gen_cfg},
                    headers={"Content-Type": "application/json"},
                )
            last_status = res.status_code
            if res.status_code == 200:
                data = res.json()
                candidates = data.get("candidates") or []
                if candidates:
                    cand = candidates[0]
                    content_parts = (cand.get("content") or {}).get("parts") or []
                    text = "".join(str(p.get("text", "")) for p in content_parts if isinstance(p, dict))
                    finish_reason = cand.get("finishReason")
                    return AICallResult(
                        content=text,
                        provider="google",
                        model=model_name,
                        finish_reason=finish_reason,
                        truncated=_detect_finish_truncation(finish_reason),
                        attempts=attempts,
                        status_code=200,
                    )
                last_error = "Google AI Studio returned no candidates"
                last_code = "EMPTY_AI_RESPONSE"
            elif res.status_code == 400 and json_mode:
                gen_cfg.pop("responseMimeType", None)
                continue
            elif res.status_code in TRANSIENT_HTTP_STATUSES:
                last_error = f"Google AI Studio temporary error (HTTP {res.status_code})"
                last_code = "AI_TRANSIENT_ERROR"
            else:
                last_error = f"Google AI Studio error (HTTP {res.status_code})"
                last_code = "AI_PROVIDER_ERROR"
                break
        except httpx.TimeoutException:
            last_error = f"Google AI Studio timed out after {timeout_seconds:.0f}s"
            last_code = "AI_TIMEOUT"
        except Exception as exc:
            last_error = f"Google AI Studio error: {type(exc).__name__}"
            last_code = "AI_CLIENT_ERROR"
            break

        if attempt < max_retries:
            await asyncio.sleep(min(3.0, 0.75 * (2 ** attempt)))

    return AICallResult(
        provider="google",
        model=model_name,
        attempts=attempts,
        error=last_error,
        error_code=last_code,
        status_code=last_status,
    )


async def invoke_ai_detailed(
    prompt: str,
    system_prompt: Optional[str] = None,
    *,
    temperature: float = 0.3,
    max_tokens: int = 8192,
    timeout_seconds: float = 90.0,
    max_retries: int = 2,
    json_mode: bool = False,
) -> AICallResult:
    """
    Call the configured primary LLM provider with automatic retry and fallback across providers.
    Returns structured AICallResult carrying truncation, attempt count, and sanitized diagnostics.
    """
    if not settings.ai_configured:
        return AICallResult(
            provider="none",
            error="AI provider not configured",
            error_code="AI_NOT_CONFIGURED",
        )

    sys_msg = system_prompt or (
        "You are a principal software architect and engineering agent. "
        "Return complete, strictly formatted output without conversational filler or placeholders."
    )
    messages = [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": prompt},
    ]

    providers_order: List[str] = []
    if settings.AI_PROVIDER == "google" or (settings.effective_google_api_key and not settings.OPENROUTER_API_KEY):
        providers_order.append("google")
        if _is_valid_secret(settings.OPENROUTER_API_KEY, ("your-openrouter-api-key-here", "")):
            providers_order.append("openrouter")
    elif settings.AI_PROVIDER == "anthropic":
        providers_order.append("anthropic")
        if _is_valid_secret(settings.OPENROUTER_API_KEY, ("your-openrouter-api-key-here", "")):
            providers_order.append("openrouter")
        if settings.effective_google_api_key:
            providers_order.append("google")
    else:
        if _is_valid_secret(settings.OPENROUTER_API_KEY, ("your-openrouter-api-key-here", "")):
            providers_order.append("openrouter")
        if settings.effective_google_api_key:
            providers_order.append("google")

    last_result = AICallResult(provider="none", error="No AI provider available", error_code="AI_NOT_CONFIGURED")

    for provider in providers_order:
        if provider == "openrouter":
            res = await _call_openrouter_detailed(
                messages,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout_seconds=timeout_seconds,
                max_retries=max_retries,
                json_mode=json_mode,
            )
            if res.ok:
                return res
            last_result = res
        elif provider == "google":
            res = await _call_google_detailed(
                prompt,
                sys_msg,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout_seconds=timeout_seconds,
                max_retries=max(1, max_retries - 1),
                json_mode=json_mode,
            )
            if res.ok:
                return res
            last_result = res
        elif provider == "anthropic":
            try:
                import anthropic

                client = anthropic.AsyncAnthropic(api_key=settings.ANTHROPIC_API_KEY)
                response = await client.messages.create(
                    model="claude-sonnet-4-20250514",
                    max_tokens=max_tokens,
                    system=sys_msg,
                    messages=[{"role": "user", "content": prompt}],
                )
                text = response.content[0].text if response.content else ""
                stop_reason = getattr(response, "stop_reason", None)
                if text:
                    return AICallResult(
                        content=text,
                        provider="anthropic",
                        model="claude-sonnet-4-20250514",
                        finish_reason=stop_reason,
                        truncated=_detect_finish_truncation(stop_reason),
                        attempts=1,
                        status_code=200,
                    )
            except Exception as exc:
                last_result = AICallResult(
                    provider="anthropic",
                    error=f"Anthropic error: {type(exc).__name__}",
                    error_code="AI_PROVIDER_ERROR",
                    attempts=1,
                )

    return last_result
