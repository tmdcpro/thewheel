import os
from typing import Any, Dict, List, Optional, Set, Tuple

from neo4j import GraphDatabase


def _load_dotenv(dotenv_path: str = ".env") -> None:
    """Load simple KEY=VALUE entries from a local .env file without overwriting existing env vars."""
    if not os.path.isfile(dotenv_path):
        return
    try:
        with open(dotenv_path, "r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError:
        pass


class InMemoryGraphStore:
    """
    Faithful in-memory graph store mirroring The Wheel's Neo4j schema:
      Nodes: Project, Author, Component, Topic
      Relationships: (Author)-[:CREATED]->(Project),
                     (Project)-[:USES]->(Component),
                     (Project)-[:TAGGED_WITH]->(Topic)
    """

    def __init__(self):
        self.reset()

    def reset(self) -> None:
        self._next_id = 1
        self.projects: Dict[str, Dict[str, Any]] = {}
        self.authors: Dict[str, Dict[str, Any]] = {}
        self.components: Dict[str, Dict[str, Any]] = {}
        self.topics: Dict[str, Dict[str, Any]] = {}
        self.edges: Set[Tuple[int, int, str]] = set()

    def _alloc_id(self) -> int:
        nid = self._next_id
        self._next_id += 1
        return nid

    def merge_project(
        self,
        url: str,
        name: str = "",
        stars: int = 0,
        description: str = "",
        language: str = "",
    ) -> Dict[str, Any]:
        key = (url or name).strip()
        if not key:
            raise ValueError("Project requires a url or name")
        if key not in self.projects:
            self.projects[key] = {
                "id": self._alloc_id(),
                "type": "Project",
                "url": url,
                "name": name or key,
                "stars": int(stars or 0),
                "description": description or "",
                "language": language or "",
            }
        else:
            node = self.projects[key]
            if name:
                node["name"] = name
            node["stars"] = int(stars or node["stars"])
            if description:
                node["description"] = description
            if language:
                node["language"] = language
        return self.projects[key]

    def merge_author(self, username: str) -> Optional[Dict[str, Any]]:
        key = (username or "").strip()
        if not key:
            return None
        lower = key.lower()
        if lower not in self.authors:
            self.authors[lower] = {
                "id": self._alloc_id(),
                "type": "Author",
                "name": key,
                "username": key,
            }
        return self.authors[lower]

    def merge_topic(self, name: str) -> Optional[Dict[str, Any]]:
        key = (name or "").strip()
        if not key:
            return None
        lower = key.lower()
        if lower not in self.topics:
            self.topics[lower] = {
                "id": self._alloc_id(),
                "type": "Topic",
                "name": key,
            }
        return self.topics[lower]

    def merge_component(
        self,
        name: str,
        comp_type: str = "Processing",
        description: str = "",
    ) -> Optional[Dict[str, Any]]:
        key = (name or "").strip()
        if not key:
            return None
        lower = key.lower()
        if lower not in self.components:
            self.components[lower] = {
                "id": self._alloc_id(),
                "type": "Component",
                "name": key,
                "category": comp_type or "Processing",
                "description": description or "",
            }
        else:
            node = self.components[lower]
            if comp_type:
                node["category"] = comp_type
            if description and not node.get("description"):
                node["description"] = description
        return self.components[lower]

    def merge_edge(self, source_id: int, target_id: int, rel_type: str) -> None:
        self.edges.add((source_id, target_id, rel_type))

    def all_nodes(self, include_all_types: bool = False) -> List[Dict[str, Any]]:
        nodes = list(self.projects.values()) + list(self.components.values())
        if include_all_types:
            nodes += list(self.authors.values()) + list(self.topics.values())
        return sorted(nodes, key=lambda n: n["id"])

    def to_graph_dict(self, include_all_types: bool = False) -> Dict[str, List[Dict[str, Any]]]:
        nodes = self.all_nodes(include_all_types=include_all_types)
        valid_ids = {n["id"] for n in nodes}
        links = [
            {"source": s, "target": t, "type": r}
            for (s, t, r) in sorted(self.edges)
            if s in valid_ids and t in valid_ids
        ]
        return {"nodes": nodes, "links": links}

    def compute_blue_oceans(self, min_projects: int = 2, limit: int = 5) -> List[Dict[str, Any]]:
        """Compute Blue Ocean scores: project_count / (component_count + 1) per topic."""
        # Map topic_id -> set of project_ids
        topic_projects: Dict[int, Set[int]] = {}
        # Map project_id -> set of component_ids
        project_components: Dict[int, Set[int]] = {}

        for src, dst, rel in self.edges:
            if rel == "TAGGED_WITH":
                topic_projects.setdefault(dst, set()).add(src)
            elif rel == "USES":
                project_components.setdefault(src, set()).add(dst)

        topic_by_id = {t["id"]: t for t in self.topics.values()}
        results: List[Dict[str, Any]] = []

        for topic_id, proj_ids in topic_projects.items():
            project_count = len(proj_ids)
            if project_count < min_projects:
                continue
            shared_comps: Set[int] = set()
            for pid in proj_ids:
                shared_comps.update(project_components.get(pid, set()))
            component_count = len(shared_comps)
            score = project_count / (component_count + 1)
            topic_node = topic_by_id.get(topic_id)
            if topic_node:
                results.append(
                    {
                        "topic": topic_node["name"],
                        "project_count": project_count,
                        "component_count": component_count,
                        "blue_ocean_score": round(score, 4),
                    }
                )

        results.sort(
            key=lambda r: (-r["blue_ocean_score"], -r["project_count"], r["topic"])
        )
        return results[: max(1, limit)]

    def get_project_context(self, project_name: str) -> Dict[str, Any]:
        """Return components used by a given project vs. its peers in the graph."""
        target = None
        needle = (project_name or "").strip().lower()
        for proj in self.projects.values():
            if proj["name"].lower() == needle or needle in proj["name"].lower():
                target = proj
                break

        comp_by_id = {c["id"]: c["name"] for c in self.components.values()}
        proj_comps: List[str] = []
        peer_comps: Set[str] = set()

        for src, dst, rel in self.edges:
            if rel != "USES":
                continue
            cname = comp_by_id.get(dst)
            if not cname:
                continue
            if target and src == target["id"]:
                proj_comps.append(cname)
            else:
                peer_comps.add(cname)

        missing_peer_comps = sorted(peer_comps - set(proj_comps))
        return {
            "found": target is not None,
            "project": target["name"] if target else project_name,
            "project_components": sorted(set(proj_comps)),
            "peer_components": missing_peer_comps,
        }


class MockResult:
    """Neo4j Result-compatible wrapper returned by MockSession.run()."""

    def __init__(self, records: List[Dict[str, Any]], single_record: Optional[Dict[str, Any]] = None):
        self._records = records
        self._single_record = single_record

    def single(self) -> Optional[Dict[str, Any]]:
        if self._single_record is not None:
            return self._single_record
        return self._records[0] if self._records else None

    def __iter__(self):
        return iter(self._records)


class MockSession:
    """In-memory Neo4j session executing The Wheel's Cypher operations faithfully."""

    def __init__(self, store: InMemoryGraphStore):
        self.store = store

    @property
    def storage(self) -> Dict[str, List[Dict[str, Any]]]:
        """Backwards-compatible view of Project & Component graph nodes/links."""
        return self.store.to_graph_dict(include_all_types=False)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def run(self, query: str, **kwargs) -> MockResult:
        # 1. Save Project + Author + Topics (from GitHubAdapter.save_to_graph)
        if "MERGE (p:Project" in query:
            proj = self.store.merge_project(
                url=kwargs.get("url", ""),
                name=kwargs.get("name", ""),
                stars=kwargs.get("stars", 0),
                description=kwargs.get("description", ""),
                language=kwargs.get("language", ""),
            )
            author_name = kwargs.get("author")
            if author_name:
                author = self.store.merge_author(author_name)
                if author:
                    self.store.merge_edge(author["id"], proj["id"], "CREATED")

            for topic_name in kwargs.get("topics") or []:
                topic = self.store.merge_topic(topic_name)
                if topic:
                    self.store.merge_edge(proj["id"], topic["id"], "TAGGED_WITH")

            return MockResult([], single_record=self.storage)

        # 2. Link Components to Project (from src/main.py link_components_to_project)
        if "MERGE (c:Component" in query and "USES" in query:
            url = kwargs.get("url", "")
            proj = self.store.projects.get(url)
            if proj is None and url:
                proj = self.store.merge_project(url=url, name=kwargs.get("name", url))
            if proj is not None:
                for comp in kwargs.get("components") or []:
                    if not isinstance(comp, dict) or not comp.get("name"):
                        continue
                    cnode = self.store.merge_component(
                        name=comp["name"],
                        comp_type=comp.get("type", "Processing"),
                        description=comp.get("description", ""),
                    )
                    if cnode:
                        self.store.merge_edge(proj["id"], cnode["id"], "USES")
            return MockResult([], single_record=self.storage)

        # 3. Blue Ocean Strategy Query (from StrategyAdvisor.identify_blue_oceans)
        if "blue_ocean_score" in query or "TAGGED_WITH" in query and "RETURN" in query:
            min_projects = int(kwargs.get("min_projects", 2))
            limit = int(kwargs.get("limit", 5))
            rows = self.store.compute_blue_oceans(min_projects=min_projects, limit=limit)
            return MockResult(rows)

        # 4. Graph Export Query (from src/data/exporter.py)
        if "MATCH (n)" in query and "as nodes" in query:
            include_all = bool(kwargs.get("include_all_types", False))
            exported = self.store.to_graph_dict(include_all_types=include_all)
            return MockResult([exported], single_record=exported)

        # 5. Pivot Context Query (from StrategyAdvisor.propose_pivots)
        if "PIVOT_CONTEXT" in query:
            ctx = self.store.get_project_context(kwargs.get("project_name", ""))
            return MockResult([ctx], single_record=ctx)

        return MockResult([], single_record=self.storage)


class Neo4jConnection:
    """Singleton Neo4j connection handler with graceful automatic fallback to in-memory mode."""

    _instance: Optional["Neo4jConnection"] = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(Neo4jConnection, cls).__new__(cls)
            cls._instance._driver = None
            cls._instance.mock_mode = False
            cls._instance.mock_store = InMemoryGraphStore()
            cls._instance.last_error: Optional[str] = None
        return cls._instance

    @property
    def mode(self) -> str:
        return "mock" if self.mock_mode else ("neo4j" if self._driver else "disconnected")

    @property
    def mock_storage(self) -> Dict[str, List[Dict[str, Any]]]:
        return self.mock_store.to_graph_dict(include_all_types=False)

    def reset(self) -> None:
        """Clear in-memory graph state."""
        self.mock_store.reset()

    def close(self) -> None:
        if self._driver is not None:
            try:
                self._driver.close()
            except Exception:
                pass
            self._driver = None

    def connect(self, uri: str, user: str = "", password: str = "", fallback_to_mock: bool = True) -> str:
        """Connect to Neo4j or enable in-memory mock mode; optionally fall back on connection failure."""
        self.last_error = None
        if not uri or uri == "mock":
            self.close()
            self.mock_mode = True
            print("🛠️ Neo4j Mock Mode enabled (in-memory graph store).")
            return "mock"

        try:
            self.close()
            driver = GraphDatabase.driver(uri, auth=(user, password))
            driver.verify_connectivity()
            self._driver = driver
            self.mock_mode = False
            print(f"✅ Connected to Neo4j at {uri}")
            return "neo4j"
        except Exception as exc:
            self.last_error = str(exc)
            if fallback_to_mock:
                self.mock_mode = True
                print(
                    f"⚠️ Could not connect to Neo4j at {uri} ({exc}). "
                    "Falling back to in-memory Mock Mode. "
                    "Set NEO4J_URI, NEO4J_USER, and NEO4J_PASSWORD to use a live Neo4j instance."
                )
                return "mock"
            raise ConnectionError(f"Failed to connect to Neo4j at {uri}: {exc}") from exc

    def connect_from_env(self, mock: bool = False) -> str:
        """Connect using NEO4J_URI/NEO4J_USER/NEO4J_PASSWORD environment variables (or .env)."""
        _load_dotenv()
        if mock:
            return self.connect("mock")
        uri = os.environ.get("NEO4J_URI", "").strip()
        if not uri or uri.lower() == "mock":
            return self.connect("mock")
        user = os.environ.get("NEO4J_USER", "neo4j")
        password = os.environ.get("NEO4J_PASSWORD", "")
        return self.connect(uri, user, password, fallback_to_mock=True)

    def get_session(self):
        if self.mock_mode:
            return MockSession(self.mock_store)
        if not self._driver:
            raise ConnectionError("Driver not initialized. Call connect() or connect_from_env() first.")
        return self._driver.session()


# Global instance
db = Neo4jConnection()
