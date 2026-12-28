import json
import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest
import requests

from src.data.connection import db
from src.data.exporter import export_landscape_to_json, validate_graph_data
from src.engine.analyzer import ALLOWED_COMPONENT_TYPES, ProjectAnalyzer
from src.engine.github_adapter import GitHubAdapter
from src.engine.strategy import StrategyAdvisor
from src.main import link_components_to_project, run_research
from wheel_mcp_server import WheelMCPServer


@pytest.fixture(autouse=True)
def reset_mock_db():
    """Ensure every test starts with a clean in-memory graph store."""
    db.connect("mock")
    db.reset()
    yield
    db.reset()


# =============================================================================
# 1. Gemini AI Analyzer & Fallback Tests
# =============================================================================
class TestProjectAnalyzer:
    def test_gemini_structured_json_extraction(self):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "components": [
                                    {
                                        "name": "Graph Database",
                                        "type": "Storage",
                                        "description": "Neo4j graph engine",
                                    },
                                    {
                                        "name": "Graph Database",  # duplicate should be deduplicated
                                        "type": "Storage",
                                        "description": "Duplicate entry",
                                    },
                                    {
                                        "name": "Custom Viz",
                                        "type": "Web Visualization",  # should normalize to Frontend
                                        "description": "Interactive D3 frontend",
                                    },
                                ]
                            }
                        )
                    }
                }
            ]
        }

        analyzer = ProjectAnalyzer(api_key="test-key", use_ai=True)
        with patch("src.engine.analyzer.requests.post", return_value=mock_response) as mock_post:
            comps = analyzer.extract_components(
                {
                    "name": "demo/repo",
                    "description": "Neo4j storage with interactive visualization",
                    "topics": ["neo4j", "d3"],
                }
            )

        assert mock_post.called
        assert analyzer.last_extraction_mode == "gemini"
        assert len(comps) == 2
        assert comps[0]["name"] == "Graph Database"
        assert comps[0]["type"] == "Storage"
        assert comps[1]["name"] == "Custom Viz"
        assert comps[1]["type"] == "Frontend"
        assert all(c["type"] in ALLOWED_COMPONENT_TYPES for c in comps)

    def test_gemini_markdown_fenced_json_is_parsed(self):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": '```json\n{"components": [{"name": "REST API", "type": "Interface", "description": "Flask API"}]}\n```'
                    }
                }
            ]
        }
        analyzer = ProjectAnalyzer(api_key="test-key", use_ai=True)
        with patch("src.engine.analyzer.requests.post", return_value=mock_response):
            comps = analyzer.extract_components({"name": "x", "description": "Flask API"})
        assert analyzer.last_extraction_mode == "gemini"
        assert comps == [
            {"name": "REST API", "type": "Interface", "description": "Flask API"}
        ]

    def test_fallback_to_keywords_on_gemini_failure(self):
        analyzer = ProjectAnalyzer(api_key="test-key", use_ai=True)
        with patch(
            "src.engine.analyzer.requests.post",
            side_effect=requests.exceptions.Timeout("timed out"),
        ):
            comps = analyzer.extract_components(
                {
                    "name": "Graph Master",
                    "description": "A tool that uses neo4j for storage and d3 for viz.",
                    "topics": [],
                }
            )
        assert analyzer.last_extraction_mode == "keyword_fallback"
        assert analyzer.last_error is not None
        names = {c["name"] for c in comps}
        assert "Graph Database" in names
        assert "User Interface" in names

    def test_empty_input_skips_network_call(self):
        analyzer = ProjectAnalyzer(api_key="test-key", use_ai=True)
        with patch("src.engine.analyzer.requests.post") as mock_post:
            assert analyzer.extract_components({"description": "   ", "topics": []}) == []
        mock_post.assert_not_called()

    def test_word_boundary_prevents_false_ui_match(self):
        analyzer = ProjectAnalyzer(api_key="", use_ai=False)
        comps = analyzer.extract_components(
            {"name": "builder", "description": "A fast build system for C++", "topics": []}
        )
        assert "User Interface" not in {c["name"] for c in comps}


# =============================================================================
# 2. GitHub Adapter Tests
# =============================================================================
class TestGitHubAdapter:
    def test_rejects_empty_query(self):
        adapter = GitHubAdapter()
        with pytest.raises(ValueError):
            adapter.search("   ")

    def test_normalizes_filters_and_dates(self):
        adapter = GitHubAdapter()
        q = adapter.build_search_query(
            "web frameworks",
            {
                "language": "python",
                "minStars": "1000",
                "updated": "month",
                "topic": "api",
                "custom_0": "license:mit",
            },
        )
        assert "web frameworks" in q
        assert "language:python" in q
        assert "stars:>=1000" in q
        assert "pushed:>=20" in q  # ISO YYYY-MM-DD date
        assert "topic:api" in q
        assert "license:mit" in q

    def test_extract_metadata_handles_null_fields(self):
        adapter = GitHubAdapter()
        meta = adapter.extract_metadata(
            {
                "full_name": "org/repo",
                "html_url": "https://github.com/org/repo",
                "description": None,
                "stargazers_count": None,
                "owner": None,
                "language": None,
                "topics": None,
            }
        )
        assert meta["name"] == "org/repo"
        assert meta["description"] == "No description available"
        assert meta["stars"] == 0
        assert meta["author"] == "unknown"
        assert meta["language"] == "unknown"
        assert meta["topics"] == []

    def test_rate_limit_falls_back_gracefully(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.text = "API rate limit exceeded"

        adapter = GitHubAdapter(max_retries=0)
        with patch("src.engine.github_adapter.requests.get", return_value=mock_resp):
            results = adapter.search("machine learning", {"limit": 2})

        assert adapter.last_source == "mock_fallback"
        assert 1 <= len(results) <= 2


# =============================================================================
# 3. Graph Store, Deduplication, Blue Ocean Strategy & Exporter Tests
# =============================================================================
class TestGraphAndStrategy:
    def _seed_sample_graph(self):
        adapter = GitHubAdapter()
        projects = [
            {
                "name": "org/proj-a",
                "url": "https://github.com/org/proj-a",
                "description": "Fast REST API",
                "stars": 1000,
                "author": "org",
                "language": "python",
                "topics": ["web-api", "emerging-ai"],
                "components": [{"name": "REST API", "type": "Interface", "description": "HTTP API"}],
            },
            {
                "name": "org/proj-b",
                "url": "https://github.com/org/proj-b",
                "description": "Another REST API with Auth",
                "stars": 800,
                "author": "org2",
                "language": "python",
                "topics": ["web-api", "emerging-ai"],
                "components": [
                    {"name": "REST API", "type": "Interface", "description": "HTTP API"},
                    {"name": "Authentication System", "type": "Security", "description": "Auth"},
                ],
            },
            {
                "name": "org/proj-c",
                "url": "https://github.com/org/proj-c",
                "description": "Experimental emerging AI agent",
                "stars": 500,
                "author": "org3",
                "language": "python",
                "topics": ["emerging-ai"],
                "components": [],
            },
        ]
        for proj in projects:
            adapter.save_to_graph(proj)
            link_components_to_project(proj)

    def test_component_deduplication_and_relationships(self):
        self._seed_sample_graph()
        full = db.mock_store.to_graph_dict(include_all_types=True)
        comp_nodes = [n for n in full["nodes"] if n["type"] == "Component"]
        assert len(comp_nodes) == 2  # REST API deduplicated + Authentication System

        rest_api_id = next(n["id"] for n in comp_nodes if n["name"] == "REST API")
        uses_rest = [l for l in full["links"] if l["type"] == "USES" and l["target"] == rest_api_id]
        assert len(uses_rest) == 2  # Linked to both proj-a and proj-b

        rel_types = {l["type"] for l in full["links"]}
        assert {"CREATED", "USES", "TAGGED_WITH"}.issubset(rel_types)

    def test_blue_ocean_calculation_and_ranking(self):
        self._seed_sample_graph()
        advisor = StrategyAdvisor()
        oceans = advisor.identify_blue_oceans(min_projects=2, limit=5)

        assert len(oceans) == 2
        # emerging-ai: 3 projects, 2 distinct components -> 3 / (2 + 1) = 1.0
        # web-api: 2 projects, 2 distinct components -> 2 / (2 + 1) = 0.6667
        assert oceans[0]["topic"] == "emerging-ai"
        assert oceans[0]["project_count"] == 3
        assert oceans[0]["component_count"] == 2
        assert oceans[0]["blue_ocean_score"] == pytest.approx(1.0, rel=1e-3)

        assert oceans[1]["topic"] == "web-api"
        assert oceans[1]["blue_ocean_score"] == pytest.approx(2 / 3, rel=1e-3)
        assert all("insight" in o and o["insight"] for o in oceans)

    def test_propose_pivots_uses_graph_context(self):
        self._seed_sample_graph()
        advisor = StrategyAdvisor()
        advice = advisor.propose_pivots("org/proj-a")
        assert "Authentication System" in advice
        assert "emerging-ai" in advice

    def test_neo4j_connection_failure_falls_back_to_mock(self):
        with patch("src.data.connection.GraphDatabase.driver", side_effect=RuntimeError("refused")):
            mode = db.connect("bolt://127.0.0.1:7687", "neo4j", "badpass", fallback_to_mock=True)
        assert mode == "mock"
        assert db.mock_mode is True
        assert db.last_error is not None

    def test_export_validates_and_filters_invalid_records(self, tmp_path):
        validated = validate_graph_data(
            raw_nodes=[
                {"id": 1, "name": "proj-1", "type": "Project", "url": "https://example.com"},
                {"id": 2, "name": "REST API", "type": "Component"},
                {"id": None, "name": "bad", "type": "Project"},
                {"id": 3, "name": "", "type": "Component"},
            ],
            raw_links=[
                {"source": 1, "target": 2, "type": "USES"},
                {"source": 1, "target": 2, "type": "USES"},  # duplicate
                {"source": 1, "target": None, "type": "USES"},  # null target
                {"source": 1, "target": 999, "type": "USES"},  # dangling target
            ],
        )
        assert len(validated["nodes"]) == 2
        assert validated["links"] == [{"source": 1, "target": 2, "type": "USES"}]

        self._seed_sample_graph()
        out_file = tmp_path / "data.js"
        exported = export_landscape_to_json(str(out_file))
        content = out_file.read_text(encoding="utf-8")
        assert content.startswith("const graphData = ")
        parsed = json.loads(content.removeprefix("const graphData = ").rstrip(";\n"))
        assert len(parsed["nodes"]) == len(exported["nodes"]) == 5  # 3 projects + 2 components
        assert len(parsed["links"]) == 3  # 3 USES links


# =============================================================================
# 4. Flask API, MCP Server & End-to-End Pipeline Tests
# =============================================================================
class TestInterfacesAndE2E:
    def test_flask_api_endpoints(self):
        import api_server

        client = api_server.app.test_client()

        # Root serves HTML UI
        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert b"The Wheel" in root_resp.data

        # Health check
        health = client.get("/api/health").get_json()
        assert health["status"] == "healthy"
        assert "db_mode" in health
        assert "gemini_configured" in health

        # Missing query returns 400
        bad = client.post("/api/search", json={"query": ""})
        assert bad.status_code == 400

        # Search endpoint (mocked GitHub fallback, deterministic keywords)
        with patch.object(
            GitHubAdapter,
            "search",
            return_value=[
                {
                    "name": "django/django",
                    "url": "https://github.com/django/django",
                    "description": "Web framework with ORM database and auth.",
                    "stars": 76000,
                    "author": "django",
                    "language": "python",
                    "topics": ["web", "python"],
                },
                {
                    "name": "pallets/flask",
                    "url": "https://github.com/pallets/flask",
                    "description": "Lightweight web REST API framework.",
                    "stars": 67000,
                    "author": "pallets",
                    "language": "python",
                    "topics": ["web", "python"],
                },
            ],
        ):
            resp = client.post(
                "/api/search",
                json={"query": "python web", "filters": {"limit": 2}, "use_ai": False},
            )

        assert resp.status_code == 200
        payload = resp.get_json()
        assert payload["total_projects"] == 2
        assert payload["ai_mode"] == "keyword_fallback"
        assert len(payload["nodes"]) >= 4  # 2 projects + extracted components
        assert len(payload["links"]) >= 2
        assert len(payload["blue_oceans"]) >= 1

        # Blue oceans endpoint reflects persisted graph
        bo_resp = client.get("/api/blue-oceans")
        assert bo_resp.status_code == 200
        assert len(bo_resp.get_json()["opportunities"]) >= 1

        # Pivot endpoint
        pivot_resp = client.post("/api/pivot", json={"project_name": "pallets/flask", "use_ai": False})
        assert pivot_resp.status_code == 200
        assert "Pivot Strategy for pallets/flask" in pivot_resp.get_json()["strategy"]

    def test_mcp_protocol_and_clean_stdout(self):
        server = WheelMCPServer()
        init_res = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init_res["result"]["serverInfo"]["name"] == "the-wheel"

        tools_res = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = [t["name"] for t in tools_res["result"]["tools"]]
        assert "research_landscape" in tool_names
        assert "propose_pivot" in tool_names

        # Verify subprocess emits ONLY valid JSON-RPC on stdout (logs go to stderr)
        req_line = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "research_landscape",
                    "arguments": {"query": "web frameworks", "limit": 2, "use_ai": False},
                },
            }
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = "."
        proc = subprocess.run(
            [sys.executable, "wheel_mcp_server.py"],
            input=req_line + "\n",
            text=True,
            capture_output=True,
            timeout=30,
            env=env,
        )
        assert proc.returncode == 0
        stdout_lines = [l for l in proc.stdout.splitlines() if l.strip()]
        assert len(stdout_lines) == 1
        parsed = json.loads(stdout_lines[0])
        assert parsed["id"] == 3
        assert not parsed["result"].get("isError")
        assert "Competitive Landscape: web frameworks" in parsed["result"]["content"][0]["text"]

    def test_end_to_end_run_research(self, tmp_path):
        out_path = tmp_path / "landscape.js"
        with patch.object(
            GitHubAdapter,
            "search",
            return_value=[
                {
                    "name": "neo4j/neo4j",
                    "url": "https://github.com/neo4j/neo4j",
                    "description": "Neo4j graph database with REST API",
                    "stars": 13000,
                    "author": "neo4j",
                    "language": "java",
                    "topics": ["graph", "database"],
                },
                {
                    "name": "dgraph-io/dgraph",
                    "url": "https://github.com/dgraph-io/dgraph",
                    "description": "Distributed graph database with GraphQL API",
                    "stars": 20000,
                    "author": "dgraph-io",
                    "language": "go",
                    "topics": ["graph", "database"],
                },
            ],
        ):
            summary = run_research(
                "graph database",
                limit=2,
                use_ai=False,
                export_path=str(out_path),
                reset_store=True,
            )

        assert summary["total_projects"] == 2
        assert summary["db_mode"] == "mock"
        assert len(summary["blue_oceans"]) == 2
        assert out_path.exists()


# =============================================================================
# 5. Regression Tests for PR #2 Devin Review Findings
# =============================================================================
class TestDevinReviewRegressions:
    def test_lowercase_gemini_categories_are_preserved(self):
        from src.engine.analyzer import _normalize_component_type

        assert _normalize_component_type("security") == "Security"
        assert _normalize_component_type("storage") == "Storage"
        assert _normalize_component_type("frontend") == "Frontend"
        assert _normalize_component_type("interface") == "Interface"
        assert _normalize_component_type("devops") == "DevOps"
        assert _normalize_component_type("processing") == "Processing"

    def test_github_adapter_enforces_public_only_by_default(self):
        adapter = GitHubAdapter(api_token="ghp_secret_token")
        query = adapter.build_search_query(
            "internal tools is:private",
            {"custom_0": "is:private", "language": "python"},
        )
        assert "is:public" in query
        assert "is:private" not in query.lower()

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "items": [
                {
                    "full_name": "acme/secret-repo",
                    "html_url": "https://github.com/acme/secret-repo",
                    "description": "Private repo",
                    "stargazers_count": 5,
                    "owner": {"login": "acme"},
                    "language": "Python",
                    "topics": ["internal"],
                    "private": True,
                },
                {
                    "full_name": "acme/public-repo",
                    "html_url": "https://github.com/acme/public-repo",
                    "description": "Public repo",
                    "stargazers_count": 50,
                    "owner": {"login": "acme"},
                    "language": "Python",
                    "topics": ["public"],
                    "private": False,
                },
            ]
        }
        with patch("src.engine.github_adapter.requests.get", return_value=mock_resp):
            results = adapter.search("tools", {"limit": 5})

        assert [r["name"] for r in results] == ["acme/public-repo"]

    def test_mock_fallback_does_not_overwrite_neo4j(self):
        fake_session = MagicMock()
        fake_session.__enter__.return_value = fake_session
        fake_session.__exit__.return_value = False

        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.text = "rate limit exceeded"

        orig_mock_mode = db.mock_mode
        orig_driver = db._driver
        try:
            db.mock_mode = False
            db._driver = MagicMock()
            db._driver.session.return_value = fake_session

            with patch("src.engine.github_adapter.requests.get", return_value=mock_resp):
                summary = run_research(
                    "django",
                    limit=2,
                    use_ai=False,
                    export_path=None,
                    reset_store=True,
                )

            assert summary["source"] == "mock_fallback"
            assert summary["total_projects"] >= 1
            fake_session.run.assert_not_called()
        finally:
            db.mock_mode = orig_mock_mode
            db._driver = orig_driver

    def test_concurrent_non_append_searches_do_not_mix_projects(self):
        import threading

        search_a_started = threading.Event()
        search_b_done = threading.Event()
        results_holder = {}

        def controlled_search(self, query, filters=None):
            self.last_source = "github_api"
            if query == "alpha":
                search_a_started.set()
                assert search_b_done.wait(timeout=5)
                return [
                    {
                        "name": "org/alpha-app",
                        "url": "https://github.com/org/alpha-app",
                        "description": "Alpha REST API",
                        "stars": 100,
                        "author": "org",
                        "language": "python",
                        "topics": ["alpha-topic"],
                    }
                ]
            return [
                {
                    "name": "org/beta-app",
                    "url": "https://github.com/org/beta-app",
                    "description": "Beta Graph Database",
                    "stars": 200,
                    "author": "org",
                    "language": "python",
                    "topics": ["beta-topic"],
                }
            ]

        def run_a():
            results_holder["a"] = run_research(
                "alpha", limit=1, use_ai=False, export_path=None, reset_store=True
            )

        def run_b():
            assert search_a_started.wait(timeout=5)
            results_holder["b"] = run_research(
                "beta", limit=1, use_ai=False, export_path=None, reset_store=True
            )
            search_b_done.set()

        with patch.object(GitHubAdapter, "search", controlled_search):
            t_a = threading.Thread(target=run_a)
            t_b = threading.Thread(target=run_b)
            t_a.start()
            t_b.start()
            t_a.join(timeout=10)
            t_b.join(timeout=10)

        a_projects = [n["name"] for n in results_holder["a"]["graph"]["nodes"] if n["type"] == "Project"]
        b_projects = [n["name"] for n in results_holder["b"]["graph"]["nodes"] if n["type"] == "Project"]
        assert a_projects == ["org/alpha-app"]
        assert b_projects == ["org/beta-app"]
        assert [o["topic"] for o in results_holder["a"]["blue_oceans"]] == ["alpha-topic"]
        assert [o["topic"] for o in results_holder["b"]["blue_oceans"]] == ["beta-topic"]

    def test_neo4j_non_append_empty_search_returns_empty_without_wiping_history(self):
        fake_session = MagicMock()
        fake_session.__enter__.return_value = fake_session
        fake_session.__exit__.return_value = False

        orig_mock_mode = db.mock_mode
        orig_driver = db._driver
        try:
            db.mock_mode = False
            db._driver = MagicMock()
            db._driver.session.return_value = fake_session

            with patch.object(GitHubAdapter, "search", return_value=[]):
                summary = run_research(
                    "nonexistent-term-xyz",
                    limit=5,
                    use_ai=False,
                    export_path=None,
                    reset_store=True,
                )

            assert summary["total_projects"] == 0
            assert summary["blue_oceans"] == []
            assert summary["graph"] == {"nodes": [], "links": []}
            # Empty scoped URL set must not query or wipe Neo4j
            fake_session.run.assert_not_called()
        finally:
            db.mock_mode = orig_mock_mode
            db._driver = orig_driver

    def test_refresh_reconciles_obsolete_topics_and_components(self):
        adapter = GitHubAdapter()
        initial = {
            "name": "org/evolving",
            "url": "https://github.com/org/evolving",
            "description": "Uses postgres database and auth",
            "stars": 10,
            "author": "org",
            "language": "python",
            "topics": ["database", "legacy"],
            "components": [
                {"name": "Database Layer", "type": "Storage", "description": "DB"},
                {"name": "Authentication System", "type": "Security", "description": "Auth"},
            ],
        }
        adapter.save_to_graph(initial)
        link_components_to_project(initial)

        # Refresh with removed topic and removed component
        refreshed = dict(initial)
        refreshed["topics"] = ["cli"]
        refreshed["components"] = [
            {"name": "Command Line Tool", "type": "Interface", "description": "CLI"},
        ]
        adapter.save_to_graph(refreshed)
        link_components_to_project(refreshed)

        ctx = db.mock_store.get_project_context("org/evolving")
        assert ctx["project_components"] == ["Command Line Tool"]

        advisor = StrategyAdvisor()
        oceans = advisor.identify_blue_oceans(min_projects=1, limit=10)
        topics = {o["topic"] for o in oceans}
        assert topics == {"cli"}

        # Missing/None components (unavailable extraction) must NOT wipe existing links
        link_components_to_project({"url": initial["url"], "name": initial["name"], "components": None})
        assert db.mock_store.get_project_context("org/evolving")["project_components"] == ["Command Line Tool"]

        # Authoritative empty extraction [] clears obsolete component links
        link_components_to_project({"url": initial["url"], "name": initial["name"], "components": []})
        assert db.mock_store.get_project_context("org/evolving")["project_components"] == []

    def test_pivot_resolves_exact_project_identity_over_similar_name(self):
        adapter = GitHubAdapter()
        toolkit = {
            "name": "org/toolkit",
            "url": "https://github.com/org/toolkit",
            "description": "Toolkit with database",
            "stars": 500,
            "author": "org",
            "language": "python",
            "topics": ["devtools"],
            "components": [{"name": "Database Layer", "type": "Storage", "description": "DB"}],
        }
        tool = {
            "name": "org/tool",
            "url": "https://github.com/org/tool",
            "description": "Simple CLI tool",
            "stars": 100,
            "author": "org",
            "language": "python",
            "topics": ["devtools"],
            "components": [{"name": "Command Line Tool", "type": "Interface", "description": "CLI"}],
        }
        # Insert org/toolkit BEFORE org/tool to reproduce the original bug
        for proj in (toolkit, tool):
            adapter.save_to_graph(proj)
            link_components_to_project(proj)

        ctx = db.mock_store.get_project_context("org/tool")
        assert ctx["found"] is True
        assert ctx["project"] == "org/tool"
        assert ctx["project_components"] == ["Command Line Tool"]
        assert ctx["peer_components"] == ["Database Layer"]

        advisor = StrategyAdvisor()
        advice = advisor.propose_pivots("org/tool")
        assert "Database Layer" in advice

        # Ambiguous partial name raises ValueError instead of merging both repos
        with pytest.raises(ValueError, match="Ambiguous project name"):
            advisor.propose_pivots("tool")

    def test_api_protects_gemini_quota_from_anonymous_requests(self, monkeypatch):
        import api_server

        api_server._rate_limit_buckets.clear()
        client = api_server.app.test_client()

        # When GEMINI_API_KEY is set without WHEEL_API_KEY, anonymous use_ai=True is rejected
        monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")
        monkeypatch.delenv("WHEEL_API_KEY", raising=False)
        monkeypatch.delenv("WHEEL_ALLOW_ANONYMOUS_AI", raising=False)

        resp_search = client.post("/api/search", json={"query": "web", "use_ai": True})
        assert resp_search.status_code == 401

        resp_pivot = client.post("/api/pivot", json={"project_name": "org/a", "use_ai": True})
        assert resp_pivot.status_code == 401

        # Deterministic keyword mode (use_ai=False) still works when WHEEL_API_KEY is unset
        resp_pivot_no_ai = client.post("/api/pivot", json={"project_name": "org/a", "use_ai": False})
        assert resp_pivot_no_ai.status_code == 200

        # When WHEEL_API_KEY is set, valid X-API-Key authorizes the request
        monkeypatch.setenv("WHEEL_API_KEY", "secret-wheel-key")
        assert client.post("/api/pivot", json={"project_name": "org/a", "use_ai": False}).status_code == 401
        ok = client.post(
            "/api/pivot",
            json={"project_name": "org/a", "use_ai": False},
            headers={"X-API-Key": "secret-wheel-key"},
        )
        assert ok.status_code == 200

    def test_start_demo_prefers_venv_python(self):
        with open("start_demo.sh", "r", encoding="utf-8") as fh:
            script = fh.read()
        assert "$VIRTUAL_ENV/bin/python3" in script
        assert "venv/bin/python3" in script

    def test_standalone_demo_escapes_html_and_preserves_backend_blue_oceans(self):
        with open("standalone_demo.html", "r", encoding="utf-8") as fh:
            html = fh.read()
        assert "function escapeHtml(" in html
        assert "escapeHtml(d.description)" in html
        assert "escapeHtml(repoName)" in html
        assert "currentBlueOceans !== null" in html
        assert "if (Array.isArray(payload.opportunities)) {" in html
        assert "if (Array.isArray(payload.opportunities) && payload.opportunities.length > 0)" not in html
