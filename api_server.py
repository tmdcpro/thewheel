#!/usr/bin/env python3
"""
Flask API & Web UI server for The Wheel.
Provides live GitHub search, Gemini AI component extraction, Blue Ocean analysis,
and pivot recommendations over HTTP.
"""

import os
import sys

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

# Ensure repository root is importable
REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from src.data.connection import db
from src.engine.analyzer import DEFAULT_GEMINI_MODEL, ProjectAnalyzer
from src.engine.strategy import StrategyAdvisor
from src.main import run_research

app = Flask(__name__)
CORS(app)

# Initialize database connection from environment (gracefully defaults to mock mode)
db.connect_from_env(mock=False)


@app.route("/", methods=["GET"])
def serve_demo():
    """Serve the interactive D3.js frontend directly from Flask."""
    return send_from_directory(REPO_ROOT, "standalone_demo.html")


@app.route("/api/health", methods=["GET"])
def health_check():
    """Health check and runtime configuration status."""
    return jsonify(
        {
            "status": "healthy",
            "service": "The Wheel API",
            "db_mode": db.mode,
            "gemini_configured": bool(os.environ.get("GEMINI_API_KEY")),
            "gemini_model": os.environ.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL),
        }
    )


@app.route("/api/search", methods=["POST"])
def search_projects():
    """Search GitHub, extract components with Gemini AI, persist to graph, and score Blue Oceans."""
    try:
        data = request.get_json(silent=True) or {}
        query = (data.get("query") or "").strip()
        filters = data.get("filters") or {}
        use_ai = data.get("use_ai", True)
        append = bool(data.get("append", False))

        if not query:
            return jsonify({"error": "Query is required"}), 400

        try:
            limit = max(1, min(int(filters.get("limit", 5)), 25))
        except (TypeError, ValueError):
            limit = 5

        result = run_research(
            query=query,
            limit=limit,
            filters=filters,
            use_ai=bool(use_ai),
            export_path=None,
            reset_store=not append,
        )

        return jsonify(
            {
                "nodes": result["graph"]["nodes"],
                "links": result["graph"]["links"],
                "query": query,
                "total_projects": result["total_projects"],
                "blue_oceans": result["blue_oceans"],
                "source": result["source"],
                "ai_mode": result["ai_mode"],
                "db_mode": result["db_mode"],
            }
        )

    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        print(f"API Error: {exc}", file=sys.stderr)
        return jsonify({"error": str(exc)}), 500


@app.route("/api/blue-oceans", methods=["GET"])
def get_blue_oceans():
    """Return ranked Blue Ocean opportunities computed from the current knowledge graph."""
    try:
        min_projects = request.args.get("min_projects", default=2, type=int)
        limit = request.args.get("limit", default=5, type=int)
        advisor = StrategyAdvisor()
        opportunities = advisor.identify_blue_oceans(min_projects=min_projects, limit=limit)
        if not opportunities and min_projects > 1:
            opportunities = advisor.identify_blue_oceans(min_projects=1, limit=limit)
        return jsonify({"opportunities": opportunities, "db_mode": db.mode})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/pivot", methods=["POST"])
def propose_pivot():
    """Generate a graph-backed (and Gemini-enhanced) pivot strategy for a project."""
    try:
        data = request.get_json(silent=True) or {}
        project_name = (data.get("project_name") or "").strip()
        if not project_name:
            return jsonify({"error": "project_name is required"}), 400

        use_ai = bool(data.get("use_ai", True))
        advisor = StrategyAdvisor()
        analyzer = ProjectAnalyzer(use_ai=use_ai)
        strategy = advisor.propose_pivots(project_name, analyzer=analyzer)
        return jsonify({"project_name": project_name, "strategy": strategy})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print("🚀 Starting The Wheel API & Web UI server...")
    print(f"📡 DB mode: {db.mode} | Gemini configured: {bool(os.environ.get('GEMINI_API_KEY'))}")
    print(f"🌐 Access UI & API at: http://localhost:{port}")
    app.run(debug=False, host="0.0.0.0", port=port)
