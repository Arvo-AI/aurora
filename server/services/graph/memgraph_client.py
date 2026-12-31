"""
Memgraph Client - Sole interface between Aurora and Memgraph graph database.
All Cypher queries are encapsulated here. Uses the neo4j Bolt driver.
"""

import os
import json
import logging
import threading
from collections import Counter

from neo4j import GraphDatabase, Query

from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

_client_instance = None
_client_lock = threading.Lock()


# The provider of a service added by hand, when the request names none
HAND_ADDED_PROVIDER = "external"
# Discovery's guesses from a shared network are 0.5; what it saw (a connection, a mount, a selector) is higher.
MIN_LINK_CONFIDENCE = 0.6
# An investigation's start waits five seconds for its context (prompt/composer.py). A read still
# running by then is of no use to it, and would hold a pooled connection until Memgraph gave up.
ORG_READ_TIMEOUT_SECONDS = 4.0


def _plain_name(node: str) -> str:
    """Cypher for a node's name without the ``svc/`` a Kubernetes Service is stored under."""
    return f"CASE WHEN {node}.name STARTS WITH 'svc/' THEN substring({node}.name, 4) ELSE {node}.name END"


# The provider POST /api/graph/services gave by default before it set ``added_by_hand``
_NOT_BY_HAND = "coalesce(s.provider, '') <> $by_hand AND NOT coalesce(s.added_by_hand, false)"


def _not_a_cluster(node: str) -> str:
    return f"coalesce({node}.resource_type, '') <> 'kubernetes_cluster'"


def get_memgraph_client():
    """Singleton accessor for the Memgraph client."""
    global _client_instance
    if _client_instance is None:
        with _client_lock:
            if _client_instance is None:
                _client_instance = MemgraphClient(
                    host=os.environ["MEMGRAPH_HOST"],
                    port=int(os.environ["MEMGRAPH_PORT"]),
                    username=os.environ.get("MEMGRAPH_USER", ""),
                    password=os.environ.get("MEMGRAPH_PASSWORD", ""),
                    scheme=os.environ.get("MEMGRAPH_SCHEME", "bolt"),
                )
    return _client_instance


def _org_of(user_id):
    """The org a user's services are written under, read now and not from a cache.

    Service ids are keyed by user, and a user can change org. What is read for
    an org (``org_services``) is chosen by this property, so services found
    before a move stay with the org they were found in.
    """
    from utils.auth.stateless_auth import get_org_id_for_user
    org_id = get_org_id_for_user(user_id, fresh=True)
    if not org_id:
        # Written without one, a service would lose the org it has and drop out of every read
        raise LookupError("no organization found for the user; services not written")
    return org_id


class MemgraphClient:
    """Encapsulates all Memgraph Cypher queries for the Aurora dependency graph."""

    def __init__(self, host, port, username="", password="", scheme="bolt"):
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._scheme = scheme
        self._driver = None
        self._schema_initialized = False

    def _get_driver(self):
        if self._driver is None:
            uri = f"{self._scheme}://{self._host}:{self._port}"
            auth = (self._username, self._password) if self._username else None
            self._driver = GraphDatabase.driver(
                uri,
                auth=auth,
                max_connection_pool_size=50,
            )
            logger.info(f"Connected to Memgraph at {uri}")
        if not self._schema_initialized:
            self._schema_initialized = True  # Set BEFORE calling to prevent recursion
            self.ensure_schema()
        return self._driver

    def close(self):
        """Close the driver and release all connections."""
        if self._driver is not None:
            self._driver.close()
            self._driver = None
            self._schema_initialized = False
            logger.info("Memgraph driver closed")

    def _execute(self, query, params=None, timeout=None):
        """Execute a Cypher query and return results as list of dicts.

        ``timeout`` (seconds) makes Memgraph end the query and free its
        connection; without it a query runs until the server's own limit.
        """
        driver = self._get_driver()
        try:
            with driver.session() as session:
                result = session.run(Query(query, timeout=timeout) if timeout else query, params or {})
                return [dict(record) for record in result]
        except Exception as e:
            logger.error(f"Memgraph query error: {sanitize(e)}\nQuery: {sanitize(query)}\nParams: {sanitize(params)}")
            raise

    def _execute_no_fetch(self, query, params=None):
        """Execute a Cypher query that returns no results."""
        driver = self._get_driver()
        try:
            with driver.session() as session:
                session.run(query, params or {})
        except Exception as e:
            logger.error(f"Memgraph execute error: {sanitize(e)}\nQuery: {sanitize(query)}")
            raise

    # =========================================================================
    # Schema Initialization
    # =========================================================================

    def ensure_schema(self):
        """Create constraints and indexes if they don't exist."""
        statements = [
            "CREATE CONSTRAINT ON (s:Service) ASSERT s.id IS UNIQUE;",
            "CREATE CONSTRAINT ON (i:Incident) ASSERT i.id IS UNIQUE;",
            "CREATE CONSTRAINT ON (c:Change) ASSERT c.id IS UNIQUE;",
            "CREATE INDEX ON :Service(user_id);",
            "CREATE INDEX ON :Service(org_id);",
            "CREATE INDEX ON :Service(name);",
            "CREATE INDEX ON :Service(user_id, name);",
            "CREATE INDEX ON :Service(resource_type);",
            "CREATE INDEX ON :Service(provider);",
            "CREATE INDEX ON :Service(cloud_resource_id);",
            "CREATE INDEX ON :Service(endpoint);",
            "CREATE INDEX ON :Service(vpc_id);",
            "CREATE INDEX ON :Incident(user_id);",
            "CREATE INDEX ON :Incident(postgres_id);",
            "CREATE INDEX ON :Change(user_id);",
        ]
        for stmt in statements:
            try:
                self._execute_no_fetch(stmt)
            except Exception:
                pass  # Constraint/index may already exist
        logger.info("Memgraph schema initialized")

    # =========================================================================
    # Service CRUD
    # =========================================================================

    def upsert_service(self, user_id, name, resource_type, provider, *, org_id=None, added_by_hand=False, **props):
        """Create or update a Service node, under ``org_id`` or else the user's org now.

        ``added_by_hand`` marks a service a person entered: discovery will not
        find it again, so the stale clean-up leaves it alone.
        """
        query = """
        MERGE (s:Service {id: $id})
        ON CREATE SET
            s.user_id = $user_id,
            s.org_id = $org_id,
            s.name = $name,
            s.display_name = $display_name,
            s.resource_type = $resource_type,
            s.sub_type = $sub_type,
            s.provider = $provider,
            s.region = $region,
            s.zone = $zone,
            s.cluster_name = $cluster_name,
            s.namespace = $namespace,
            s.vpc_id = $vpc_id,
            s.cloud_resource_id = $cloud_resource_id,
            s.endpoint = $endpoint,
            s.criticality = $criticality,
            s.team_owner = $team_owner,
            s.aws_account_id = $aws_account_id,
            s.metadata = $metadata,
            s.added_by_hand = $added_by_hand,
            s.created_at = localDateTime(),
            s.updated_at = localDateTime()
        ON MATCH SET
            s.org_id = $org_id,
            s.stale = false,
            s.added_by_hand = coalesce(s.added_by_hand, false) OR $added_by_hand,
            s.display_name = $display_name,
            s.resource_type = $resource_type,
            s.sub_type = $sub_type,
            s.region = $region,
            s.zone = $zone,
            s.cluster_name = $cluster_name,
            s.namespace = $namespace,
            s.vpc_id = $vpc_id,
            s.cloud_resource_id = $cloud_resource_id,
            s.endpoint = $endpoint,
            s.criticality = $criticality,
            s.team_owner = $team_owner,
            s.aws_account_id = $aws_account_id,
            s.metadata = $metadata,
            s.updated_at = localDateTime()
        RETURN s;
        """
        svc_data = {**props, "resource_type": resource_type}
        params = self._build_service_row(user_id, name, provider, svc_data)
        params["user_id"] = user_id
        params["org_id"] = org_id or _org_of(user_id)
        params["added_by_hand"] = bool(added_by_hand)
        self._drop_links_from_another_org([params["id"]], params["org_id"])
        results = self._execute(query, params)
        return self._node_to_dict(results[0]["s"]) if results else None

    def _drop_links_from_another_org(self, service_ids, org_id):
        """Remove the links of services about to be written for an org they were not in.

        A service is kept under the user who found it. When that user has
        moved and finds it again, it becomes the new org's; its links were
        found in the old one and say nothing about the new.
        """
        self._execute(
            "MATCH (s:Service)-[r:DEPENDS_ON]-() "
            "WHERE s.id IN $ids AND s.org_id IS NOT NULL AND s.org_id <> $org_id DELETE r;",
            {"ids": list(service_ids), "org_id": org_id},
        )

    def batch_upsert_services(self, user_id, services, org_id=None):
        """Upsert multiple services in a single UNWIND query. Returns count.

        ``org_id`` is the org the services were discovered for; without it,
        the user's org at this moment.
        """
        if not services:
            return 0
        try:
            org_id = org_id or _org_of(user_id)
        except LookupError:
            logger.exception("Batch upsert services skipped")
            return 0

        rows = []
        for svc in services:
            try:
                rows.append(self._build_service_row(user_id, svc["name"], svc["provider"], svc))
            except (KeyError, TypeError) as e:
                logger.warning(f"Skipping malformed service {svc.get('name', '?')}: {e}")

        if not rows:
            return 0

        query = """
        UNWIND $services AS svc
        MERGE (s:Service {id: svc.id})
        ON CREATE SET
            s.user_id = $user_id,
            s.org_id = $org_id,
            s.name = svc.name,
            s.display_name = svc.display_name,
            s.resource_type = svc.resource_type,
            s.sub_type = svc.sub_type,
            s.provider = svc.provider,
            s.region = svc.region,
            s.zone = svc.zone,
            s.cluster_name = svc.cluster_name,
            s.namespace = svc.namespace,
            s.vpc_id = svc.vpc_id,
            s.cloud_resource_id = svc.cloud_resource_id,
            s.endpoint = svc.endpoint,
            s.criticality = svc.criticality,
            s.team_owner = svc.team_owner,
            s.aws_account_id = svc.aws_account_id,
            s.metadata = svc.metadata,
            s.created_at = localDateTime(),
            s.updated_at = localDateTime()
        ON MATCH SET
            s.org_id = $org_id,
            s.stale = false,
            s.display_name = svc.display_name,
            s.resource_type = svc.resource_type,
            s.sub_type = svc.sub_type,
            s.region = svc.region,
            s.zone = svc.zone,
            s.cluster_name = svc.cluster_name,
            s.namespace = svc.namespace,
            s.vpc_id = svc.vpc_id,
            s.cloud_resource_id = svc.cloud_resource_id,
            s.endpoint = svc.endpoint,
            s.criticality = svc.criticality,
            s.team_owner = svc.team_owner,
            s.aws_account_id = svc.aws_account_id,
            s.metadata = svc.metadata,
            s.updated_at = localDateTime()
        RETURN count(s) AS total;
        """
        try:
            self._drop_links_from_another_org([row["id"] for row in rows], org_id)
            results = self._execute(query, {"user_id": user_id, "org_id": org_id, "services": rows})
            return results[0]["total"] if results else 0
        except Exception as e:
            logger.error(f"Batch upsert services failed: {e}, falling back to individual inserts")
            count = 0
            for svc in services:
                try:
                    self.upsert_service(
                        user_id=user_id,
                        name=svc["name"],
                        resource_type=svc["resource_type"],
                        provider=svc["provider"],
                        org_id=org_id,
                        **{k: v for k, v in svc.items() if k not in ("name", "resource_type", "provider", "org_id")},
                    )
                    count += 1
                except Exception as e2:
                    logger.warning(f"Failed to upsert service {svc.get('name')}: {e2}")
            return count

    def get_service(self, user_id, name, service_id=None):
        """Get a single service by name with its direct dependencies.

        Two services can share a name (one in AWS, one in a cluster);
        ``service_id`` says which.
        """
        query = """
        MATCH (s:Service {user_id: $user_id, name: $name})
        WHERE $service_id IS NULL OR s.id = $service_id
        OPTIONAL MATCH (s)-[r:DEPENDS_ON]->(upstream:Service)
        OPTIONAL MATCH (downstream:Service)-[r2:DEPENDS_ON]->(s)
        RETURN s,
            collect(DISTINCT {name: upstream.name, type: r.dependency_type, confidence: r.confidence}) AS upstream,
            collect(DISTINCT {name: downstream.name, type: r2.dependency_type, confidence: r2.confidence}) AS downstream;
        """
        results = self._execute(query, {"user_id": user_id, "name": name, "service_id": service_id})
        if not results:
            return None
        row = results[0]
        svc = self._node_to_dict(row["s"])
        svc["upstream"] = [u for u in row.get("upstream", []) if u.get("name")]
        svc["downstream"] = [d for d in row.get("downstream", []) if d.get("name")]
        return svc

    def list_services(self, user_id, resource_type=None, provider=None):
        """List all services for a user, optionally filtered."""
        conditions = ["s.user_id = $user_id"]
        params = {"user_id": user_id}
        if resource_type:
            conditions.append("s.resource_type = $resource_type")
            params["resource_type"] = resource_type
        if provider:
            conditions.append("s.provider = $provider")
            params["provider"] = provider
        where = " AND ".join(conditions)
        query = f"MATCH (s:Service) WHERE {where} RETURN s ORDER BY s.name;"
        results = self._execute(query, params)
        return [self._node_to_dict(r["s"]) for r in results]

    def delete_service(self, user_id, name):
        """Delete a service and all its edges."""
        query = """
        MATCH (s:Service {user_id: $user_id, name: $name})
        DETACH DELETE s
        RETURN count(s) AS deleted;
        """
        results = self._execute(query, {"user_id": user_id, "name": name})
        return results[0]["deleted"] > 0 if results else False

    def find_service_by_endpoint(self, user_id, endpoint):
        """Look up a service by its connection endpoint."""
        query = """
        MATCH (s:Service {user_id: $user_id})
        WHERE s.endpoint CONTAINS $endpoint
        RETURN s LIMIT 1;
        """
        results = self._execute(query, {"user_id": user_id, "endpoint": endpoint})
        return self._node_to_dict(results[0]["s"]) if results else None

    def find_service_by_cloud_id(self, user_id, cloud_resource_id):
        """Look up a service by cloud provider resource ID."""
        query = """
        MATCH (s:Service {user_id: $user_id, cloud_resource_id: $cloud_resource_id})
        RETURN s LIMIT 1;
        """
        results = self._execute(query, {"user_id": user_id, "cloud_resource_id": cloud_resource_id})
        return self._node_to_dict(results[0]["s"]) if results else None

    # =========================================================================
    # Dependency CRUD
    # =========================================================================

    def upsert_dependency(self, user_id, from_service, to_service, dep_type, confidence, discovered_from):
        """Create or update a DEPENDS_ON edge."""
        from_id = self._resolve_service_id(user_id, from_service)
        to_id = self._resolve_service_id(user_id, to_service)
        if not from_id or not to_id:
            return None

        discovered_list = discovered_from if isinstance(discovered_from, list) else [discovered_from]
        query = """
        MATCH (a:Service {id: $from_id})
        MATCH (b:Service {id: $to_id})
        MERGE (a)-[r:DEPENDS_ON]->(b)
        ON CREATE SET
            r.dependency_type = $dep_type,
            r.discovered_from = $discovered_from,
            r.confidence = $confidence,
            r.first_seen = localDateTime(),
            r.last_seen = localDateTime()
        ON MATCH SET
            r.dependency_type = $dep_type,
            r.confidence = CASE
                WHEN $confidence > r.confidence THEN $confidence
                ELSE r.confidence
            END,
            r.last_seen = localDateTime()
        RETURN a.name AS from_name, b.name AS to_name, r.dependency_type AS dep_type, r.confidence AS confidence;
        """
        params = {
            "from_id": from_id,
            "to_id": to_id,
            "dep_type": dep_type,
            "confidence": confidence,
            "discovered_from": discovered_list,
        }
        results = self._execute(query, params)
        return results[0] if results else None

    def batch_upsert_dependencies(self, user_id, deps):
        """Upsert multiple edges in a single UNWIND query. Returns count."""
        if not deps:
            return 0

        rows = []
        for dep in deps:
            try:
                discovered = dep.get("discovered_from", ["unknown"])
                if not isinstance(discovered, list):
                    discovered = [discovered]
                rows.append({
                    "from_service": dep["from_service"],
                    "to_service": dep["to_service"],
                    "dep_type": dep.get("dependency_type", "http"),
                    "confidence": dep.get("confidence", 0.5),
                    "discovered_from": discovered,
                })
            except (KeyError, TypeError) as e:
                logger.warning(f"Skipping malformed dependency {dep}: {e}")

        if not rows:
            return 0

        query = """
        UNWIND $deps AS dep
        MATCH (a:Service {user_id: $user_id, name: dep.from_service})
        MATCH (b:Service {user_id: $user_id, name: dep.to_service})
        MERGE (a)-[r:DEPENDS_ON]->(b)
        ON CREATE SET
            r.dependency_type = dep.dep_type,
            r.discovered_from = dep.discovered_from,
            r.confidence = dep.confidence,
            r.first_seen = localDateTime(),
            r.last_seen = localDateTime()
        ON MATCH SET
            r.dependency_type = dep.dep_type,
            r.confidence = CASE
                WHEN dep.confidence > r.confidence THEN dep.confidence
                ELSE r.confidence
            END,
            r.last_seen = localDateTime()
        RETURN count(r) AS total;
        """
        try:
            results = self._execute(query, {"user_id": user_id, "deps": rows})
            return results[0]["total"] if results else 0
        except Exception as e:
            logger.error(f"Batch upsert dependencies failed: {e}, falling back to individual inserts")
            count = 0
            for dep in deps:
                try:
                    result = self.upsert_dependency(
                        user_id=user_id,
                        from_service=dep["from_service"],
                        to_service=dep["to_service"],
                        dep_type=dep.get("dependency_type", "http"),
                        confidence=dep.get("confidence", 0.5),
                        discovered_from=dep.get("discovered_from", ["unknown"]),
                    )
                    if result:
                        count += 1
                except Exception as e2:
                    logger.warning(f"Failed to upsert dependency {dep}: {e2}")
            return count

    def get_dependencies(self, user_id, service_name, direction="both"):
        """Get upstream and/or downstream dependencies."""
        result = {"upstream": [], "downstream": []}
        if direction in ("both", "upstream"):
            query = """
            MATCH (s:Service {user_id: $user_id, name: $name})-[r:DEPENDS_ON]->(upstream:Service)
            RETURN upstream.name AS name, r.dependency_type AS dependency_type, r.confidence AS confidence;
            """
            result["upstream"] = self._execute(query, {"user_id": user_id, "name": service_name})
        if direction in ("both", "downstream"):
            query = """
            MATCH (downstream:Service)-[r:DEPENDS_ON]->(s:Service {user_id: $user_id, name: $name})
            RETURN downstream.name AS name, r.dependency_type AS dependency_type, r.confidence AS confidence;
            """
            result["downstream"] = self._execute(query, {"user_id": user_id, "name": service_name})
        return result

    def remove_dependency(self, user_id, from_service, to_service):
        """Remove a specific DEPENDS_ON edge."""
        from_id = self._resolve_service_id(user_id, from_service)
        to_id = self._resolve_service_id(user_id, to_service)
        if not from_id or not to_id:
            return False
        query = """
        MATCH (a:Service {id: $from_id})-[r:DEPENDS_ON]->(b:Service {id: $to_id})
        DELETE r
        RETURN count(r) AS deleted;
        """
        results = self._execute(query, {"from_id": from_id, "to_id": to_id})
        return results[0]["deleted"] > 0 if results else False

    # =========================================================================
    # Graph Traversal
    # =========================================================================

    def get_all_downstream(self, user_id, service_name, max_depth=10):
        """All services that depend on this service (directly or transitively)."""
        service_id = self._resolve_service_id(user_id, service_name)
        if not service_id:
            return []
        query = f"""
        MATCH path = (target:Service {{id: $service_id}})<-[:DEPENDS_ON*1..{max_depth}]-(downstream:Service)
        WHERE downstream.user_id = $user_id
        RETURN DISTINCT downstream.name AS name, downstream.resource_type AS resource_type,
               downstream.provider AS provider, length(path) AS depth
        ORDER BY depth;
        """
        return self._execute(query, {"service_id": service_id, "user_id": user_id})

    def get_all_upstream(self, user_id, service_name, max_depth=10):
        """All services this service depends on (directly or transitively)."""
        service_id = self._resolve_service_id(user_id, service_name)
        if not service_id:
            return []
        query = f"""
        MATCH path = (source:Service {{id: $service_id}})-[:DEPENDS_ON*1..{max_depth}]->(upstream:Service)
        WHERE upstream.user_id = $user_id
        RETURN DISTINCT upstream.name AS name, upstream.resource_type AS resource_type,
               upstream.provider AS provider, length(path) AS depth
        ORDER BY depth;
        """
        return self._execute(query, {"service_id": service_id, "user_id": user_id})

    def are_connected(self, user_id, service_a, service_b):
        """Check if two services have any dependency path between them."""
        id_a = self._resolve_service_id(user_id, service_a)
        id_b = self._resolve_service_id(user_id, service_b)
        if not id_a or not id_b:
            return False
        query = """
        MATCH path = shortestPath(
            (a:Service {id: $id_a})-[:DEPENDS_ON*]-(b:Service {id: $id_b})
        )
        RETURN length(path) AS hops;
        """
        results = self._execute(query, {"id_a": id_a, "id_b": id_b})
        return len(results) > 0

    def get_shortest_path(self, user_id, service_a, service_b):
        """Shortest dependency path between two services."""
        id_a = self._resolve_service_id(user_id, service_a)
        id_b = self._resolve_service_id(user_id, service_b)
        if not id_a or not id_b:
            return []
        query = """
        MATCH path = shortestPath(
            (a:Service {id: $id_a})-[:DEPENDS_ON*]-(b:Service {id: $id_b})
        )
        RETURN [n IN nodes(path) | n.name] AS path_names, length(path) AS hops;
        """
        results = self._execute(query, {"id_a": id_a, "id_b": id_b})
        return results[0] if results else {}

    # =========================================================================
    # Impact Analysis
    # =========================================================================

    def get_impact_radius(self, user_id, service_name):
        """Returns categorized downstream services by depth and criticality."""
        downstream = self.get_all_downstream(user_id, service_name)
        impact = {"critical": [], "high": [], "medium": [], "low": []}
        for svc in downstream:
            depth = svc.get("depth", 1)
            if depth <= 1:
                impact["critical"].append(svc["name"])
            elif depth <= 2:
                impact["high"].append(svc["name"])
            elif depth <= 3:
                impact["medium"].append(svc["name"])
            else:
                impact["low"].append(svc["name"])
        return {
            "service": service_name,
            "impact": impact,
            "total_affected": len(downstream),
        }

    def get_critical_services(self, user_id):
        """Services ranked by PageRank score."""
        try:
            query = """
            CALL pagerank.get()
            YIELD node, rank
            WHERE node:Service AND node.user_id = $user_id
            RETURN node.name AS service, node.resource_type AS type,
                   node.provider AS provider, rank
            ORDER BY rank DESC
            LIMIT 20;
            """
            return self._execute(query, {"user_id": user_id})
        except Exception as e:
            logger.warning(f"PageRank not available: {e}")
            return []

    def get_single_points_of_failure(self, user_id):
        """Services that are graph bridges."""
        try:
            query = """
            CALL bridges.get()
            YIELD node1, node2
            WHERE node1:Service AND node1.user_id = $user_id
            RETURN DISTINCT node1.name AS service, node1.resource_type AS type;
            """
            return self._execute(query, {"user_id": user_id})
        except Exception as e:
            logger.warning(f"Bridges algorithm not available: {e}")
            return []

    # =========================================================================
    # Incident Linking
    # =========================================================================

    def link_incident_to_service(self, user_id, postgres_id, service_name, relationship="AFFECTED", **props):
        """Create Incident node (if needed) and link to Service."""
        incident_id = self._make_incident_id(user_id, postgres_id)
        service_id = self._resolve_service_id(user_id, service_name)
        if not service_id:
            return None
        query = f"""
        MERGE (i:Incident {{id: $incident_id}})
        ON CREATE SET
            i.user_id = $user_id,
            i.postgres_id = $postgres_id,
            i.title = $title,
            i.severity = $severity,
            i.status = $status,
            i.started_at = localDateTime()
        WITH i
        MATCH (s:Service {{id: $service_id}})
        MERGE (i)-[r:{relationship}]->(s)
        ON CREATE SET r.detected_at = localDateTime()
        RETURN i, s;
        """
        params = {
            "incident_id": incident_id,
            "user_id": user_id,
            "postgres_id": postgres_id,
            "title": props.get("title", ""),
            "severity": props.get("severity", "medium"),
            "status": props.get("status", "active"),
            "service_id": service_id,
        }
        results = self._execute(query, params)
        return {"incident_id": incident_id, "service": service_name} if results else None

    def set_root_cause(self, user_id, postgres_id, service_name, confidence, identified_by="rca_agent"):
        """Set CAUSED_BY edge from Incident to Service."""
        incident_id = self._make_incident_id(user_id, postgres_id)
        service_id = self._resolve_service_id(user_id, service_name)
        if not service_id:
            return None
        query = """
        MATCH (i:Incident {id: $incident_id})
        MATCH (s:Service {id: $service_id})
        MERGE (i)-[r:CAUSED_BY]->(s)
        ON CREATE SET
            r.confidence = $confidence,
            r.identified_by = $identified_by,
            r.identified_at = localDateTime()
        ON MATCH SET
            r.confidence = $confidence,
            r.identified_by = $identified_by,
            r.identified_at = localDateTime()
        RETURN i, s;
        """
        params = {
            "incident_id": incident_id,
            "service_id": service_id,
            "confidence": confidence,
            "identified_by": identified_by,
        }
        results = self._execute(query, params)
        return {"incident_id": incident_id, "root_cause": service_name} if results else None

    def get_incident_services(self, user_id, postgres_id):
        """Get all services affected by and causing an incident."""
        incident_id = self._make_incident_id(user_id, postgres_id)
        query = """
        MATCH (i:Incident {id: $incident_id})
        OPTIONAL MATCH (i)-[:AFFECTED]->(affected:Service)
        OPTIONAL MATCH (i)-[cb:CAUSED_BY]->(root:Service)
        RETURN
            collect(DISTINCT affected.name) AS affected_services,
            root.name AS root_cause,
            cb.confidence AS root_cause_confidence;
        """
        results = self._execute(query, {"incident_id": incident_id})
        if not results:
            return None
        row = results[0]
        return {
            "affected_services": row.get("affected_services", []),
            "root_cause": row.get("root_cause"),
            "root_cause_confidence": row.get("root_cause_confidence"),
        }

    # =========================================================================
    # Change Tracking
    # =========================================================================

    def record_change(self, user_id, change_type, service_name, **props):
        """Create a Change node and DEPLOYED_TO edge."""
        import uuid
        change_id = str(uuid.uuid4())
        service_id = self._resolve_service_id(user_id, service_name)
        if not service_id:
            return None
        query = """
        CREATE (c:Change {
            id: $change_id,
            user_id: $user_id,
            change_type: $change_type,
            service_name: $service_name,
            commit_sha: $commit_sha,
            deployed_by: $deployed_by,
            details: $details,
            created_at: localDateTime()
        })
        WITH c
        MATCH (s:Service {id: $service_id})
        CREATE (c)-[:DEPLOYED_TO]->(s)
        RETURN c;
        """
        params = {
            "change_id": change_id,
            "user_id": user_id,
            "change_type": change_type,
            "service_name": service_name,
            "commit_sha": props.get("commit_sha", ""),
            "deployed_by": props.get("deployed_by", ""),
            "details": json.dumps(props.get("details", {})),
            "service_id": service_id,
        }
        self._execute(query, params)
        return {"change_id": change_id, "service": service_name}

    def get_recent_changes(self, user_id, service_name, hours=24):
        """Get changes deployed to a service in the last N hours."""
        service_id = self._resolve_service_id(user_id, service_name)
        if not service_id:
            return []
        query = """
        MATCH (c:Change)-[:DEPLOYED_TO]->(s:Service {id: $service_id})
        WHERE c.created_at > localDateTime() - duration({hour: $hours})
        RETURN c.id AS change_id, c.change_type AS change_type,
               c.commit_sha AS commit_sha, c.deployed_by AS deployed_by,
               c.details AS details, c.created_at AS created_at
        ORDER BY c.created_at DESC;
        """
        return self._execute(query, {"service_id": service_id, "hours": hours})

    def link_incident_to_change(self, user_id, postgres_id, change_id, confidence):
        """Create TRIGGERED_BY edge."""
        incident_id = self._make_incident_id(user_id, postgres_id)
        query = """
        MATCH (i:Incident {id: $incident_id})
        MATCH (c:Change {id: $change_id})
        MERGE (i)-[r:TRIGGERED_BY]->(c)
        ON CREATE SET r.confidence = $confidence, r.time_delta_minutes = 0
        RETURN i, c;
        """
        results = self._execute(query, {
            "incident_id": incident_id,
            "change_id": change_id,
            "confidence": confidence,
        })
        return bool(results)

    # =========================================================================
    # Full Graph Export
    # =========================================================================

    def export_graph(self, user_id):
        """Returns full user graph as {nodes, edges}."""
        nodes_query = """
        MATCH (s:Service {user_id: $user_id})
        RETURN s;
        """
        edges_query = """
        MATCH (a:Service {user_id: $user_id})-[r:DEPENDS_ON]->(b:Service {user_id: $user_id})
        RETURN a.name AS source, b.name AS target,
               r.dependency_type AS dependency_type,
               r.confidence AS confidence,
               r.discovered_from AS discovered_from;
        """
        nodes = [self._node_to_dict(r["s"]) for r in self._execute(nodes_query, {"user_id": user_id})]
        edges = self._execute(edges_query, {"user_id": user_id})
        return {"nodes": nodes, "edges": edges}

    def get_graph_stats(self, user_id):
        """Returns graph statistics."""
        query = """
        MATCH (s:Service {user_id: $user_id})
        WITH count(s) AS total_services,
             collect(s.resource_type) AS types,
             collect(s.provider) AS providers
        OPTIONAL MATCH (:Service {user_id: $user_id})-[r:DEPENDS_ON]->(:Service {user_id: $user_id})
        WITH total_services, types, providers, count(r) AS total_deps
        RETURN total_services, total_deps, types, providers;
        """
        results = self._execute(query, {"user_id": user_id})
        if not results:
            return {"total_services": 0, "total_dependencies": 0}
        row = results[0]
        return {
            "total_services": row.get("total_services", 0),
            "total_dependencies": row.get("total_deps", 0),
            "services_by_type": dict(Counter(t for t in row.get("types", []) if t)),
            "services_by_provider": dict(Counter(p for p in row.get("providers", []) if p)),
        }

    # =========================================================================
    # An org's services (the investigation context reads these)
    # =========================================================================

    def org_services(self, org_id):
        """``id``, ``name`` and ``provider`` of every service discovered for an org and seen lately.

        A service the daily clean-up has marked stale is left out: nothing has
        found it for a week (its resource is gone, or whoever discovered it has
        left the org). A cluster is left out too: it is where services run, and
        every alert from it carries its name. A Kubernetes Service is stored as
        ``svc/<name>``; the name is given without that.
        """
        return self._execute(
            "MATCH (s:Service {org_id: $org_id}) "
            f"WHERE NOT coalesce(s.stale, false) AND {_not_a_cluster('s')} "
            f"RETURN s.id AS id, {_plain_name('s')} AS name, s.provider AS provider;",
            {"org_id": org_id}, timeout=ORG_READ_TIMEOUT_SECONDS,
        )

    def org_neighbours(self, org_id, service_ids, limit, among=None):
        """What the given services depend on (``upstream``) and what depends on them.

        A link between two of the given services is kept: it is part of the answer.
        Each row says which of the given services it is a link ``of``. ``limit``
        is per service and side, first by name, so one service with many links
        never takes the place of another's. ``among``, when given, is the ids a
        neighbour may have: the limit then counts only those. Stale services,
        clusters and the ``svc/`` prefix are treated as in ``org_services``, and
        a link less sure than ``MIN_LINK_CONFIDENCE`` (two services that only
        share a network) is not a dependency.
        """
        params = {
            "org_id": org_id, "ids": list(service_ids), "limit": limit,
            "among": None if among is None else list(among), "sure": MIN_LINK_CONFIDENCE,
        }
        returning = (
            "WHERE s.id IN $ids AND NOT coalesce(s.stale, false) AND NOT coalesce(n.stale, false) "
            f"AND {_not_a_cluster('n')} AND coalesce(r.confidence, 1.0) >= $sure "
            "AND ($among IS NULL OR n.id IN $among) "
            f"WITH DISTINCT s, n, {_plain_name('n')} AS name ORDER BY name, n.id "
            "WITH s, collect({id: n.id, name: name, provider: n.provider})[..$limit] AS linked "
            "UNWIND linked AS l "
            "RETURN s.id AS of, l.id AS id, l.name AS name, l.provider AS provider ORDER BY of, name, id;"
        )
        return {
            "upstream": self._execute(
                "MATCH (s:Service {org_id: $org_id})-[r:DEPENDS_ON]->(n:Service {org_id: $org_id}) "
                + returning, params, timeout=ORG_READ_TIMEOUT_SECONDS),
            "downstream": self._execute(
                "MATCH (n:Service {org_id: $org_id})-[r:DEPENDS_ON]->(s:Service {org_id: $org_id}) "
                + returning, params, timeout=ORG_READ_TIMEOUT_SECONDS),
        }

    # =========================================================================
    # Stale Service Management
    # =========================================================================

    def delete_services_for_provider(self, user_id, provider):
        """Delete all Service nodes (and their edges) for a user/provider pair.

        Called immediately when a cloud provider is disconnected so that
        stale infrastructure nodes are not left behind in the graph.
        """
        query = """
        MATCH (s:Service {user_id: $user_id, provider: $provider})
        DETACH DELETE s
        RETURN count(s) AS deleted;
        """
        results = self._execute(query, {"user_id": user_id, "provider": provider})
        deleted = results[0]["deleted"] if results else 0
        logger.info(
            "[MemgraphClient] Deleted %d Service nodes for user=%s provider=%s",
            deleted, sanitize(user_id), sanitize(provider),
        )
        return deleted

    def delete_services_for_cluster(self, user_id, cluster_name):
        """Delete all Service nodes (and their edges) for a specific kubectl cluster.

        Used when a single cluster is disconnected so that only its nodes are
        removed, leaving other clusters' nodes intact.
        """
        query = """
        MATCH (s:Service {user_id: $user_id, provider: "kubectl", cluster_name: $cluster_name})
        DETACH DELETE s
        RETURN count(s) AS deleted;
        """
        results = self._execute(query, {"user_id": user_id, "cluster_name": cluster_name})
        deleted = results[0]["deleted"] if results else 0
        logger.info(
            "[MemgraphClient] Deleted %d Service nodes for user=%s cluster=%s",
            deleted, sanitize(user_id), sanitize(cluster_name),
        )
        return deleted

    def delete_services_for_aws_account(self, user_id, aws_account_id):
        """Delete Service nodes for a single AWS account, leaving other accounts intact.

        Uses the aws_account_id property set during discovery rather than the
        provider field, so only the disconnected account's nodes are removed.
        """
        query = """
        MATCH (s:Service {user_id: $user_id, provider: "aws", aws_account_id: $aws_account_id})
        DETACH DELETE s
        RETURN count(s) AS deleted;
        """
        results = self._execute(query, {"user_id": user_id, "aws_account_id": aws_account_id})
        deleted = results[0]["deleted"] if results else 0
        logger.info(
            "[MemgraphClient] Deleted %d Service nodes for user=%s aws_account=%s",
            deleted, sanitize(user_id), sanitize(aws_account_id),
        )
        return deleted

    def mark_stale_services(self, stale_days=7):
        """Mark every service not updated in N days as stale, whoever discovered it.

        Not per user: a service is kept under the user whose discovery found
        it, and that user can have left the org or stopped being the one
        discovery runs as. Their services are then never found again, and are
        marked here like any other. A service a person added by hand is never
        found by discovery, so it is left alone here and in
        ``delete_stale_services``.
        """
        query = f"""
        MATCH (s:Service)
        WHERE s.updated_at < localDateTime() - duration({{day: $days}}) AND {_NOT_BY_HAND}
        SET s.stale = true
        RETURN count(s) AS marked;
        """
        results = self._execute(query, {"days": stale_days, "by_hand": HAND_ADDED_PROVIDER})
        return results[0]["marked"] if results else 0

    def delete_stale_services(self, members, stale_days=30):
        """Delete stale services, not updated in ``stale_days``, of someone no longer in their org.

        ``members`` is every ``(user id, org id)`` there is now. A member's own
        services stay however old: the tools and pages that read the map by
        user show them. What is deleted is what no one can reach any more: the
        services of a user who was removed or has moved to another org.
        """
        query = f"""
        MATCH (s:Service {{stale: true}})
        WHERE s.updated_at < localDateTime() - duration({{day: $days}}) AND {_NOT_BY_HAND}
          AND NOT (s.user_id + '|' + coalesce(s.org_id, '')) IN $members
        DETACH DELETE s
        RETURN count(s) AS deleted;
        """
        owners = sorted({f"{user}|{org}" for user, org in members} | {f"{user}|" for user, _ in members})
        if not owners:
            # Nobody listed is a failed read, not an empty install: with no one to keep, all would go
            return 0
        results = self._execute(query, {"days": stale_days, "by_hand": HAND_ADDED_PROVIDER, "members": owners})
        deleted = results[0]["deleted"] if results else 0
        logger.info("[MemgraphClient] Deleted %d stale Service nodes (>%dd)", deleted, stale_days)
        return deleted

    # =========================================================================
    # Helpers
    # =========================================================================

    def _resolve_service_id(self, user_id, service_name_or_id):
        """Resolve a service name to its full ID. If already an ID, return as-is."""
        if ":" in service_name_or_id and service_name_or_id.count(":") >= 2:
            return service_name_or_id
        query = """
        MATCH (s:Service {user_id: $user_id, name: $name})
        RETURN s.id AS id LIMIT 1;
        """
        results = self._execute(query, {"user_id": user_id, "name": service_name_or_id})
        return results[0]["id"] if results else None

    @staticmethod
    def _node_to_dict(node):
        """Convert a Memgraph node to a plain dict with JSON-safe values."""
        if isinstance(node, dict):
            raw = dict(node)
        else:
            try:
                raw = dict(node.items()) if hasattr(node, "items") else dict(node)
            except Exception as e:
                logger.error(f"Failed to convert node to dict: {e}")
                return {"id": str(node)}
        for k, v in raw.items():
            if hasattr(v, "isoformat"):
                raw[k] = v.isoformat()
            elif not isinstance(v, (str, int, float, bool, list, dict, type(None))):
                raw[k] = str(v)
        return raw

    @staticmethod
    def _make_service_id(user_id, provider, name):
        return f"{user_id}:{provider}:{name}"

    @staticmethod
    def _make_incident_id(user_id, postgres_id):
        return f"{user_id}:{postgres_id}"

    @staticmethod
    def _build_service_row(user_id, name, provider, svc):
        """Build the property dict shared by upsert_service and batch_upsert_services."""
        metadata = svc.get("metadata", {})
        return {
            "id": f"{user_id}:{provider}:{name}",
            "name": name,
            "display_name": svc.get("display_name", name),
            "resource_type": svc.get("resource_type", ""),
            "sub_type": svc.get("sub_type", ""),
            "provider": provider,
            "region": svc.get("region", ""),
            "zone": svc.get("zone", ""),
            "cluster_name": svc.get("cluster_name", ""),
            "namespace": svc.get("namespace", ""),
            "vpc_id": svc.get("vpc_id") or "",
            "cloud_resource_id": svc.get("cloud_resource_id", ""),
            "endpoint": svc.get("endpoint", ""),
            "criticality": svc.get("criticality", "medium"),
            "team_owner": svc.get("team_owner", ""),
            "aws_account_id": svc.get("aws_account_id", ""),
            "metadata": json.dumps(metadata) if isinstance(metadata, dict) else (metadata or "{}"),
        }
