"""Immutable native project lists for large hosted FileDirector exports."""

import hashlib
import json
import re

from .database import Database
from .distribution import DistributionExportError


class ExportOwnership:
    @staticmethod
    def save(pack_slug, project_ids):
        projects = json.dumps(sorted(set(project_ids)), separators=(",", ":"))
        digest = hashlib.sha256(f"{pack_slug}\n{projects}".encode()).hexdigest()
        connection = Database.get_connection()
        if connection is None:
            raise DistributionExportError("Could not save the hosted export's native project list.")
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """INSERT INTO export_ownership (digest, pack_slug, project_ids)
                       VALUES (%s, %s, %s) ON DUPLICATE KEY UPDATE digest = digest""",
                    (digest, pack_slug, projects),
                )
            connection.commit()
        except Exception as error:
            connection.rollback()
            raise DistributionExportError("Could not save the hosted export's native project list.") from error
        finally:
            connection.close()
        return digest

    @staticmethod
    def load(pack_slug, digest):
        if not re.fullmatch(r"[0-9a-f]{64}", digest or ""):
            return None
        connection = Database.get_connection()
        if connection is None:
            raise DistributionExportError("Could not read the hosted export's native project list.")
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT project_ids FROM export_ownership WHERE digest = %s AND pack_slug = %s",
                    (digest, pack_slug),
                )
                row = cursor.fetchone()
                return tuple(json.loads(row[0])) if row else None
        finally:
            connection.close()
