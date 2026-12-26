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
