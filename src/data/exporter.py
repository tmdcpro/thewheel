import json
import os
from typing import Any, Dict, List, Optional

from src.data.connection import db


def validate_graph_data(raw_nodes: List[Dict[str, Any]], raw_links: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """
    Validate and sanitize graph nodes and links for visualization:
    - Every node must have non-null id, name, and type.
    - Deduplicate nodes by id.
    - Filter out links with null source/target or referencing missing nodes, and deduplicate.
    """
    valid_nodes: List[Dict[str, Any]] = []
    seen_node_ids = set()

    for node in raw_nodes or []:
        if not isinstance(node, dict):
            continue
        nid = node.get("id")
        name = node.get("name") or node.get("username")
        ntype = node.get("type")
        if nid is None or not name or not ntype:
            continue
        if nid in seen_node_ids:
            continue
        seen_node_ids.add(nid)
        sanitized = {
            "id": nid,
            "name": str(name),
            "type": str(ntype),
        }
        for opt_key in ("url", "category", "description", "stars", "language"):
            if node.get(opt_key) is not None:
                sanitized[opt_key] = node[opt_key]
        valid_nodes.append(sanitized)

    valid_links: List[Dict[str, Any]] = []
    seen_links = set()
    for link in raw_links or []:
        if not isinstance(link, dict):
            continue
        src = link.get("source")
        dst = link.get("target")
        ltype = link.get("type", "RELATED")
        if src is None or dst is None:
            continue
        if src not in seen_node_ids or dst not in seen_node_ids:
            continue
        edge_key = (src, dst, ltype)
        if edge_key in seen_links:
            continue
        seen_links.add(edge_key)
        valid_links.append({"source": src, "target": dst, "type": ltype})

    return {"nodes": valid_nodes, "links": valid_links}


def fetch_landscape_graph(
    session: Any = None,
    project_urls: Optional[List[str]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Fetch and validate Project & Component nodes and links from Neo4j or an in-memory session.
    When `project_urls` is provided, scope retrieval to only those projects and their components.
    """
    if project_urls is not None:
        scoped_urls = [u for u in project_urls if u]
        if not scoped_urls:
            return {"nodes": [], "links": []}
        query = """
        MATCH (p:Project)
        WHERE p.url IN $project_urls
        OPTIONAL MATCH (p)-[r:USES]->(c:Component)
        WITH collect(distinct p) as projs,
             collect(distinct c) as comps,
             collect(distinct CASE WHEN r IS NOT NULL AND c IS NOT NULL
                 THEN {source: id(p), target: id(c), type: type(r)} ELSE NULL END) as raw_links
        WITH [n IN projs + comps WHERE n IS NOT NULL] as all_nodes,
             [l IN raw_links WHERE l IS NOT NULL] as links
        RETURN [n IN all_nodes | {
            id: id(n),
            name: coalesce(n.name, n.username),
            type: labels(n)[0],
            url: n.url,
            category: n.type,
            description: n.description,
            stars: n.stars,
            language: n.primary_language
        }] as nodes,
        links
        """
        params: Dict[str, Any] = {"project_urls": scoped_urls}
    else:
        query = """
        MATCH (n)
        WHERE n:Project OR n:Component
        OPTIONAL MATCH (n)-[r]->(m)
        WHERE m IS NULL OR m:Project OR m:Component
        RETURN collect(distinct {
            id: id(n),
            name: coalesce(n.name, n.username),
            type: labels(n)[0],
            url: n.url,
            category: n.type,
            description: n.description,
            stars: n.stars,
            language: n.primary_language
        }) as nodes,
        collect(distinct {source: id(n), target: id(m), type: type(r)}) as links
        """
        params = {}

    if session is not None:
        result = session.run(query, **params).single()
    else:
        with db.get_session() as db_session:
            result = db_session.run(query, **params).single()

    raw_nodes = result["nodes"] if result and "nodes" in result else []
    raw_links = result["links"] if result and "links" in result else []
    return validate_graph_data(raw_nodes, raw_links)


def export_landscape_to_json(
    output_path: str = "src/ui/data.js",
    session: Any = None,
    project_urls: Optional[List[str]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """
    Queries Neo4j (or in-memory mock store), validates nodes & links, and exports
    the graph to a D3.js-compatible JavaScript file to bypass browser CORS restrictions.
    """
    print(f"📊 Exporting graph data to {output_path}...")
    data = fetch_landscape_graph(session=session, project_urls=project_urls)

    parent_dir = os.path.dirname(output_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    with open(output_path, "w", encoding="utf-8") as fh:
        fh.write(f"const graphData = {json.dumps(data, indent=2)};\n")

    print(f"✅ Export complete. Found {len(data['nodes'])} nodes and {len(data['links'])} links.")
    return data


if __name__ == "__main__":
    try:
        db.connect("mock")
        export_landscape_to_json()
    except Exception as exc:
        print(f"❌ Export failed: {exc}")
