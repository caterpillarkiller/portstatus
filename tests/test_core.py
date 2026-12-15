"""Run with:  python -m unittest discover -s tests -v   (no network needed)"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import coordinates  # noqa: E402
from database import PortStatusDB, normalise_legacy  # noqa: E402
from scraper import classify, extract_port_condition, worst_status  # noqa: E402
from sources import pilot_status  # noqa: E402


class TestClassify(unittest.TestCase):
    def test_cases(self):
        cases = [
            (("Open", ""), ("OPEN", None)),
            (("Open", "OPEN NO RESTRICTIONS"), ("OPEN", None)),            # was WHISKEY
            (("Open", "PORTCON V"), ("OPEN", None)),
            (("Open with Restrictions", ""), ("RESTRICTED", None)),
            (("Open w/Restrictions: Ice Condition One set", ""), ("RESTRICTED", None)),
            (("Open", "WITH RESTRICTIONS - SEE MSIB 34-24"), ("RESTRICTED", None)),
            (("Open", "PHWC WHISKEY Reset - 1300L 13NOV24"), ("RESTRICTED", "WHISKEY")),
            (("Closed", ""), ("CLOSED", None)),
            (("Closed - Seasonal", ""), ("CLOSED", None)),                  # was NORMAL
            (("Open", "Port Condition ZULU set"), ("CLOSED", "ZULU")),
            (("Open with Restrictions", "Port Condition YANKEE"), ("RESTRICTED", "YANKEE")),
            (("", ""), ("UNKNOWN", None)),
            (("Under review", ""), ("UNKNOWN", None)),
        ]
        for (status, comments), expected in cases:
            with self.subTest(status=status, comments=comments):
                self.assertEqual(classify(status, comments), expected)

    def test_condition_word_boundaries(self):
        self.assertIsNone(extract_port_condition("XRAYS of hull required"))
        self.assertEqual(extract_port_condition("Condition X-RAY"), "X-RAY")

    def test_worst_status(self):
        self.assertEqual(worst_status(["OPEN", "CLOSED", "RESTRICTED"]), "CLOSED")
        self.assertEqual(worst_status(["OPEN", "UNKNOWN"]), "OPEN")
        self.assertEqual(worst_status(["UNKNOWN"]), "UNKNOWN")
        self.assertEqual(worst_status([]), "UNKNOWN")


class TestCoordinates(unittest.TestCase):
    def test_plausibility(self):
        self.assertFalse(coordinates.plausible_for_zone("CHARLESTON", 0, 0)[0])
        # Georgetown, TX for a Charleston-zone port
        self.assertFalse(coordinates.plausible_for_zone("CHARLESTON", 30.637, -97.677)[0])
        self.assertTrue(coordinates.plausible_for_zone("CHARLESTON", 33.37, -79.29)[0])
        # Adak is far but legitimately in Western Alaska
        self.assertTrue(coordinates.plausible_for_zone("WESTERN ALASKA (ANCHORAGE)", 51.87, -176.64)[0])

    def test_store_has_no_placeholders(self):
        for key, v in coordinates.load().items():
            self.assertFalse(v["lat"] == 0 and v["lon"] == 0, key)
            self.assertIn("|", key)

    def test_key_is_case_insensitive(self):
        self.assertEqual(coordinates.make_key("charleston", "McCLELLANVILLE"), "CHARLESTON|MCCLELLANVILLE")


class TestPilotStatus(unittest.TestCase):
    def _feed(self, reports):
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump({"reports": reports}, f)
        self.addCleanup(os.remove, path)
        return path

    def test_active_ended_stale_and_zone_wide(self):
        now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
        path = self._feed([
            {"zone": "CHARLESTON", "port": None, "status": "SUSPENDED", "reason": "Dense fog",
             "start": "2026-12-06T05:00:00-05:00", "end": None},                      # active, zone-wide
            {"zone": "HOUSTON-GALVESTON", "port": "HOUSTON", "status": "SUSPENDED",
             "start": "2026-12-04T00:00:00Z", "end": None},                           # stale (>24h, no end)
            {"zone": "SAVANNAH", "port": "SAVANNAH", "status": "RESTRICTED", "reason": "Wind",
             "start": "2026-12-05T00:00:00Z", "end": "2026-12-05T06:00:00Z"},         # ended
            {"zone": "MIAMI", "port": "MIAMI", "status": "SUSPENDED",
             "start": "2026-12-06T05:00:00"},                                         # no tz -> rejected
        ])
        keys = ["CHARLESTON|CHARLESTON", "CHARLESTON|GEORGETOWN", "HOUSTON-GALVESTON|HOUSTON",
                "SAVANNAH|SAVANNAH", "MIAMI|MIAMI"]
        out, warnings = pilot_status.pilot_status_by_port(keys, now=now, path=path)
        self.assertEqual(out["CHARLESTON|CHARLESTON"]["active"]["status"], "SUSPENDED")
        self.assertEqual(out["CHARLESTON|GEORGETOWN"]["active"]["reason"], "Dense fog")
        self.assertNotIn("HOUSTON-GALVESTON|HOUSTON", out)
        self.assertIsNone(out["SAVANNAH|SAVANNAH"]["active"])
        self.assertEqual(out["SAVANNAH|SAVANNAH"]["last"]["reason"], "Wind")
        self.assertNotIn("MIAMI|MIAMI", out)
        self.assertEqual(len(warnings), 2)


class TestDatabase(unittest.TestCase):
    def test_history_only_on_change(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.remove, path)
        with PortStatusDB(path) as db:
            zid = db.upsert_zone("CHARLESTON", 32.7, -79.9)
            sid = db.upsert_subport(zid, "CHARLESTON", 32.7, -79.9)
            self.assertTrue(db.record_subport_status(zid, sid, "OPEN"))
            self.assertFalse(db.record_subport_status(zid, sid, "OPEN"))      # unchanged
            self.assertTrue(db.record_subport_status(zid, sid, "CLOSED", comments="fog"))
            subs = db.get_all_subports()
            self.assertEqual(subs[0]["status"], "CLOSED")
            self.assertTrue(subs[0]["status_since"].endswith("Z"))
            # retire ports NAVCEN no longer lists
            db.upsert_subport(zid, "OLD PORT", 32.7, -79.9)
            self.assertEqual(db.retire_subports_not_in(zid, ["CHARLESTON"]), 1)
            self.assertEqual([s["port_name"] for s in db.get_all_subports()], ["CHARLESTON"])

    def test_legacy_mapping(self):
        self.assertEqual(normalise_legacy("NORMAL", None), ("OPEN", None))
        self.assertEqual(normalise_legacy("ZULU", None, ""), ("CLOSED", None))
        self.assertEqual(normalise_legacy("WHISKEY", None, "OPEN NO RESTRICTIONS"), ("OPEN", None))
        self.assertEqual(normalise_legacy("WHISKEY", None, "Open with Restrictions."), ("RESTRICTED", None))
        self.assertEqual(normalise_legacy("OPEN", None), ("OPEN", None))


if __name__ == "__main__":
    unittest.main()
