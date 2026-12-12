import json

from mysql.connector import IntegrityError, errorcode

from .database import Database, transaction


class DependencyError(ValueError):
    """Base error for invalid mod dependency relationships."""


class CircularDependencyError(DependencyError):
    pass


class DuplicateDependencyError(DependencyError):
    pass


class UnknownDependencyModError(DependencyError):
    pass


class ModDependency:
    @staticmethod
    def graph(cur=None):
        """Read the same saved relationships for previews and build changes."""
        if cur is None:
            with transaction() as cursor:
                return ModDependency.graph(cursor)
        cur.execute(
            """SELECT d.mod_id, d.dependency_mod_id, m.name,
                      COALESCE(m.pretty_name, m.name) AS dependency_name,
                      m.integration_provider, m.integration_project_id,
                      settings.dependency_overrides
               FROM mod_dependencies AS d
               LEFT JOIN mods AS m ON m.id = d.dependency_mod_id
               LEFT JOIN mod_integration_settings AS settings ON settings.mod_id = d.mod_id
               ORDER BY d.mod_id, d.dependency_mod_id"""
        )
        graph = {}
        for row in cur.fetchall() or ():
            graph.setdefault(row["mod_id"], []).append(row)
        return graph

    @staticmethod
    def reachable_edges(graph, roots):
        """Walk saved relationships once per parent, including indirect requirements."""
        pending = list(roots)
        visited = set()
        while pending:
            parent = pending.pop()
            if parent in visited:
                continue
            visited.add(parent)
            for row in graph.get(parent, ()):
                pending.append(row["dependency_mod_id"])
                yield row

    @classmethod
    def inherited_for_build(cls, build_id):
        """Apply active parents' rules to independent updates of their dependencies."""
        with transaction() as cur:
            cur.execute(
                """SELECT DISTINCT v.mod_id
                   FROM build_modversion AS b
                   JOIN modversions AS v ON v.id = b.modversion_id
                   JOIN mod_integration_settings AS s ON s.mod_id = v.mod_id
                   WHERE b.build_id = %s AND s.dependency_overrides IS NOT NULL""",
                (build_id,),
            )
            parents = cur.fetchall()
            if not parents:
                return {}
            graph = cls.graph(cur)
        inherited = {}
        for parent in parents:
            mod_id = parent["mod_id"]
            edges = graph.get(mod_id)
            if not edges:
                continue
            rules = json.loads(edges[0]["dependency_overrides"])
            for edge in cls.reachable_edges(graph, [mod_id]):
                choices = inherited.setdefault(edge["dependency_mod_id"], {})
                for project, slug in rules.items():
                    choices.setdefault(project, set()).add(slug)
        return inherited

    @classmethod
    def conflicts(cls, graph, roots, overrides):
        """A skipped/replaced original must not return through another saved edge."""
        conflicts = []
        for row in cls.reachable_edges(graph, roots):
            project = row.get("integration_project_id")
            if (row.get("integration_provider") == "MODRINTH" and project in overrides
                    and row["name"] != overrides[project]):
                conflicts.append(
                    f'The saved dependency graph still requires "{row["name"]}". '
                    "Remove that Solder dependency before overriding it."
                )
        return list(dict.fromkeys(conflicts))

    @staticmethod
    def check_saved_overrides(graph, mod_id):
        edges = graph.get(mod_id)
        if edges and edges[0].get("dependency_overrides"):
            rules = json.loads(edges[0]["dependency_overrides"])
            conflicts = ModDependency.conflicts(graph, [mod_id], rules)
            if conflicts:
                raise DependencyError(" ".join(conflicts))

    @classmethod
    def build_state(cls, cur, build_id):
        """Validate unchanged parents too. Share this state within one build transaction."""
        graph = cls.graph(cur)
        cur.execute(
            """SELECT DISTINCT modversions.mod_id
               FROM build_modversion
               INNER JOIN modversions
                   ON build_modversion.modversion_id = modversions.id
               WHERE build_modversion.build_id = %s""",
            (build_id,),
        )
        present = {row["mod_id"] for row in (cur.fetchall() or [])}
        for mod_id in present:
            cls.check_saved_overrides(graph, mod_id)
        return graph, present

    @staticmethod
    def _to_api_dependency(row):
        return {
            "id": row["dependency_mod_id"],
            "name": row["name"],
            "pretty_name": row["pretty_name"],
            "side": row["side"],
            "modtype": row["modtype"],
        }

    @classmethod
    def get_by_mod_api(cls, mod_id):
        """Return the declared dependencies for one mod."""
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                """SELECT mod_dependencies.dependency_mod_id,
                          mods.name, mods.pretty_name, mods.side, mods.modtype
                   FROM mod_dependencies
                   INNER JOIN mods
                       ON mod_dependencies.dependency_mod_id = mods.id
                   WHERE mod_dependencies.mod_id = %s
                   ORDER BY mods.name ASC, mods.id ASC""",
                (mod_id,),
            )
            return [cls._to_api_dependency(row) for row in cur.fetchall()]
        finally:
            cur.close()
            conn.close()

    @classmethod
    def get_for_build_api(cls, build_id):
        """Return dependencies keyed by each mod present in a build."""
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                """SELECT DISTINCT mod_dependencies.mod_id,
                          mod_dependencies.dependency_mod_id,
                          dependency.name, dependency.pretty_name,
                          dependency.side, dependency.modtype
                   FROM build_modversion
                   INNER JOIN modversions
                       ON build_modversion.modversion_id = modversions.id
                   INNER JOIN mod_dependencies
                       ON modversions.mod_id = mod_dependencies.mod_id
                   INNER JOIN mods AS dependency
                       ON mod_dependencies.dependency_mod_id = dependency.id
                   WHERE build_modversion.build_id = %s
                   ORDER BY mod_dependencies.mod_id ASC,
                            dependency.name ASC,
                            mod_dependencies.dependency_mod_id ASC""",
                (build_id,),
            )
            dependencies = {}
            for row in cur.fetchall():
                dependencies.setdefault(row["mod_id"], []).append(
                    {
                        "id": row["dependency_mod_id"],
                        "name": row["name"],
                        "pretty_name": row["pretty_name"],
                        "side": row["side"],
                        "modtype": row["modtype"],
                    }
                )
            return dependencies
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def get_management_data(mod_id):
        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                """SELECT mod_dependencies.id,
                          mods.id AS dependency_mod_id,
                          mods.name,
                          mods.pretty_name,
                          mods.integration_provider,
                          COALESCE(maven_repositories.name,
                                   mods.integration_provider)
                              AS integration_label
                   FROM mod_dependencies
                   INNER JOIN mods
                       ON mod_dependencies.dependency_mod_id = mods.id
                   LEFT JOIN maven_artifacts
                       ON maven_artifacts.mod_id = mods.id
                   LEFT JOIN maven_repositories
                       ON maven_artifacts.repository_id = maven_repositories.id
                   WHERE mod_dependencies.mod_id = %s
                   ORDER BY mods.pretty_name, mods.name""",
                (mod_id,),
            )
            dependencies = cur.fetchall() or []

            cur.execute(
                """SELECT mods.id, mods.name, mods.pretty_name,
                          mods.integration_provider,
                          COALESCE(maven_repositories.name,
                                   mods.integration_provider)
                              AS integration_label
                   FROM mods
                   LEFT JOIN maven_artifacts
                       ON maven_artifacts.mod_id = mods.id
                   LEFT JOIN maven_repositories
                       ON maven_artifacts.repository_id = maven_repositories.id
                   WHERE mods.id <> %s
                     AND NOT EXISTS (
                         SELECT 1
                         FROM mod_dependencies
                         WHERE mod_dependencies.mod_id = %s
                           AND mod_dependencies.dependency_mod_id = mods.id
                     )
                   ORDER BY mods.pretty_name, mods.name""",
                (mod_id, mod_id),
            )
            available_mods = cur.fetchall() or []
            return dependencies, available_mods
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def add(mod_id, dependency_mod_id):
        try:
            mod_id = int(mod_id)
            dependency_mod_id = int(dependency_mod_id)
        except (TypeError, ValueError) as error:
            raise UnknownDependencyModError(
                "The selected dependency is invalid."
            ) from error
        if mod_id == dependency_mod_id:
            raise CircularDependencyError("A mod cannot depend on itself.")

        conn = Database.get_connection()
        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                "SELECT id FROM mods WHERE id IN (%s, %s)",
                (mod_id, dependency_mod_id),
            )
            existing_mods = {row["id"] for row in (cur.fetchall() or [])}
            if existing_mods != {mod_id, dependency_mod_id}:
                raise UnknownDependencyModError(
                    "The selected dependency no longer exists."
                )

            cur.execute("SELECT mod_id, dependency_mod_id FROM mod_dependencies")
            relationships = cur.fetchall() or []
            dependencies_by_mod = {}
            for relationship in relationships:
                dependencies_by_mod.setdefault(relationship["mod_id"], set()).add(
                    relationship["dependency_mod_id"]
                )

            if dependency_mod_id in dependencies_by_mod.get(mod_id, set()):
                raise DuplicateDependencyError(
                    "That required dependency is already configured."
                )

            pending = [dependency_mod_id]
            visited = set()
            while pending:
                current = pending.pop()
                if current == mod_id:
                    raise CircularDependencyError(
                        "That relationship would create a dependency cycle."
                    )
                if current in visited:
                    continue
                visited.add(current)
                pending.extend(dependencies_by_mod.get(current, ()))

            cur.execute(
                """INSERT INTO mod_dependencies (mod_id, dependency_mod_id)
                   VALUES (%s, %s)""",
                (mod_id, dependency_mod_id),
            )
            conn.commit()
        except DependencyError:
            conn.rollback()
            raise
        except IntegrityError as error:
            conn.rollback()
            if error.errno == errorcode.ER_DUP_ENTRY:
                raise DuplicateDependencyError(
                    "That required dependency is already configured."
                ) from error
            raise
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def ensure(mod_id, dependency_mod_id):
        """Create a dependency relationship, or reuse the existing one."""
        try:
            ModDependency.add(mod_id, dependency_mod_id)
        except DuplicateDependencyError:
            return False
        return True

    @staticmethod
    def delete(dependency_id, mod_id):
        conn = Database.get_connection()
        cur = conn.cursor()
        try:
            cur.execute(
                """DELETE FROM mod_dependencies
                   WHERE id = %s AND mod_id = %s""",
                (dependency_id, mod_id),
            )
            deleted = cur.rowcount > 0
            conn.commit()
            return deleted
        finally:
            cur.close()
            conn.close()
