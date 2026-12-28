from datetime import date, timedelta
import os
import re
import time
from typing import Any, Dict, List, Optional

import requests

from src.data.connection import db
from src.engine.collector import BaseCollector


class GitHubAdapter(BaseCollector):
    """Collector for GitHub repositories with live API integration and graceful fallback."""

    def __init__(
        self,
        api_token: Optional[str] = None,
        max_retries: int = 2,
        include_private: bool = False,
    ):
        super().__init__("GitHub")
        self.base_url = "https://api.github.com/search/repositories"
        self.max_retries = max_retries
        self.include_private = include_private
        self.last_source = "idle"
        self.last_error: Optional[str] = None

        token = api_token if api_token is not None else os.environ.get("GITHUB_TOKEN")
        self.headers = {
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "TheWheel-Research-Engine/1.0",
        }
        if token:
            self.headers["Authorization"] = f"Bearer {token}"

    @staticmethod
    def _resolve_pushed_date(value: str) -> str:
        """Convert relative recency labels ('week', 'month', 'year') to GitHub ISO dates."""
        cleaned = str(value).strip().lower()
        prefix = ">=" if cleaned.startswith(">=") or not cleaned[0:1].isdigit() else ""
        token = cleaned.lstrip(">=<")
        today = date.today()
        offsets = {
            "week": timedelta(days=7),
            "month": timedelta(days=30),
            "year": timedelta(days=365),
        }
        if token in offsets:
            target = (today - offsets[token]).isoformat()
            return f">={target}"
        return f"{prefix}{token}" if prefix and not cleaned.startswith((">", "<")) else cleaned

    @staticmethod
    def _normalize_stars_filter(value: str) -> str:
        """Normalize numeric or operator-prefixed star thresholds."""
        cleaned = str(value).strip().replace("+", "")
        if cleaned.startswith((">", "<")):
            return cleaned
        return f">={cleaned}"

    def build_search_query(self, query: str, filters: Optional[Dict] = None) -> str:
        """Validate and assemble a GitHub search query string with qualifiers."""
        if not isinstance(query, str) or not query.strip():
            raise ValueError("Search query must be a non-empty string.")

        parts = [query.strip()]
        if filters:
            if filters.get("language"):
                parts.append(f"language:{str(filters['language']).strip()}")

            stars_val = filters.get("stars") or filters.get("minStars")
            if stars_val:
                parts.append(f"stars:{self._normalize_stars_filter(stars_val)}")

            pushed_val = filters.get("pushed") or filters.get("updated")
            if pushed_val:
                parts.append(f"pushed:{self._resolve_pushed_date(pushed_val)}")

            if filters.get("topic"):
                parts.append(f"topic:{str(filters['topic']).strip()}")

            for key, val in filters.items():
                if key.startswith("custom_") and str(val).strip():
                    parts.append(str(val).strip())

        assembled = " ".join(parts)
        if not self.include_private:
            assembled = re.sub(r"\bis:(?:private|internal)\b", "", assembled, flags=re.IGNORECASE)
            assembled = " ".join(assembled.split())
            if not re.search(r"\bis:public\b", assembled, flags=re.IGNORECASE):
                assembled = f"{assembled} is:public".strip()
        return assembled

    def search(self, query: str, filters: Optional[Dict] = None) -> List[Dict]:
        """Search GitHub for repositories matching the query and optional filters."""
        search_query = self.build_search_query(query, filters)
        limit_raw = filters.get("limit", 10) if filters else 10
        try:
            per_page = max(1, min(int(limit_raw), 100))
        except (TypeError, ValueError):
            per_page = 10

        params = {
            "q": search_query,
            "sort": "stars",
            "order": "desc",
            "per_page": per_page,
        }

        self.last_error = None
        for attempt in range(self.max_retries + 1):
            try:
                print(f"🔍 Searching GitHub API: {search_query}")
                response = requests.get(
                    self.base_url,
                    params=params,
                    headers=self.headers,
                    timeout=10,
                )

                if response.status_code in (403, 429):
                    self.last_error = f"GitHub API rate limit exceeded (HTTP {response.status_code})"
                    print(f"⚠️ {self.last_error}. Using cached/mock data.")
                    return self._get_mock_data(query, filters)

                if response.status_code >= 500 and attempt < self.max_retries:
                    time.sleep(0.5 * (2**attempt))
                    continue

                if response.status_code != 200:
                    self.last_error = f"GitHub API error {response.status_code}"
                    print(f"⚠️ {self.last_error}: {response.text[:200]}")
                    return self._get_mock_data(query, filters)

                data = response.json()
                items = data.get("items", [])
                if not self.include_private:
                    items = [item for item in items if not item.get("private")]
                self.last_source = "github_api"
                print(f"✅ Found {len(items)} repositories from GitHub API")
                return [self.extract_metadata(item) for item in items[:per_page]]

            except requests.exceptions.RequestException as exc:
                self.last_error = f"Network error accessing GitHub API: {exc}"
                if attempt < self.max_retries:
                    time.sleep(0.5 * (2**attempt))
                    continue
                print(f"⚠️ {self.last_error}")
                return self._get_mock_data(query, filters)
            except Exception as exc:
                self.last_error = f"Unexpected error: {exc}"
                print(f"⚠️ {self.last_error}")
                return self._get_mock_data(query, filters)

        return self._get_mock_data(query, filters)

    def _get_mock_data(self, query: str, filters: Optional[Dict] = None) -> List[Dict]:
        """Fallback mock data when the live GitHub API is unavailable or rate-limited."""
        self.last_source = "mock_fallback"
        print("🛠️ Using mock data as fallback")

        mock_projects = [
            {
                "name": "facebook/react",
                "url": "https://github.com/facebook/react",
                "description": "A declarative, efficient, and flexible JavaScript library for building user interfaces.",
                "stars": 220000,
                "author": "facebook",
                "language": "javascript",
                "topics": ["javascript", "react", "frontend"],
            },
            {
                "name": "vuejs/vue",
                "url": "https://github.com/vuejs/vue",
                "description": "Vue.js is a progressive, incrementally-adoptable JavaScript framework for building UI on the web.",
                "stars": 207000,
                "author": "vuejs",
                "language": "javascript",
                "topics": ["javascript", "vue", "frontend"],
            },
            {
                "name": "tensorflow/tensorflow",
                "url": "https://github.com/tensorflow/tensorflow",
                "description": "An Open Source Machine Learning Framework for Everyone",
                "stars": 185000,
                "author": "tensorflow",
                "language": "python",
                "topics": ["machine-learning", "tensorflow", "python"],
            },
            {
                "name": "pytorch/pytorch",
                "url": "https://github.com/pytorch/pytorch",
                "description": "Tensors and Dynamic neural networks in Python with strong GPU acceleration",
                "stars": 78000,
                "author": "pytorch",
                "language": "python",
                "topics": ["machine-learning", "pytorch", "python"],
            },
            {
                "name": "django/django",
                "url": "https://github.com/django/django",
                "description": "The Web framework for perfectionists with deadlines with ORM database and auth.",
                "stars": 76000,
                "author": "django",
                "language": "python",
                "topics": ["web", "django", "python"],
            },
            {
                "name": "expressjs/express",
                "url": "https://github.com/expressjs/express",
                "description": "Fast, unopinionated, minimalist web REST API framework for node.",
                "stars": 64000,
                "author": "expressjs",
                "language": "javascript",
                "topics": ["web", "express", "nodejs"],
            },
            {
                "name": "gin-gonic/gin",
                "url": "https://github.com/gin-gonic/gin",
                "description": "Gin is an HTTP web API framework written in Go (Golang).",
                "stars": 75000,
                "author": "gin-gonic",
                "language": "go",
                "topics": ["web", "gin", "golang"],
            },
            {
                "name": "scikit-learn/scikit-learn",
                "url": "https://github.com/scikit-learn/scikit-learn",
                "description": "scikit-learn: machine learning in Python",
                "stars": 58000,
                "author": "scikit-learn",
                "language": "python",
                "topics": ["machine-learning", "python", "scikit-learn"],
            },
        ]

        query_tokens = [tok for tok in query.lower().split() if len(tok) > 1]
        filtered = []
        for project in mock_projects:
            haystack = " ".join(
                [
                    project["name"].lower(),
                    project["description"].lower(),
                    " ".join(project["topics"]),
                ]
            )
            if query.lower() in haystack or any(tok in haystack for tok in query_tokens):
                if filters:
                    if filters.get("language") and project["language"] != str(filters["language"]).lower():
                        continue
                    stars_val = filters.get("stars") or filters.get("minStars")
                    if stars_val:
                        digits = str(stars_val).replace(">=", "").replace(">", "").replace("+", "").strip()
                        if digits.isdigit() and project["stars"] < int(digits):
                            continue
                filtered.append(self.extract_metadata(project))

        limit = int(filters.get("limit", 5)) if filters and filters.get("limit") else 5
        return filtered[: max(1, limit)]

    def extract_metadata(self, raw_data: Dict) -> Dict:
        """Map raw GitHub repository data to normalized project metadata."""
        owner = raw_data.get("owner")
        author = owner.get("login") if isinstance(owner, dict) else raw_data.get("author")
        stars = raw_data.get("stargazers_count")
        if stars is None:
            stars = raw_data.get("stars", 0)
        topics = raw_data.get("topics") or []
        return {
            "name": raw_data.get("full_name") or raw_data.get("name") or "unknown/unknown",
            "url": raw_data.get("html_url") or raw_data.get("url") or "",
            "description": raw_data.get("description") or "No description available",
            "stars": int(stars or 0),
            "author": author or "unknown",
            "language": str(raw_data.get("language") or "unknown").lower(),
            "topics": [str(t) for t in topics if t],
        }

    def save_to_graph(self, project_data: Dict, session: Any = None):
        """Persist project, author, and reconciled topic metadata to Neo4j (or in-memory store)."""
        query = """
        MERGE (p:Project {url: $url})
        SET p.name = $name,
            p.stars = $stars,
            p.description = $description,
            p.primary_language = $language

        MERGE (a:Author {username: $author})
        MERGE (a)-[:CREATED]->(p)

        WITH p
        OPTIONAL MATCH (p)-[old_rel:TAGGED_WITH]->(old_t:Topic)
        WHERE NOT old_t.name IN $topics
        DELETE old_rel

        WITH DISTINCT p
        FOREACH (topic IN $topics |
            MERGE (t:Topic {name: topic})
            MERGE (p)-[:TAGGED_WITH]->(t)
        )
        """
        params = {
            "url": project_data.get("url", ""),
            "name": project_data.get("name", ""),
            "stars": project_data.get("stars", 0),
            "description": project_data.get("description", ""),
            "language": project_data.get("language", ""),
            "author": project_data.get("author", "unknown"),
            "topics": project_data.get("topics", []),
        }
        if session is not None:
            session.run(query, **params)
        else:
            with db.get_session() as db_session:
                db_session.run(query, **params)


if __name__ == "__main__":
    adapter = GitHubAdapter()
    print("Testing live GitHub search...")
    results = adapter.search("web frameworks", {"language": "javascript", "limit": "3"})
    print(f"Found {len(results)} results (source={adapter.last_source}):")
    for res in results[:3]:
        print(f"- {res['name']} ({res['stars']} stars)")
