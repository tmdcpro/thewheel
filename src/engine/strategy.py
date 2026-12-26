from typing import Dict, List, Optional

from src.data.connection import db
from src.engine.analyzer import ProjectAnalyzer


class StrategyAdvisor:
    """Strategy Advisor to identify 'Blue Oceans' and component reuse / pivot opportunities."""

    @staticmethod
    def _build_insight(topic: str, project_count: int, component_count: int, score: float) -> str:
        if score >= 2.0:
            return (
                f"High Blue Ocean opportunity in '{topic}': {project_count} active projects "
                f"share only {component_count} standardized component(s)."
            )
        if score >= 1.0:
            return (
                f"Moderate opportunity in '{topic}': {project_count} projects with "
                f"{component_count} identified shared component(s); room for reusable tooling."
            )
        return (
            f"Established ecosystem in '{topic}': {component_count} components across "
            f"{project_count} projects indicate mature building blocks to reuse."
        )

    def identify_blue_oceans(self, min_projects: int = 2, limit: int = 5) -> List[Dict]:
        """
        Identify topics with high project activity but low component standardization.
        Formula: blue_ocean_score = project_count / (component_count + 1).
        """
        query = """
        MATCH (p:Project)-[:TAGGED_WITH]->(t:Topic)
        WITH t, count(distinct p) as project_count
        WHERE project_count >= $min_projects
        OPTIONAL MATCH (p2:Project)-[:TAGGED_WITH]->(t)
        OPTIONAL MATCH (p2)-[:USES]->(c:Component)
        WITH t, project_count, count(distinct c) as component_count
        RETURN t.name as topic,
               project_count,
               component_count,
               (project_count * 1.0 / (component_count + 1)) as blue_ocean_score
        ORDER BY blue_ocean_score DESC, project_count DESC
        LIMIT $limit
        """

        print("🔍 Searching for Blue Oceans in the Knowledge Graph...")

        with db.get_session() as session:
            results = list(session.run(query, min_projects=min_projects, limit=limit))

        opportunities: List[Dict] = []
        for row in results:
            item = dict(row)
            p_count = int(item.get("project_count", 0))
            c_count = int(item.get("component_count", 0))
            score = float(item.get("blue_ocean_score", p_count / (c_count + 1)))
            topic = str(item.get("topic", "unknown"))
            opportunities.append(
                {
                    "topic": topic,
                    "project_count": p_count,
                    "component_count": c_count,
                    "blue_ocean_score": round(score, 4),
                    "insight": self._build_insight(topic, p_count, c_count, score),
                }
            )

        if not opportunities:
            print(
                f"ℹ️ Insufficient overlapping topic data (need >= {min_projects} projects "
                "sharing a topic) to rank Blue Ocean opportunities."
            )
        return opportunities

    def propose_pivots(
        self,
        project_name: str,
        analyzer: Optional[ProjectAnalyzer] = None,
    ) -> str:
        """Propose a concrete pivot & reuse strategy grounded in graph context (and Gemini if enabled)."""
        if not project_name or not project_name.strip():
            raise ValueError("project_name must be a non-empty string.")

        blue_oceans = self.identify_blue_oceans(min_projects=1, limit=3)

        # Retrieve graph context for this project
        project_components: List[str] = []
        peer_components: List[str] = []
        with db.get_session() as session:
            if db.mock_mode:
                ctx = session.run("PIVOT_CONTEXT", project_name=project_name).single() or {}
                project_components = ctx.get("project_components", [])
                peer_components = ctx.get("peer_components", [])
            else:
                cypher = """
                OPTIONAL MATCH (p:Project)-[:USES]->(c:Component)
                WHERE toLower(p.name) CONTAINS toLower($project_name)
                WITH collect(distinct c.name) as proj_comps
                OPTIONAL MATCH (other:Project)-[:USES]->(oc:Component)
                WHERE NOT toLower(other.name) CONTAINS toLower($project_name)
                RETURN proj_comps as project_components,
                       [x IN collect(distinct oc.name) WHERE NOT x IN proj_comps] as peer_components
                """
                row = session.run(cypher, project_name=project_name).single()
                if row:
                    project_components = list(row["project_components"] or [])
                    peer_components = list(row["peer_components"] or [])

        if analyzer is not None:
            ai_advice = analyzer.generate_pivot_recommendation(
                project_name=project_name,
                project_components=project_components,
                competitor_components=peer_components,
                blue_oceans=blue_oceans,
            )
            if ai_advice:
                return ai_advice

        parts = [f"Pivot Strategy for {project_name}:"]
        if peer_components:
            parts.append(
                f"Consider adopting common peer components ({', '.join(peer_components[:4])}) for feature parity."
            )
        elif project_components:
            parts.append(
                f"Leverage existing reusable building blocks ({', '.join(project_components[:4])})."
            )
        else:
            parts.append("Run a landscape research query first to map peer components.")

        if blue_oceans:
            top = blue_oceans[0]
            parts.append(
                f"Differentiate by targeting Blue Ocean topic '{top['topic']}' "
                f"(score {top['blue_ocean_score']:.2f}, {top['project_count']} projects, "
                f"{top['component_count']} shared components)."
            )
        return " ".join(parts)


if __name__ == "__main__":
    db.connect("mock")
    advisor = StrategyAdvisor()
    oceans = advisor.identify_blue_oceans()
    print(f"Top Blue Ocean Opportunities: {oceans}")
