import json
import os
import re
from typing import Dict, List, Optional

import requests

ALLOWED_COMPONENT_TYPES = {
    "Interface",
    "Storage",
    "Security",
    "Frontend",
    "DevOps",
    "Processing",
}

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
)

# Canonical keyword rules used as a deterministic fallback when Gemini is
# unavailable or disabled, and also referenced in the LLM prompt so components
# merge cleanly across repositories.
KEYWORD_RULES = [
    (
        ("neo4j", "graph database", "graphdb", "cypher"),
        {
            "name": "Graph Database",
            "type": "Storage",
            "description": "Graph database storage and traversal layer.",
        },
    ),
    (
        ("database", "postgres", "mysql", "sqlite", "mongodb", "redis", "orm", "sql"),
        {
            "name": "Database Layer",
            "type": "Storage",
            "description": "Persistent data storage or ORM layer.",
        },
    ),
    (
        ("auth", "oauth", "jwt", "rbac", "sso", "login", "security"),
        {
            "name": "Authentication System",
            "type": "Security",
            "description": "Identity, authentication, or access-control module.",
        },
    ),
    (
        (
            "ui",
            "d3",
            "viz",
            "visualiz",
            "frontend",
            "react",
            "vue",
            "svelte",
            "angular",
            "dashboard",
            "user interface",
        ),
        {
            "name": "User Interface",
            "type": "Frontend",
            "description": "Frontend or interactive data visualization layer.",
        },
    ),
    (
        ("api", "rest", "graphql", "flask", "fastapi", "express", "http"),
        {
            "name": "REST API",
            "type": "Interface",
            "description": "Web or HTTP API interface.",
        },
    ),
    (
        ("cli", "command line", "command-line", "terminal"),
        {
            "name": "Command Line Tool",
            "type": "Interface",
            "description": "Command-line interface for developer workflows.",
        },
    ),
    (
        ("docker", "kubernetes", "k8s", "container", "ci/cd", "helm", "terraform"),
        {
            "name": "Containerization",
            "type": "DevOps",
            "description": "Containerization, orchestration, or deployment automation.",
        },
    ),
    (
        (
            "machine learning",
            "deep learning",
            "neural",
            "transformer",
            "pytorch",
            "tensorflow",
            "scikit",
            "llm",
        ),
        {
            "name": "ML Engine",
            "type": "Processing",
            "description": "Machine learning or neural computation engine.",
        },
    ),
]


def _normalize_component_type(raw_type: str) -> str:
    """Normalize a raw category string into ALLOWED_COMPONENT_TYPES."""
    if not raw_type:
        return "Processing"
    cleaned = str(raw_type).strip()
    if cleaned in ALLOWED_COMPONENT_TYPES:
        return cleaned
    lower = cleaned.lower()
    for category in ALLOWED_COMPONENT_TYPES:
        if category.lower() == lower:
            return category
    mapping = {
        "api": "Interface",
        "cli": "Interface",
        "sdk": "Interface",
        "network": "Interface",
        "database": "Storage",
        "data": "Storage",
        "persistence": "Storage",
        "cache": "Storage",
        "auth": "Security",
        "ui": "Frontend",
        "visualization": "Frontend",
        "web": "Frontend",
        "infrastructure": "DevOps",
        "deployment": "DevOps",
        "ops": "DevOps",
        "ml": "Processing",
        "ai": "Processing",
        "compute": "Processing",
        "engine": "Processing",
        "backend": "Processing",
    }
    for key, category in mapping.items():
        if key in lower:
            return category
    return "Processing"


class ProjectAnalyzer:
    """Analyzer for project metadata to identify reusable components using Gemini AI with keyword fallback."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        api_url: Optional[str] = None,
        use_ai: bool = True,
        timeout: int = 15,
    ):
        self.api_key = api_key if api_key is not None else os.environ.get("GEMINI_API_KEY", "")
        self.model = model or os.environ.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
        self.api_url = api_url or os.environ.get("GEMINI_API_URL", DEFAULT_GEMINI_URL)
        self.use_ai = use_ai
        self.timeout = timeout
        self.last_extraction_mode = "idle"
        self.last_error: Optional[str] = None

    def extract_components(self, project_data: Dict) -> List[Dict]:
        """
        Extract reusable components from project metadata.
        Uses Gemini API when configured and enabled, falling back to deterministic
        keyword extraction on any failure or when offline.
        """
        if not isinstance(project_data, dict):
            self.last_extraction_mode = "empty"
            return []

        description = (project_data.get("description") or "").strip()
        topics = project_data.get("topics") or []
        if not description and not topics:
            self.last_extraction_mode = "empty"
            return []

        self.last_error = None
        if self.use_ai and self.api_key:
            try:
                components = self._extract_with_gemini(project_data)
                if components:
                    self.last_extraction_mode = "gemini"
                    return components
            except Exception as exc:
                self.last_error = str(exc)

        self.last_extraction_mode = "keyword_fallback"
        return self._extract_with_keywords(project_data)

    def _extract_with_gemini(self, project_data: Dict) -> List[Dict]:
        """Call Gemini's OpenAI-compatible chat completions API for structured JSON extraction."""
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        system_prompt = (
            "You are a software architecture analyst for 'The Wheel', a reusable-component "
            "landscape mapper. Extract 1 to 5 reusable architectural components from the "
            "given project metadata. Return ONLY valid JSON matching:\n"
            '{"components": [{"name": "Component Name", "type": "Category", "description": "Brief reuse rationale"}]}\n'
            "Allowed Category values: Interface, Storage, Security, Frontend, DevOps, Processing.\n"
            "When a component matches one of these standard architectural roles, prefer the exact "
            "canonical name so projects share component nodes cleanly: "
            "Graph Database, Database Layer, User Interface, REST API, Command Line Tool, "
            "Authentication System, Containerization, ML Engine."
        )
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": self.get_ai_extraction_prompt(project_data)},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.1,
        }

        response = requests.post(
            self.api_url,
            headers=headers,
            json=payload,
            timeout=self.timeout,
        )
        response.raise_for_status()
        body = response.json()
        content = body["choices"][0]["message"]["content"]
        return self._parse_ai_response(content)

    def _parse_ai_response(self, content: str) -> List[Dict]:
        """Parse and validate JSON component output from Gemini."""
        cleaned = content.strip()
        # Strip markdown code fences if present
        fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned)
        if fence_match:
            cleaned = fence_match.group(1).strip()

        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            raw_items = parsed.get("components", [])
        elif isinstance(parsed, list):
            raw_items = parsed
        else:
            return []

        seen = set()
        normalized: List[Dict] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()
            if not name:
                continue
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            normalized.append(
                {
                    "name": name,
                    "type": _normalize_component_type(item.get("type", "")),
                    "description": str(item.get("description", "")).strip()
                    or f"Reusable {name} component.",
                }
            )
        return normalized

    def _extract_with_keywords(self, project_data: Dict) -> List[Dict]:
        """Deterministic keyword-based component extraction fallback."""
        description = (project_data.get("description") or "").lower()
        topics = " ".join(str(t).lower() for t in (project_data.get("topics") or []))
        searchable = f"{description} {topics}".strip()

        components: List[Dict] = []
        seen = set()
        for keywords, info in KEYWORD_RULES:
            if any(self._keyword_matches(kw, searchable) for kw in keywords):
                if info["name"] not in seen:
                    seen.add(info["name"])
                    components.append(dict(info))

        return components

    @staticmethod
    def _keyword_matches(keyword: str, text: str) -> bool:
        """Match short tokens with word boundaries to avoid false substrings (e.g. 'ui' in 'build')."""
        if len(keyword) <= 3 and keyword.isalnum():
            return re.search(rf"\b{re.escape(keyword)}\b", text) is not None
        return keyword in text

    def get_ai_extraction_prompt(self, project_data: Dict) -> str:
        """Generate a structured prompt for Gemini AI to perform component extraction."""
        name = project_data.get("name") or "Unknown Project"
        description = project_data.get("description") or "No description provided"
        topics = project_data.get("topics") or []
        language = project_data.get("language") or "unknown"
        return (
            "Analyze the following software project and identify its core reusable "
            "components and architectural building blocks.\n\n"
            f"Project: {name}\n"
            f"Language: {language}\n"
            f"Description: {description}\n"
            f"Topics: {', '.join(str(t) for t in topics) if topics else 'none'}\n\n"
            "Return JSON matching:\n"
            '{"components": [{"name": "Component Name", "type": "Category", "description": "Why it is reusable"}]}'
        )

    def generate_pivot_recommendation(
        self,
        project_name: str,
        project_components: List[str],
        competitor_components: List[str],
        blue_oceans: List[Dict],
    ) -> Optional[str]:
        """Use Gemini to generate concise strategic pivot advice grounded in graph context."""
        if not (self.use_ai and self.api_key):
            return None

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        prompt = (
            f"Project: {project_name}\n"
            f"Current components: {', '.join(project_components) or 'none identified'}\n"
            f"Common competitor components: {', '.join(competitor_components) or 'none identified'}\n"
            f"Top Blue Ocean topics: {json.dumps(blue_oceans[:3])}\n\n"
            "In 2-3 concise sentences, recommend what reusable components to adopt and "
            "which underserved Blue Ocean opportunity to target."
        )
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": "You are a concise software product strategist.",
                },
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.3,
        }
        try:
            response = requests.post(
                self.api_url,
                headers=headers,
                json=payload,
                timeout=self.timeout,
            )
            response.raise_for_status()
            return response.json()["choices"][0]["message"]["content"].strip()
        except Exception:
            return None


if __name__ == "__main__":
    analyzer = ProjectAnalyzer()
    test_project = {
        "name": "The Wheel",
        "description": "A neo4j based tool with a d3 ui and auth system.",
        "topics": ["graph", "ai"],
    }
    comps = analyzer.extract_components(test_project)
    print(f"Mode: {analyzer.last_extraction_mode}")
    print(f"Extracted: {comps}")
