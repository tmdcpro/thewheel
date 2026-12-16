// The Wheel: Neo4j Schema Constraints & Indexes

// Uniqueness Constraints
CREATE CONSTRAINT project_url_unique IF NOT EXISTS
FOR (p:Project) REQUIRE p.url IS UNIQUE;

CREATE CONSTRAINT author_username_unique IF NOT EXISTS
FOR (a:Author) REQUIRE a.username IS UNIQUE;

CREATE CONSTRAINT component_name_unique IF NOT EXISTS
FOR (c:Component) REQUIRE c.name IS UNIQUE;

CREATE CONSTRAINT topic_name_unique IF NOT EXISTS
FOR (t:Topic) REQUIRE t.name IS UNIQUE;

// Performance Indexes
CREATE INDEX project_stars_index IF NOT EXISTS
FOR (p:Project) ON (p.stars);

CREATE INDEX project_language_index IF NOT EXISTS
FOR (p:Project) ON (p.primary_language);

CREATE INDEX project_description_index IF NOT EXISTS
FOR (p:Project) ON (p.description);

CREATE INDEX component_type_index IF NOT EXISTS
FOR (c:Component) ON (c.type);

// Relationships Summary
// (Author)-[:CREATED]->(Project)
// (Project)-[:USES]->(Component)
// (Project)-[:TAGGED_WITH]->(Topic)
// (Project)-[:SIMILAR_TO {score: float}]->(Project)
// (Project)-[:COMPETES_WITH]->(Project)
