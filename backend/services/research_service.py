"""
Research service — live web search, source retrieval, evidence extraction.

Supports multiple search providers with graceful fallback.
"""
import re
import json
import logging
from datetime import datetime, timezone
from typing import Optional, Any, List, Dict
import httpx
from bs4 import BeautifulSoup

from backend.config import settings

logger = logging.getLogger(__name__)


def extract_json_from_llm(text: Optional[str]) -> Any:
    """
    Robustly extract and parse JSON from an LLM response.
    Handles:
    - Pure JSON
    - Markdown code blocks (```json ... ``` or ``` ...)
    - Conversational text preceding or following JSON
    - Outermost JSON array or object
    """
    if not text or not isinstance(text, str):
        return None
    cleaned = text.strip()

    # 1. Direct parse attempt
    try:
        return json.loads(cleaned)
    except Exception:
        pass

    # 2. Markdown block extraction (```json ... ``` or ``` ... ```)
    code_blocks = re.findall(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, re.IGNORECASE)
    for block in code_blocks:
        candidate = block.strip()
        try:
            return json.loads(candidate)
        except Exception:
            pass

    # 3. Find outermost array [ ... ]
    first_bracket = cleaned.find('[')
    last_bracket = cleaned.rfind(']')
    first_brace = cleaned.find('{')
    last_brace = cleaned.rfind('}')

    # If an array is the primary structure
    if first_bracket != -1 and last_bracket != -1 and (first_brace == -1 or first_bracket < first_brace):
        candidate = cleaned[first_bracket:last_bracket + 1]
        try:
            return json.loads(candidate)
        except Exception:
            pass

    # If an object is the primary structure (string-literal aware balanced scan first)
    from backend.services.code_validator import _extract_balanced_json_slice
    balanced_obj = _extract_balanced_json_slice(cleaned)
    if balanced_obj:
        try:
            return json.loads(balanced_obj)
        except Exception:
            pass

    if first_brace != -1 and last_brace != -1:
        candidate = cleaned[first_brace:last_brace + 1]
        try:
            return json.loads(candidate)
        except Exception:
            pass

    # Try array as secondary if object failed
    if first_bracket != -1 and last_bracket != -1:
        candidate = cleaned[first_bracket:last_bracket + 1]
        try:
            return json.loads(candidate)
        except Exception:
            pass

    return None

# ── Search Provider Implementations ──────────────────────────────────────────

async def search_google_custom(query: str, num_results: int = 10) -> list[dict]:
    """Search using Google Custom Search JSON API."""
    if not settings.SEARCH_API_KEY or not settings.SEARCH_ENGINE_ID:
        return []
    url = "https://www.googleapis.com/customsearch/v1"
    params = {
        "key": settings.SEARCH_API_KEY,
        "cx": settings.SEARCH_ENGINE_ID,
        "q": query,
        "num": min(num_results, 10),
    }
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(url, params=params)
        resp.raise_for_status()
        data = resp.json()
    results = []
    for item in data.get("items", []):
        results.append({
            "url": item.get("link", ""),
            "title": item.get("title", ""),
            "snippet": item.get("snippet", ""),
            "publisher": item.get("displayLink", ""),
        })
    return results


async def search_serper(query: str, num_results: int = 10) -> list[dict]:
    """Search using Serper.dev API."""
    api_key = settings.effective_serper_key
    if not api_key:
        return []
    url = "https://google.serper.dev/search"
    headers = {"X-API-KEY": api_key, "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(url, headers=headers, json={"q": query, "num": num_results})
        resp.raise_for_status()
        data = resp.json()
    results = []
    for item in data.get("organic", []):
        results.append({
            "url": item.get("link", ""),
            "title": item.get("title", ""),
            "snippet": item.get("snippet", ""),
            "publisher": item.get("domain", ""),
        })
    return results


async def search_brave(query: str, num_results: int = 10) -> list[dict]:
    """Search using Brave Search API."""
    api_key = settings.effective_brave_key
    if not api_key:
        return []
    url = "https://api.search.brave.com/res/v1/web/search"
    headers = {"Accept": "application/json", "X-Subscription-Token": api_key}
    params = {"q": query, "count": num_results}
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(url, headers=headers, params=params)
        resp.raise_for_status()
        data = resp.json()
    results = []
    for item in data.get("web", {}).get("results", []):
        results.append({
            "url": item.get("url", ""),
            "title": item.get("title", ""),
            "snippet": item.get("description", ""),
            "publisher": item.get("meta_url", {}).get("hostname", ""),
        })
    return results


# ── Provider Dispatch ────────────────────────────────────────────────────────

from backend.services.search_providers import (
    SearchDispatcher,
    safe_fetch_page_content,
    SearchResult,
    SearchDispatchResult,
)

SEARCH_PROVIDERS = {
    "google_custom": search_google_custom,
    "serper": search_serper,
    "brave": search_brave,
}


async def perform_web_search(query: str, num_results: int = 10) -> tuple[list[dict], str, bool]:
    """
    Execute web search using configured provider dispatcher with auto-failover.
    Returns: (results, provider_name, is_live)
    """
    dispatcher = SearchDispatcher()
    res = await dispatcher.search(query, num_results=num_results)
    is_live = (res.search_mode == "live" and len(res.results) > 0)
    provider_name = res.providers_attempted[-1] if res.providers_attempted else settings.SEARCH_PROVIDER
    return [r.to_dict() for r in res.results], provider_name, is_live


# ── Page Content Extraction ──────────────────────────────────────────────────

async def fetch_page_content(url: str, max_chars: int = 15000) -> dict:
    """Fetch and extract text content from a web page using hardened SSRF guard."""
    try:
        page = await safe_fetch_page_content(url)
        text = page.text_content
        if len(text) > max_chars:
            text = text[:max_chars] + "... [truncated]"
        return {
            "text": text,
            "title": page.title,
            "publication_date": None,
            "success": True,
        }
    except Exception as e:
        logger.warning(f"Failed to fetch {url} via SSRF guard: {e}")
        return {"text": "", "title": "", "publication_date": None, "success": False, "error": str(e)}


# ── AI Analysis ──────────────────────────────────────────────────────────────

from contextvars import ContextVar

_last_ai_status: ContextVar[Dict[str, Any]] = ContextVar(
    "last_ai_status",
    default={"status": "idle", "provider": None, "http_status": None, "detail": None},
)


def get_last_ai_status() -> Dict[str, Any]:
    """Return structured classification of the most recent AI provider invocation."""
    return dict(_last_ai_status.get())


def _set_ai_status(status: str, provider: Optional[str], http_status: Optional[int] = None, detail: Optional[str] = None) -> None:
    _last_ai_status.set({
        "status": status,
        "provider": provider,
        "http_status": http_status,
        "detail": detail,
    })


async def _call_google_ai_studio(prompt: str, sys_msg: Optional[str] = None, temperature: float = 0.3) -> Optional[str]:
    """Call Google AI Studio (Gemini) API directly via REST or via SDK."""
    api_key = settings.effective_google_api_key
    if not api_key:
        return None
    model_name = settings.GEMINI_MODEL or "gemini-2.0-flash"

    # 1. Direct HTTPS REST endpoint (zero extra SDK dependency, fast, robust)
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
        parts = []
        if sys_msg:
            parts.append({"text": f"System Directive: {sys_msg}\n\n"})
        parts.append({"text": prompt})
        payload = {
            "contents": [{"parts": parts}],
            "generationConfig": {"temperature": temperature, "maxOutputTokens": 8192},
        }
        async with httpx.AsyncClient(timeout=75.0) as client:
            res = await client.post(url, json=payload, headers={"Content-Type": "application/json"})
            if res.status_code == 200:
                data = res.json()
                candidates = data.get("candidates", [])
                if candidates:
                    content_parts = candidates[0].get("content", {}).get("parts", [])
                    if content_parts:
                        return content_parts[0].get("text", "")
            else:
                logger.warning(f"Google AI Studio REST call failed ({res.status_code}): {res.text[:200]}")
    except Exception as e:
        logger.warning(f"Google AI Studio REST call exception: {e}")

    # 2. Fallback to google.genai SDK if available
    try:
        from google import genai
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model=model_name,
            contents=f"{sys_msg}\n\n{prompt}" if sys_msg else prompt,
        )
        return response.text
    except Exception:
        pass

    # 3. Fallback to google.generativeai SDK if available
    try:
        import google.generativeai as gai
        gai.configure(api_key=api_key)
        model = gai.GenerativeModel(model_name)
        response = model.generate_content(f"{sys_msg}\n\n{prompt}" if sys_msg else prompt)
        return response.text
    except Exception:
        pass

    return None


async def analyze_with_ai(
    prompt: str,
    system_prompt: Optional[str] = None,
    temperature: float = 0.3,
    max_tokens: int = 2048,
    timeout_seconds: float = 90.0,
    json_mode: bool = False,
) -> Optional[str]:
    """Execute analysis via configured AI provider with retries, timeouts, and fallback."""
    if not settings.ai_configured:
        logger.warning("AI provider not configured")
        _set_ai_status("not_configured", settings.AI_PROVIDER, detail="No AI provider API key configured")
        return None

    from backend.services.ai_provider import invoke_ai_detailed

    bounded_max_tokens = max(128, min(int(max_tokens or 2048), 4096))
    result = await invoke_ai_detailed(
        prompt,
        system_prompt=system_prompt,
        temperature=temperature,
        max_tokens=bounded_max_tokens,
        timeout_seconds=timeout_seconds,
        json_mode=json_mode,
    )
    if result.ok:
        _set_ai_status("ok", result.provider, 200)
        return result.content

    if result.status_code in (401, 403):
        _set_ai_status("auth_error", result.provider, result.status_code, result.error)
    elif result.status_code == 402:
        _set_ai_status("credits_exhausted", result.provider, 402, result.error)
    elif result.status_code == 429:
        _set_ai_status("rate_limited", result.provider, 429, result.error)
    elif result.error_code == "AI_TIMEOUT":
        _set_ai_status("timeout", result.provider, None, result.error)
    elif result.error_code == "EMPTY_AI_RESPONSE":
        _set_ai_status("empty_response", result.provider, result.status_code, result.error)
    else:
        _set_ai_status("provider_error", result.provider, result.status_code, result.error)

    if settings.effective_google_api_key:
        google_res = await _call_google_ai_studio(prompt, sys_msg=system_prompt, temperature=temperature)
        if google_res:
            _set_ai_status("ok", "google", 200)
            return google_res
    return None


# ── Problem Extraction Prompt ────────────────────────────────────────────────

def build_analysis_prompt(query: str, sources: list[dict]) -> str:
    """Build a structured prompt for AI to extract problems from research sources."""
    source_text = ""
    for i, src in enumerate(sources, 1):
        source_text += f"\n--- Source {i}: {src.get('title', 'Unknown')} ---\n"
        source_text += f"URL: {src.get('url', '')}\n"
        source_text += f"Content: {src.get('text', src.get('snippet', ''))[:3000]}\n"

    return f"""You are a research analyst identifying real-world problems worth solving with technology.

Research Query: {query}

Sources found:
{source_text}

Analyze these sources and identify 3-5 distinct real-world problems. For each problem, provide a JSON array with objects containing:

1. "title": A clear problem statement (string)
2. "description": Detailed explanation of the problem (string)
3. "affected_users": Who is affected and estimated scale (string)
4. "existing_solutions": Current solutions and their limitations (string)
5. "solution_gaps": What's missing from current solutions (string)
6. "evidence_summary": Key evidence from the sources (string)
7. "claim_type": One of "verified_fact", "source_backed", "market_trend", "inference", "hypothesis"
8. "scores": An object with these exactly 6 canonical dimensions, each having "score" (0-10), "explanation", and "confidence" ("high"/"medium"/"low"):
   - "problem_severity": Seriousness of the user pain point and cost of inaction (weight 0.20)
   - "evidence_of_demand": Volume and reliability of real complaints and demand indicators (weight 0.20)
   - "market_opportunity": Overall commercial and user adoption headroom (weight 0.20)
   - "competition_intensity": Level of market crowdedness vs open gap (weight 0.15)
   - "feasibility": Technical deliverability as a web MVP (weight 0.15)
   - "differentiation_potential": Distinct architectural/UX leverage over generic tools (weight 0.10)
9. "evidence_gaps": Array of strings — what evidence is missing
10. "contradictions": Array of strings — any conflicting evidence found

IMPORTANT:
- Only cite information actually present in the sources
- Mark claims appropriately: don't label inferences as verified facts
- Identify evidence gaps honestly
- Do NOT invent statistics, market sizes, or quotes

Return ONLY a valid JSON array. No markdown, no explanation outside the JSON."""


def build_scoring_weights() -> dict:
    """Canonical 6-dimension scoring weights for opportunity evaluation."""
    return {
        "problem_severity": 0.20,
        "evidence_of_demand": 0.20,
        "market_opportunity": 0.20,
        "competition_intensity": 0.15,
        "feasibility": 0.15,
        "differentiation_potential": 0.10,
    }
