#!/usr/bin/env python3
"""
The Wheel - MCP Server
Provides competitive landscape research and pivot recommendations as MCP tools over stdio JSON-RPC 2.0.
"""

import contextlib
import json
import os
import sys
from typing import Any, Dict, List

# Ensure repository root is importable
REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from src.data.connection import db
from src.engine.analyzer import ProjectAnalyzer
from src.engine.strategy import StrategyAdvisor
from src.main import run_research


class WheelMCPServer:
    def __init__(self):
        self.name = "the-wheel"
        self.version = "1.1.0"

    def get_tools(self) -> List[Dict[str, Any]]:
        return [
            {
                "name": "research_landscape",
                "description": (
                    "Research competitive landscape for a technology/product area, "
                    "extract reusable components with Gemini AI, and identify Blue Ocean opportunities."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Technology or product area to research (e.g., 'machine learning frameworks')",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Number of projects to analyze (default: 5)",
                            "default": 5,
                        },
                        "language": {
                            "type": "string",
                            "description": "Optional programming language filter (e.g., 'python')",
                        },
                        "use_ai": {
                            "type": "boolean",
                            "description": "Use Gemini AI for component extraction (default: true)",
                            "default": True,
                        },
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "propose_pivot",
                "description": (
                    "Propose a reuse and pivot strategy for a project based on the current research graph."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_name": {
                            "type": "string",
                            "description": "Name of the project to generate pivot recommendations for",
                        }
                    },
                    "required": ["project_name"],
                },
            },
        ]

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        # Redirect pipeline print logs to stderr so stdout remains pure JSON-RPC 2.0
        with contextlib.redirect_stdout(sys.stderr):
            if name == "research_landscape":
                return self._handle_research_landscape(arguments)
            if name == "propose_pivot":
                return self._handle_propose_pivot(arguments)
            return {
                "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
                "isError": True,
            }

    def _handle_research_landscape(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        query = (arguments.get("query") or "").strip()
        limit = int(arguments.get("limit", 5))
        use_ai = bool(arguments.get("use_ai", True))
        filters = {}
        if arguments.get("language"):
            filters["language"] = arguments["language"]

        if not query:
            return {
                "content": [{"type": "text", "text": "❌ Research failed: query is required."}],
                "isError": True,
            }

        try:
            db.connect_from_env(mock=False)
            result = run_research(
                query=query,
                limit=limit,
                filters=filters or None,
                use_ai=use_ai,
                export_path=None,
                reset_store=True,
            )

            graph = result["graph"]
            nodes = graph["nodes"]
            links = graph["links"]
            projects = result["projects"]
            blue_oceans = result["blue_oceans"]

            lines = [
                f"# Competitive Landscape: {query}",
                "",
                "## 📊 Research Results",
                f"- **Projects Analyzed**: {len(projects)} (source: `{result['source']}`)",
                f"- **Component Extraction**: `{result['ai_mode']}`",
                f"- **Graph Size**: {len(nodes)} nodes, {len(links)} relationships (`{result['db_mode']}`)",
                "",
                "## 🏢 Key Projects & Reusable Components",
            ]
            for project in projects[:limit]:
                comp_names = ", ".join(c["name"] for c in project.get("components", [])) or "none detected"
                lines.append(
                    f"- **{project['name']}** ({project.get('stars', 0):,}★, {project.get('language', 'unknown')}): "
                    f"{project.get('url', 'No URL')} — Components: {comp_names}"
                )

            lines.append("")
            lines.append("## 🌊 Blue Ocean Opportunities")
            if blue_oceans:
                for ocean in blue_oceans[:5]:
                    lines.append(
                        f"- **{ocean['topic']}** (Score: {ocean['blue_ocean_score']:.2f}): {ocean['insight']}"
                    )
            else:
                lines.append("- Not enough overlapping topics yet to rank Blue Ocean opportunities.")

            return {"content": [{"type": "text", "text": "\n".join(lines)}]}
        except Exception as exc:
            return {
                "content": [{"type": "text", "text": f"❌ Research failed: {exc}"}],
                "isError": True,
            }

    def _handle_propose_pivot(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        project_name = (arguments.get("project_name") or "").strip()
        if not project_name:
            return {
                "content": [{"type": "text", "text": "❌ project_name is required."}],
                "isError": True,
            }
        try:
            if db.mode == "disconnected":
                db.connect_from_env(mock=False)
            advisor = StrategyAdvisor()
            analyzer = ProjectAnalyzer(use_ai=True)
            advice = advisor.propose_pivots(project_name, analyzer=analyzer)
            return {"content": [{"type": "text", "text": advice}]}
        except Exception as exc:
            return {
                "content": [{"type": "text", "text": f"❌ Pivot analysis failed: {exc}"}],
                "isError": True,
            }

    def handle_request(self, request: Dict[str, Any]) -> Dict[str, Any]:
        req_id = request.get("id")
        method = request.get("method")

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": self.name, "version": self.version},
                },
            }
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": self.get_tools()},
            }
        if method == "tools/call":
            params = request.get("params", {})
            result = self.call_tool(params.get("name"), params.get("arguments", {}))
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def main():
    server = WheelMCPServer()

    for line in sys.stdin:
        stripped = line.strip()
        if not stripped:
            continue
        request = {}
        try:
            request = json.loads(stripped)
            if request.get("method", "").startswith("notifications/"):
                continue
            response = server.handle_request(request)
            print(json.dumps(response))
            sys.stdout.flush()
        except Exception as exc:
            error_response = {
                "jsonrpc": "2.0",
                "id": request.get("id") if isinstance(request, dict) else None,
                "error": {"code": -32603, "message": str(exc)},
            }
            print(json.dumps(error_response))
            sys.stdout.flush()


if __name__ == "__main__":
    main()
