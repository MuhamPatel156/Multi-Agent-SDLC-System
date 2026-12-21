"""Optional, centralized web search adapter for SDLC research & customer lookups.

Security guardrails:
- Defaults to ``disabled`` so no outbound network calls or paid API usage occur
  unless the operator explicitly configures WEB_SEARCH_PROVIDER and key.
- Supports ``mock`` (deterministic offline tests), ``tavily``, ``brave``, ``serper``.
- API keys are never logged, echoed, or returned to callers.
- All returned snippets are flagged ``untrusted_data: True`` per AGENTS.md.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from multi_agent_sdlc.core.settings import get_settings

SUPPORTED_PROVIDERS = {"disabled", "mock", "tavily", "brave", "serper"}


class WebSearchError(RuntimeError):
    """Sanitized error raised when a web search call cannot complete."""


@dataclass(frozen=True)
class SearchResultItem:
    title: str
    url: str
    snippet: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "title": self.title[:240],
            "url": self.url[:1000],
            "snippet": self.snippet[:600],
            "untrusted_data": True,
        }


def get_search_status() -> dict[str, Any]:
    s = get_settings()
    provider = (s.web_search_provider or "disabled").strip().lower()
    if provider not in SUPPORTED_PROVIDERS:
        provider = "disabled"
    has_key = bool((s.web_search_api_key or "").strip())
    enabled = provider == "mock" or (provider != "disabled" and has_key)
    return {
        "provider": provider,
        "configured": has_key if provider not in {"disabled", "mock"} else provider == "mock",
        "enabled": enabled,
        "supported_providers": sorted(SUPPORTED_PROVIDERS),
    }


def perform_web_search(query: str, *, max_results: int = 5) -> dict[str, Any]:
    clean_query = (query or "").strip()
    if not clean_query or len(clean_query) > 400:
        raise WebSearchError("Search query must be between 1 and 400 characters.")
    bounded = max(1, min(int(max_results), 10))
    s = get_settings()
    provider = (s.web_search_provider or "disabled").strip().lower()
    api_key = (s.web_search_api_key or "").strip()
    timeout = max(2, min(int(s.web_search_timeout_seconds or 10), 25))

    if provider == "disabled":
        return {
            "provider": "disabled",
            "query": clean_query,
            "results": [],
            "message": (
                "Web search is disabled. Set WEB_SEARCH_PROVIDER (tavily, brave, serper, or mock) "
                "and WEB_SEARCH_API_KEY in .env to enable live search."
            ),
        }

    if provider == "mock":
        items = [
            SearchResultItem(
                title=f"Reference architecture for {clean_query}",
                url="https://example.invalid/docs/architecture",
                snippet=(
                    f"Mock deterministic search result for '{clean_query}'. "
                    "Replace WEB_SEARCH_PROVIDER=mock with tavily/brave/serper for live results."
                ),
            )
            for _ in range(min(2, bounded))
        ]
        return {
            "provider": "mock",
            "query": clean_query,
            "results": [i.as_dict() for i in items],
            "untrusted_data": True,
        }

    if provider not in SUPPORTED_PROVIDERS:
        raise WebSearchError(f"Unsupported WEB_SEARCH_PROVIDER: {provider}")
    if not api_key:
        raise WebSearchError(
            f"WEB_SEARCH_API_KEY is required when WEB_SEARCH_PROVIDER={provider}."
        )

    try:
        with httpx.Client(timeout=timeout) as client:
            if provider == "tavily":
                resp = client.post(
                    "https://api.tavily.com/search",
                    json={"api_key": api_key, "query": clean_query, "max_results": bounded},
                )
                resp.raise_for_status()
                raw_results = resp.json().get("results") or []
                items = [
                    SearchResultItem(
                        title=str(r.get("title", "")),
                        url=str(r.get("url", "")),
                        snippet=str(r.get("content", "")),
                    )
                    for r in raw_results[:bounded]
                    if isinstance(r, dict)
                ]
            elif provider == "brave":
                resp = client.get(
                    "https://api.search.brave.com/res/v1/web/search",
                    params={"q": clean_query, "count": bounded},
                    headers={"X-Subscription-Token": api_key, "Accept": "application/json"},
                )
                resp.raise_for_status()
                raw_results = ((resp.json().get("web") or {}).get("results")) or []
                items = [
                    SearchResultItem(
                        title=str(r.get("title", "")),
                        url=str(r.get("url", "")),
                        snippet=str(r.get("description", "")),
                    )
                    for r in raw_results[:bounded]
                    if isinstance(r, dict)
                ]
            else:  # serper
                resp = client.post(
                    "https://google.serper.dev/search",
                    json={"q": clean_query, "num": bounded},
                    headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
                )
                resp.raise_for_status()
                raw_results = resp.json().get("organic") or []
                items = [
                    SearchResultItem(
                        title=str(r.get("title", "")),
                        url=str(r.get("link", "")),
                        snippet=str(r.get("snippet", "")),
                    )
                    for r in raw_results[:bounded]
                    if isinstance(r, dict)
                ]
    except httpx.HTTPError as exc:
        raise WebSearchError(f"Web search provider request failed ({type(exc).__name__}).") from exc

    return {
        "provider": provider,
        "query": clean_query,
        "results": [i.as_dict() for i in items],
        "untrusted_data": True,
    }
