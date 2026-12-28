import argparse
import os
import sys
from typing import Any, Dict, List, Optional

# Add the project root to Python path
project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from src.data.connection import InMemoryGraphStore, MockSession, db
from src.data.exporter import export_landscape_to_json, fetch_landscape_graph
from src.engine.analyzer import ProjectAnalyzer
from src.engine.github_adapter import GitHubAdapter
from src.engine.strategy import StrategyAdvisor


def run_research(
    query: str,
    limit: int = 5,
    filters: Optional[Dict[str, Any]] = None,
    use_ai: bool = True,
    export_path: Optional[str] = "src/ui/data.js",
    reset_store: bool = False,
) -> Dict[str, Any]:
    """
    Execute the end-to-end research pipeline:
    1. Search GitHub repositories (with graceful mock fallback)
    2. Extract reusable components via Gemini AI (with keyword fallback)
    3. Persist Projects, Authors, Topics, and Components into Neo4j or an isolated in-memory store
    4. Compute Blue Ocean strategy scores
    5. Optionally export validated D3.js graph data
    """
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Research query must be a non-empty string.")
    if limit < 1:
        raise ValueError("limit must be >= 1.")

    if db.mode == "disconnected":
        db.connect_from_env(mock=False)

    print(f"🚀 Starting research for: '{query}' (db_mode={db.mode})")
    effective_filters = dict(filters or {})
    effective_filters.setdefault("limit", limit)
    if filters:
        print(f"🔧 Applying filters: {filters}")

    # 1. Initialize components
    github = GitHubAdapter()
    analyzer = ProjectAnalyzer(use_ai=use_ai)
    advisor = StrategyAdvisor()

    # 2. Search GitHub with filters (before mutating any graph state)
    print("🔍 Searching GitHub...")
    projects = github.search(query, effective_filters)
    is_mock_fallback = github.last_source == "mock_fallback"

    # 3. Extract components for each returned project
    analyzed_projects: List[Dict[str, Any]] = []
    ai_modes = set()

    for project in projects[:limit]:
        print(f"📦 Analyzing {project['name']}...")
        components = analyzer.extract_components(project)
        ai_modes.add(analyzer.last_extraction_mode)
        project["components"] = components
        analyzed_projects.append(project)

    # 4. Persist, score Blue Oceans, and fetch/export graph with proper isolation:
    # - Mock fallback fixtures never write to persistent Neo4j (or overwrite live records on append).
    # - Non-append in-memory searches build in a request-local store and publish atomically.
    # - Non-append Neo4j searches preserve history but scope scoring and graph retrieval to this run.
    use_request_local_store = is_mock_fallback or (db.mock_mode and reset_store)

    if use_request_local_store:
        local_store = InMemoryGraphStore()
        local_session = MockSession(local_store)
        for project in analyzed_projects:
            github.save_to_graph(project, session=local_session)
            link_components_to_project(project, session=local_session, reconcile=True)

        print("\n--- Strategy Analysis ---")
        oceans = advisor.identify_blue_oceans(min_projects=2, limit=5, session=local_session)
        if not oceans and analyzed_projects:
            oceans = advisor.identify_blue_oceans(min_projects=1, limit=5, session=local_session)

        if export_path:
            graph = export_landscape_to_json(output_path=export_path, session=local_session)
        else:
            graph = fetch_landscape_graph(session=local_session)

        if db.mock_mode and reset_store:
            db.publish_mock_store(local_store)
    else:
        for project in analyzed_projects:
            github.save_to_graph(project)
            link_components_to_project(project, reconcile=True)

        scoped_urls: Optional[List[str]] = (
            [p["url"] for p in analyzed_projects if p.get("url")] if reset_store else None
        )

        print("\n--- Strategy Analysis ---")
        oceans = advisor.identify_blue_oceans(
            min_projects=2,
            limit=5,
            project_urls=scoped_urls,
        )
        if not oceans and analyzed_projects:
            oceans = advisor.identify_blue_oceans(
                min_projects=1,
                limit=5,
                project_urls=scoped_urls,
            )

        if export_path:
            graph = export_landscape_to_json(
                output_path=export_path,
                project_urls=scoped_urls,
            )
        else:
            graph = fetch_landscape_graph(project_urls=scoped_urls)

    for ocean in oceans:
        print(
            f"🌊 Blue Ocean in '{ocean['topic']}': Score {ocean['blue_ocean_score']:.2f} "
            f"({ocean['project_count']} projects, {ocean['component_count']} components)"
        )

    ai_mode = (
        "gemini"
        if "gemini" in ai_modes
        else ("keyword_fallback" if "keyword_fallback" in ai_modes else "none")
    )

    print(f"\n✅ Research complete. Added {len(analyzed_projects)} projects (AI={ai_mode}).")
    if export_path:
        print(f"👉 Graph exported to '{export_path}'. Open 'standalone_demo.html' or run 'python3 api_server.py'.")

    return {
        "query": query,
        "db_mode": db.mode,
        "source": github.last_source,
        "ai_mode": ai_mode,
        "total_projects": len(analyzed_projects),
        "projects": analyzed_projects,
        "blue_oceans": oceans,
        "graph": graph,
    }


def link_components_to_project(
    project: Dict[str, Any],
    session: Any = None,
    reconcile: bool = True,
) -> None:
    """
    Link extracted components to their project node in Neo4j / in-memory store.
    Skips modification if `components` is absent or None (extraction unavailable);
    when `reconcile=True`, removes obsolete USES links absent from the new extraction.
    """
    if "components" not in project or project.get("components") is None:
        return

    components = [
        comp
        for comp in (project.get("components") or [])
        if isinstance(comp, dict) and comp.get("name")
    ]
    component_names = [comp["name"] for comp in components]

    if reconcile:
        query = """
        MATCH (p:Project {url: $url})
        OPTIONAL MATCH (p)-[old_rel:USES]->(old_c:Component)
        WHERE NOT old_c.name IN $component_names
        DELETE old_rel
        WITH DISTINCT p
        FOREACH (component IN $components |
            MERGE (c:Component {name: component.name})
            SET c.type = component.type,
                c.description = coalesce(component.description, '')
            MERGE (p)-[:USES]->(c)
        )
        """
    else:
        if not components:
            return
        query = """
        MATCH (p:Project {url: $url})
        FOREACH (component IN $components |
            MERGE (c:Component {name: component.name})
            SET c.type = component.type,
                c.description = coalesce(component.description, '')
            MERGE (p)-[:USES]->(c)
        )
        """

    params = {
        "url": project.get("url", ""),
        "name": project.get("name", ""),
        "components": components,
        "component_names": component_names,
    }
    if session is not None:
        session.run(query, **params)
    else:
        with db.get_session() as db_session:
            db_session.run(query, **params)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="The Wheel - AI-Assisted Research Engine")
    parser.add_argument("query", help="What software/product idea are you researching?")
    parser.add_argument("--limit", type=int, default=5, help="Limit number of projects analyzed")
    parser.add_argument("--mock", action="store_true", help="Force in-memory mock mode without Neo4j")
    parser.add_argument("--no-ai", action="store_true", help="Disable Gemini AI and use keyword fallback")
    parser.add_argument("--output", default="src/ui/data.js", help="Path to write exported JS graph")

    # Filter arguments
    parser.add_argument("--language", help="Filter by programming language")
    parser.add_argument("--min-stars", type=int, help="Minimum number of stars")
    parser.add_argument("--updated", choices=["week", "month", "year"], help="Recently updated filter")
    parser.add_argument("--topic", help="Filter by GitHub topic")

    args = parser.parse_args()

    filters: Dict[str, Any] = {}
    if args.language:
        filters["language"] = args.language
    if args.min_stars is not None:
        filters["stars"] = f">={args.min_stars}"
    if args.updated:
        filters["pushed"] = args.updated
    if args.topic:
        filters["topic"] = args.topic

    db.connect_from_env(mock=args.mock)

    try:
        run_research(
            args.query,
            limit=args.limit,
            filters=filters or None,
            use_ai=not args.no_ai,
            export_path=args.output,
        )
    except Exception as exc:
        print(f"❌ Error during research: {exc}", file=sys.stderr)
        sys.exit(1)
