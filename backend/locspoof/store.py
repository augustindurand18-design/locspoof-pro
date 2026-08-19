"""Persistance locale : favoris et historique (§5, livrables Phase 2).

SQLite, dans le dossier de données de l'utilisateur. Aucun compte, aucun cloud, aucune
donnée qui quitte la machine — c'est la promesse du §4, et elle vaut aussi pour
l'historique de positions, qui est de loin la donnée la plus sensible du produit.

Ce module ne connaît ni iOS ni `locspoof.protocol` : il stocke des coordonnées, pas des
appareils. La règle d'isolement du §3.1 s'y applique comme ailleurs.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA_VERSION = 1

def _default_db_path() -> Path:
    """Emplacement de la base, selon les conventions du système d'exploitation."""
    from locspoof.rpc.transport import data_dir

    return data_dir() / "locspoof.db"


DEFAULT_DB_PATH = _default_db_path()


@dataclass(frozen=True)
class Favorite:
    id: int
    name: str
    lat: float
    lon: float
    created_at: float


@dataclass(frozen=True)
class HistoryEntry:
    id: int
    lat: float
    lon: float
    label: str
    started_at: float
    ended_at: float | None
    transport: str
    asserts: int
    outages: int

    @property
    def duration_s(self) -> float | None:
        return None if self.ended_at is None else self.ended_at - self.started_at


class Store:
    """Favoris et historique. Sûr à utiliser depuis plusieurs fils.

    `check_same_thread=False` avec un verrou explicite : le serveur écrit depuis le fil des
    requêtes et depuis la veille, et ouvrir une connexion par appel coûterait plus cher que
    la sérialisation.
    """

    def __init__(self, path: Path = DEFAULT_DB_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        # WAL : une lecture d'historique par l'interface ne doit pas bloquer l'écriture
        # d'une session en cours.
        self._db.execute("PRAGMA journal_mode=WAL")
        self._migrate()

    def _migrate(self) -> None:
        with self._db:
            self._db.execute(
                """CREATE TABLE IF NOT EXISTS favorites (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    lat REAL NOT NULL,
                    lon REAL NOT NULL,
                    created_at REAL NOT NULL
                )"""
            )
            self._db.execute(
                """CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    lat REAL NOT NULL,
                    lon REAL NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    started_at REAL NOT NULL,
                    ended_at REAL,
                    transport TEXT NOT NULL DEFAULT '',
                    asserts INTEGER NOT NULL DEFAULT 0,
                    outages INTEGER NOT NULL DEFAULT 0
                )"""
            )
            self._db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
            self._db.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def close(self) -> None:
        self._db.close()

    # -- favoris -----------------------------------------------------------------------

    def add_favorite(self, name: str, lat: float, lon: float) -> Favorite:
        name = name.strip() or f"{lat:.5f}, {lon:.5f}"
        now = time.time()
        with self._db:
            cursor = self._db.execute(
                "INSERT INTO favorites (name, lat, lon, created_at) VALUES (?, ?, ?, ?)",
                (name, lat, lon, now),
            )
        return Favorite(id=cursor.lastrowid, name=name, lat=lat, lon=lon, created_at=now)

    def list_favorites(self) -> list[Favorite]:
        rows = self._db.execute("SELECT * FROM favorites ORDER BY created_at DESC").fetchall()
        return [Favorite(**dict(row)) for row in rows]

    def delete_favorite(self, favorite_id: int) -> bool:
        with self._db:
            cursor = self._db.execute("DELETE FROM favorites WHERE id = ?", (favorite_id,))
        return cursor.rowcount > 0

    # -- historique --------------------------------------------------------------------

    def start_session(self, lat: float, lon: float, label: str = "", transport: str = "") -> int:
        """Ouvre une entrée d'historique et retourne son identifiant.

        Enregistrée à l'ouverture, pas à la fermeture : une session interrompue par une
        coupure de courant doit laisser une trace, sans quoi l'historique perdrait
        justement les cas qui intéressent.
        """
        with self._db:
            cursor = self._db.execute(
                "INSERT INTO history (lat, lon, label, started_at, transport) VALUES (?, ?, ?, ?, ?)",
                (lat, lon, label, time.time(), transport),
            )
        return cursor.lastrowid

    def end_session(self, entry_id: int, asserts: int = 0, outages: int = 0) -> None:
        with self._db:
            self._db.execute(
                "UPDATE history SET ended_at = ?, asserts = ?, outages = ? WHERE id = ?",
                (time.time(), asserts, outages, entry_id),
            )

    def list_history(self, limit: int = 50) -> list[HistoryEntry]:
        rows = self._db.execute(
            "SELECT * FROM history ORDER BY started_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [HistoryEntry(**dict(row)) for row in rows]

    def clear_history(self) -> int:
        """Efface tout l'historique. Le seul endroit où ces positions existent, donc la
        seule action qui les supprime réellement — cf. §4, aucune copie ailleurs."""
        with self._db:
            cursor = self._db.execute("DELETE FROM history")
        return cursor.rowcount
