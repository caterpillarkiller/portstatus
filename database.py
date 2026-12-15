"""
SQLite database for USCG Port Status Monitor.

Schema (v3):
  cotp_zones      – one row per Captain-of-the-Port zone
  sub_ports       – one row per individual port inside a zone
  status_history  – one row per status CHANGE (not per scrape), for zones and sub-ports

v3 changes (2026-12):
  • status_history.condition now holds OPEN / RESTRICTED / CLOSED / UNKNOWN.
    The hurricane / heavy-weather condition (WHISKEY..ZULU) moved to its own
    column, port_condition. Rows written before v3 hold legacy values
    (NORMAL/WHISKEY/X-RAY/YANKEE/ZULU); normalise_legacy() maps them.
  • A row is only inserted when status, condition, comments or last_changed
    differ from the previous row. Every scrape still bumps last_checked_at.
  • Timestamps are ISO-8601 UTC strings written by Python ("2026-12-12T15:04:05Z").
"""

import sqlite3
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

LEGACY_MAP = {
    # old condition -> (status, port_condition)
    "NORMAL":  ("OPEN", None),
    "WHISKEY": ("RESTRICTED", None),   # old scraper used WHISKEY for any restriction
    "X-RAY":   ("RESTRICTED", None),
    "YANKEE":  ("RESTRICTED", None),
    "ZULU":    ("CLOSED", None),        # old scraper used ZULU for any "Closed"
}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_iso_utc(ts: Optional[str]) -> Optional[str]:
    """Normalise SQLite 'YYYY-MM-DD HH:MM:SS' (UTC) or ISO strings to ISO-8601 with Z."""
    if not ts:
        return None
    if ts.endswith("Z"):
        return ts
    return ts.replace(" ", "T") + "Z"


def normalise_legacy(status: Optional[str], port_condition: Optional[str],
                     comments: Optional[str] = None) -> Tuple[str, Optional[str]]:
    """
    Map pre-v3 rows to the v3 model. The old scraper turned any comment containing
    "RESTRICTION" into WHISKEY (even "OPEN NO RESTRICTIONS"), so legacy
    WHISKEY/X-RAY/YANKEE rows are re-checked against their comments.
    """
    if status in LEGACY_MAP:
        s, c = LEGACY_MAP[status]
        if s == "RESTRICTED" and comments is not None:
            from scraper import classify   # local import: avoid a cycle at module load
            s2, c2 = classify("Open", comments)
            # Only downgrade when comments clearly show no restriction; otherwise keep RESTRICTED
            if s2 == "OPEN":
                s = "OPEN"
            c = c2 or c
        return s, port_condition or c
    return (status or "UNKNOWN"), port_condition


class PortStatusDB:
    """Database context-manager.  Usage:  with PortStatusDB() as db: ..."""

    DB_PATH = "port_status.db"

    def __init__(self, db_path: str = None):
        self.db_path = db_path or self.DB_PATH
        self.conn: Optional[sqlite3.Connection] = None

    def __enter__(self):
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self._create_tables()
        self._migrate()
        return self

    def __exit__(self, exc_type, *args):
        if self.conn:
            if exc_type is None:
                self.conn.commit()
            self.conn.close()

    # ------------------------------------------------------------------
    # schema
    # ------------------------------------------------------------------
    def _create_tables(self):
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS cotp_zones (
                zone_id      INTEGER PRIMARY KEY AUTOINCREMENT,
                zone_name    TEXT UNIQUE NOT NULL,
                latitude     REAL NOT NULL,
                longitude    REAL NOT NULL,
                marsec_level TEXT,
                sector_info  TEXT,
                source_url   TEXT,
                created_at   TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS sub_ports (
                subport_id   INTEGER PRIMARY KEY AUTOINCREMENT,
                zone_id      INTEGER NOT NULL REFERENCES cotp_zones(zone_id),
                port_name    TEXT NOT NULL,
                latitude     REAL NOT NULL,
                longitude    REAL NOT NULL,
                created_at   TEXT DEFAULT (datetime('now')),
                UNIQUE(zone_id, port_name)
            );

            CREATE TABLE IF NOT EXISTS status_history (
                history_id   INTEGER PRIMARY KEY AUTOINCREMENT,
                zone_id      INTEGER REFERENCES cotp_zones(zone_id),
                subport_id   INTEGER REFERENCES sub_ports(subport_id),
                condition    TEXT NOT NULL,
                comments     TEXT,
                last_changed TEXT,
                marsec_level TEXT,
                recorded_at  TEXT DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_status_zone
                ON status_history(zone_id, history_id DESC);
            CREATE INDEX IF NOT EXISTS idx_status_subport
                ON status_history(subport_id, history_id DESC);
        """)

    def _columns(self, table: str) -> set:
        return {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}

    def _migrate(self):
        """Add v3 columns to databases created by older versions."""
        adds = {
            "status_history": [("port_condition", "TEXT"), ("raw_status", "TEXT")],
            "sub_ports": [("last_checked_at", "TEXT"), ("approx_location", "INTEGER DEFAULT 0"),
                          ("retired_at", "TEXT")],
            "cotp_zones": [("last_checked_at", "TEXT"), ("last_parse_ok", "INTEGER DEFAULT 1")],
        }
        for table, cols in adds.items():
            existing = self._columns(table)
            for name, ddl in cols:
                if name not in existing:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        self.conn.commit()

    # ------------------------------------------------------------------
    # upsert helpers
    # ------------------------------------------------------------------
    def upsert_zone(self, zone_name: str, lat: float, lon: float,
                    marsec_level: str = "", sector_info: str = "",
                    source_url: str = "", parse_ok: bool = True) -> int:
        """Insert or update a COTP zone. Returns zone_id."""
        now = utc_now()
        self.conn.execute("""
            INSERT INTO cotp_zones (zone_name, latitude, longitude, marsec_level, sector_info,
                                    source_url, last_checked_at, last_parse_ok)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(zone_name) DO UPDATE SET
                latitude        = excluded.latitude,
                longitude       = excluded.longitude,
                marsec_level    = excluded.marsec_level,
                sector_info     = excluded.sector_info,
                source_url      = excluded.source_url,
                last_checked_at = excluded.last_checked_at,
                last_parse_ok   = excluded.last_parse_ok
        """, (zone_name, lat, lon, marsec_level, sector_info, source_url, now, int(parse_ok)))
        row = self.conn.execute("SELECT zone_id FROM cotp_zones WHERE zone_name=?", (zone_name,)).fetchone()
        return row["zone_id"]

    def upsert_subport(self, zone_id: int, port_name: str, lat: float, lon: float,
                       approx_location: bool = False) -> int:
        """Insert or update a sub-port. Returns subport_id."""
        self.conn.execute("""
            INSERT INTO sub_ports (zone_id, port_name, latitude, longitude, last_checked_at, approx_location)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(zone_id, port_name) DO UPDATE SET
                latitude        = excluded.latitude,
                longitude       = excluded.longitude,
                last_checked_at = excluded.last_checked_at,
                approx_location = excluded.approx_location,
                retired_at      = NULL
        """, (zone_id, port_name, lat, lon, utc_now(), int(approx_location)))
        row = self.conn.execute(
            "SELECT subport_id FROM sub_ports WHERE zone_id=? AND port_name=?",
            (zone_id, port_name)
        ).fetchone()
        return row["subport_id"]

    # ------------------------------------------------------------------
    # record a status snapshot (only when something changed)
    # ------------------------------------------------------------------
    def _latest(self, where: str, args: tuple) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            f"SELECT * FROM status_history WHERE {where} ORDER BY history_id DESC LIMIT 1", args
        ).fetchone()

    def record_zone_status(self, zone_id: int, status: str,
                           marsec_level: str = "", port_condition: Optional[str] = None) -> bool:
        prev = self._latest("zone_id = ? AND subport_id IS NULL", (zone_id,))
        if prev and (prev["condition"], prev["port_condition"], prev["marsec_level"]) == \
                (status, port_condition, marsec_level):
            return False
        self.conn.execute("""
            INSERT INTO status_history (zone_id, subport_id, condition, port_condition, marsec_level, recorded_at)
            VALUES (?, NULL, ?, ?, ?, ?)
        """, (zone_id, status, port_condition, marsec_level, utc_now()))
        return True

    def record_subport_status(self, zone_id: int, subport_id: int, status: str,
                              comments: str = "", last_changed: str = "",
                              port_condition: Optional[str] = None,
                              raw_status: str = "") -> bool:
        """Insert a history row if anything changed. Returns True if a row was written."""
        prev = self._latest("subport_id = ?", (subport_id,))
        if prev and (prev["condition"], prev["port_condition"], prev["comments"] or "",
                     prev["last_changed"] or "") == (status, port_condition, comments or "", last_changed or ""):
            return False
        self.conn.execute("""
            INSERT INTO status_history (zone_id, subport_id, condition, port_condition, raw_status,
                                        comments, last_changed, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (zone_id, subport_id, status, port_condition, raw_status, comments, last_changed, utc_now()))
        return True

    # ------------------------------------------------------------------
    # read helpers used by generate_geojson
    # ------------------------------------------------------------------
    # Latest row per sub-port, chosen by MAX(history_id) — deterministic, unlike
    # the old "GROUP BY ... HAVING recorded_at = MAX(recorded_at)" pattern.
    _LATEST_SUB = """
        SELECT h.* FROM status_history h
        JOIN (SELECT subport_id, MAX(history_id) AS hid
              FROM status_history WHERE subport_id IS NOT NULL GROUP BY subport_id) m
          ON h.history_id = m.hid
    """
    _LATEST_ZONE = """
        SELECT h.* FROM status_history h
        JOIN (SELECT zone_id, MAX(history_id) AS hid
              FROM status_history WHERE subport_id IS NULL GROUP BY zone_id) m
          ON h.history_id = m.hid
    """

    def get_all_zones(self) -> List[Dict]:
        """All COTP zones with their latest recorded zone-level status."""
        rows = self.conn.execute(f"""
            SELECT z.zone_id, z.zone_name, z.latitude, z.longitude,
                   z.marsec_level, z.sector_info, z.source_url,
                   z.last_checked_at, z.last_parse_ok,
                   h.condition AS zone_status, h.port_condition AS zone_port_condition,
                   h.recorded_at AS status_since
            FROM cotp_zones z
            LEFT JOIN ({self._LATEST_ZONE}) h ON z.zone_id = h.zone_id
            ORDER BY z.zone_name
        """).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["zone_status"], d["zone_port_condition"] = normalise_legacy(d["zone_status"], d["zone_port_condition"])
            out.append(d)
        return out

    def get_all_subports(self) -> List[Dict]:
        """All sub-ports across all zones with latest status (for GeoJSON)."""
        rows = self.conn.execute(f"""
            SELECT sp.subport_id, sp.zone_id, sp.port_name,
                   sp.latitude, sp.longitude, sp.last_checked_at, sp.approx_location,
                   z.zone_name,
                   h.condition AS status, h.port_condition, h.raw_status,
                   h.comments, h.last_changed, h.recorded_at AS status_since
            FROM sub_ports sp
            JOIN cotp_zones z ON sp.zone_id = z.zone_id
            LEFT JOIN ({self._LATEST_SUB}) h ON sp.subport_id = h.subport_id
            WHERE sp.retired_at IS NULL
            ORDER BY z.zone_name, sp.port_name
        """).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["status"], d["port_condition"] = normalise_legacy(d["status"], d["port_condition"], d.get("comments") or "")
            out.append(d)
        return out

    def get_subports_for_zone(self, zone_id: int) -> List[Dict]:
        return [sp for sp in self.get_all_subports() if sp["zone_id"] == zone_id]

    def retire_subports_not_in(self, zone_id: int, keep_names: List[str]) -> int:
        """
        Mark sub-ports that NAVCEN no longer lists for this zone (renamed or
        retired) so they drop off the map instead of lingering with a stale
        status. History is kept. A port that reappears is un-retired by
        upsert_subport().
        """
        if not keep_names:
            return 0
        placeholders = ",".join("?" * len(keep_names))
        cur = self.conn.execute(
            f"UPDATE sub_ports SET retired_at=? WHERE zone_id=? AND retired_at IS NULL "
            f"AND port_name NOT IN ({placeholders})",
            (utc_now(), zone_id, *keep_names))
        return cur.rowcount

    # ------------------------------------------------------------------
    # export helpers used by export_history.py
    # ------------------------------------------------------------------
    def get_all_history(self, days: int = None) -> List[Dict]:
        """All sub-port status history records, optionally only the last N days."""
        where = "WHERE sh.subport_id IS NOT NULL"
        args: tuple = ()
        if days is not None:
            where += " AND replace(replace(sh.recorded_at,'T',' '),'Z','') >= datetime('now', ?)"
            args = (f"-{int(days)} days",)
        rows = self.conn.execute(f"""
            SELECT sh.history_id, sh.condition AS status, sh.port_condition, sh.raw_status,
                   sh.comments, sh.last_changed, sh.marsec_level, sh.recorded_at,
                   sp.port_name, z.zone_name, z.source_url,
                   sp.latitude, sp.longitude
            FROM status_history sh
            JOIN sub_ports sp ON sh.subport_id = sp.subport_id
            JOIN cotp_zones z ON sh.zone_id = z.zone_id
            {where}
            ORDER BY sh.history_id DESC
        """, args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["status"], d["port_condition"] = normalise_legacy(d["status"], d["port_condition"], d.get("comments") or "")
            out.append(d)
        return out

    def get_all_latest_statuses(self) -> List[Dict]:
        """Current status for every sub-port (same rows as get_all_subports, plus source_url)."""
        urls = {r["zone_id"]: r["source_url"] for r in self.conn.execute("SELECT zone_id, source_url FROM cotp_zones")}
        out = []
        for sp in self.get_all_subports():
            sp["source_url"] = urls.get(sp["zone_id"], "")
            out.append(sp)
        return out

    def get_status_changes(self, days: int = 7) -> List[Dict]:
        """Sub-port rows whose status differs from that port's previous row, within N days."""
        history = sorted(self.get_all_history(), key=lambda r: r["history_id"])
        cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
        prev: Dict[Tuple[str, str], str] = {}
        changes = []
        for r in history:
            key = (r["zone_name"], r["port_name"])
            old = prev.get(key)
            prev[key] = r["status"]
            if old == r["status"]:
                continue
            ts = to_iso_utc(r["recorded_at"])
            try:
                t = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
            except (TypeError, ValueError):
                continue
            if t >= cutoff:
                changes.append({"port_name": r["port_name"], "zone_name": r["zone_name"],
                                "old_status": old or "NEW", "new_status": r["status"],
                                "change_time": ts})
        return list(reversed(changes))
