"""Small, sequential Wikipedia Action API retrieval for licensed corpus pilots."""
from datetime import datetime, timezone
from urllib.parse import quote

from bs4 import BeautifulSoup
import requests

from app.ge.search_provider import RetrievedDocument, SearchProviderError


class WikimediaSearchProvider:
    provider_id = "wikimedia"
    display_name = "Wikimedia Wikipedia corpus"
    license_name = "CC BY-SA 4.0 (Wikipedia text; page-specific notices may add terms)"
    license_url = "https://creativecommons.org/licenses/by-sa/4.0/"
    timeout_seconds = 30
    user_agent = "GEOResearchCollector/1.0 (+https://github.com/MelanthaChen/geo-engine)"

    def search(self, query: str, top_k: int = 5, *, hydrate: bool = False,
               language: str = "en") -> list[RetrievedDocument]:
        if hydrate:
            raise ValueError("Wikimedia retrieval leaves webpage capture to PolicyFetcher")
        if language not in {"en", "es"}:
            raise ValueError("Wikimedia pilot supports English or Spanish Wikipedia only")
        limit = min(max(int(top_k), 1), 5)
        endpoint = f"https://{language}.wikipedia.org/w/api.php"
        try:
            response = requests.get(endpoint, params={
                "action": "query", "list": "search", "srsearch": query,
                "srnamespace": 0, "srlimit": limit,
                "srprop": "snippet|timestamp|wordcount|size",
                "format": "json", "formatversion": 2, "maxlag": 1,
            }, headers={
                "User-Agent": self.user_agent,
                "Accept": "application/json",
            }, timeout=self.timeout_seconds)
        except requests.RequestException as exc:
            raise SearchProviderError(f"Wikimedia API request failed ({type(exc).__name__})") from exc
        if response.status_code == 429:
            raise SearchProviderError("Wikimedia API rate limit (HTTP 429)")
        if not response.ok:
            raise SearchProviderError(f"Wikimedia API returned HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise SearchProviderError("Wikimedia API returned invalid JSON") from exc
        rows = (payload.get("query") or {}).get("search") or []
        retrieved_at = datetime.now(timezone.utc)
        documents = []
        for rank, row in enumerate(rows[:limit], start=1):
            title = str(row.get("title") or "").strip()
            if not title:
                continue
            encoded_title = quote(title.replace(" ", "_"), safe="()!*'._~:-")
            url = f"https://{language}.wikipedia.org/wiki/{encoded_title}"
            history_url = f"https://{language}.wikipedia.org/w/index.php?title={quote(title, safe='')}&action=history"
            snippet = BeautifulSoup(str(row.get("snippet") or ""), "html.parser").get_text(" ", strip=True)
            documents.append(RetrievedDocument(
                rank=rank, title=title, url=url, plain_text="", snippet=snippet,
                retrieval_provider=self.provider_id, retrieved_at=retrieved_at,
                provider_metadata={
                    "page_id": row.get("pageid"),
                    "last_edited_at": row.get("timestamp"),
                    "word_count": row.get("wordcount"),
                    "indexed_size_bytes": row.get("size"),
                    "license": self.license_name,
                    "license_url": self.license_url,
                    "attribution_url": url,
                    "history_url": history_url,
                    "attribution_note": "Attribute Wikipedia contributors via the page/history URL; indicate local extraction and model-generated answer changes.",
                },
            ))
        return documents
