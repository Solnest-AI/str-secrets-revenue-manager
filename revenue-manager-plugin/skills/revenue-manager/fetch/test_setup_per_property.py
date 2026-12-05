"""setup_properties.py with several pricing tools connected: the tool is chosen per property.

--pricing auto with two or more of PriceLabs, Beyond and Wheelhouse connected: each property gets
the first tool that has it (PriceLabs, then Beyond, then Wheelhouse), its row records that tool and
its line names it; a property none of them has gets no row and one named line. With one tool
connected the output and the rows are exactly what they were (the single-tool snapshots below).
Everything outside this script is faked: no network, no database.
"""

import io
import tempfile
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _pms_registry  # noqa: E402
import setup_properties  # noqa: E402
from _mvp_store import CannotAnalyze  # noqa: E402

PROPS = [{"id": f"g{i}", "name": f"House {i}", "listed": True, "listings": []} for i in range(1, 6)]


class FakeConnections:
    keys = set()

    def __init__(self, env_files=None):
        pass

    def supabase(self):
        return ("proj", "tok")

    def key(self, name):
        if name in self.keys:
            return f"{name}-key"
        raise CannotAnalyze(f"Missing {name.upper()}_API_KEY; connect it")

    def rankbreeze_url(self):
        return None


class FakeSources:
    pricelabs = {}

    def __init__(self, client, connections, pms=None):
        self._pms = mock.Mock(inventory=lambda: {"data": [dict(p) for p in PROPS]})

    def pricelabs_inventory(self):
        return {pid: "guesty" for pid in self.pricelabs}

    def pricelabs_listings(self):   # 5.2: PriceLabs rows matched by channel id (S2-022); none here
        return []

    def listing(self, lid, pms):
        return {"min": 100, "base": 150, "max": 300}


def beyond_rows():
    return [{"id": 77, "name": "x", "channels": [{"channel": "guesty", "channel_id": pid}]} for pid in FakeBeyond.ids]


class FakeBeyond:
    ids = []

    def __init__(self, client, connections):
        pass

    def listings(self):
        return beyond_rows()


class FakeWheelhouse:
    ids = []

    def __init__(self, client, connections):
        pass

    def listings(self):
        return [{"id": pid, "channel": "guesty", "name": None, "nickname": None, "airbnb_id": None} for pid in self.ids]


def run(keys, pricelabs=(), beyond=(), wheelhouse=(), extra=()):
    FakeConnections.keys = set(keys)
    FakeSources.pricelabs = set(pricelabs)
    FakeBeyond.ids, FakeWheelhouse.ids = list(beyond), list(wheelhouse)
    sql = []
    out = io.StringIO()
    with mock.patch.object(setup_properties, "Connections", FakeConnections), \
            mock.patch.object(setup_properties, "Sources", FakeSources), \
            mock.patch.object(setup_properties, "BeyondSource", FakeBeyond), \
            mock.patch.object(setup_properties, "WheelhouseSource", FakeWheelhouse), \
            mock.patch.object(setup_properties, "Store", mock.Mock()), \
            mock.patch.object(setup_properties, "ReadClient", mock.Mock()), \
            mock.patch.object(setup_properties, "migration_files", lambda: []), \
            mock.patch.object(setup_properties, "post_sql", lambda project, token, s: sql.append(s)), \
            mock.patch.object(_pms_registry, "choose", lambda connections, wanted: "guesty"), \
            mock.patch.dict("os.environ", {}, clear=False), redirect_stdout(out), __import__("contextlib").redirect_stderr(out):
        code = setup_properties.main(["--markup", "airbnb=16", "--db", str(Path(tempfile.mkdtemp()) / "wb.sqlite3"), *extra])
    return code, out.getvalue(), rows_of(sql)


def rows_of(sql):
    """property id -> settings, from the upsert the script sent."""
    rows = {}
    for statement in sql:
        for pid, settings in __import__("re").findall(r"\('([^']+)', '[^']*', '((?:[^']|'')*)'::jsonb\)", statement):
            rows[pid] = json.loads(settings.replace("''", "'"))
    return rows


def lines(output, mark):
    return [x for x in output.splitlines() if x.startswith(f"  {mark} ")]


class PerPropertyTool(unittest.TestCase):
    def test_saades_shape_pricelabs_where_listed_else_wheelhouse(self):
        # 2 in PriceLabs, 2 only in Wheelhouse, 1 in neither (the Saades workspace: 8 + 11).
        code, out, rows = run({"pricelabs", "wheelhouse"}, pricelabs={"g1", "g2"}, wheelhouse={"g2", "g3", "g4"})
        self.assertEqual(code, 0, out)
        self.assertEqual({pid: s["pricing_tool"] for pid, s in rows.items()},
                         {"g1": "pricelabs", "g2": "pricelabs", "g3": "wheelhouse", "g4": "wheelhouse"})
        self.assertEqual(rows["g3"]["wheelhouse_listing_id"], "g3")
        self.assertNotIn("pricelabs_listing_id", rows["g3"])
        self.assertNotIn("wheelhouse_listing_id", rows["g2"], "in PriceLabs: PriceLabs, not both")
        self.assertIsNone(rows["g3"]["pricing_gap"])
        ok = lines(out, "✅")
        self.assertEqual([x.split(":")[0].strip("✅ ") for x in ok], ["House 1", "House 2", "House 3", "House 4"])
        self.assertTrue(ok[0].startswith("  ✅ House 1: PriceLabs ✅"), ok[0])
        self.assertTrue(ok[2].startswith("  ✅ House 3: Wheelhouse ✅ (Guesty id)"), ok[2])
        self.assertIn("Prices set by Wheelhouse", ok[2])
        # (5.2 adds why the PriceLabs channel match failed after "has this PMS id".)
        self.assertRegex(out, r"  ❌ House 5: NOT IN ANY CONNECTED PRICING TOOL \(no PriceLabs listing has this PMS id[^;]*; "
                              r"Wheelhouse: no active Wheelhouse listing has its PMS id, Airbnb id or exact name\)\. "
                              r"The runner cannot price it\.")
        self.assertNotIn("g5", rows)
        self.assertIn("SETUP DONE: 4 properties configured, 4 ready to price.", out)

    def test_precedence_pricelabs_then_beyond_then_wheelhouse(self):
        code, out, rows = run({"pricelabs", "beyond", "wheelhouse"}, pricelabs={"g1"}, beyond={"g1", "g2"},
                              wheelhouse={"g1", "g2", "g3"})
        self.assertEqual(code, 0, out)
        self.assertEqual({pid: s["pricing_tool"] for pid, s in rows.items()},
                         {"g1": "pricelabs", "g2": "beyond", "g3": "wheelhouse"})
        self.assertIn("Beyond: no Beyond listing has its PMS id", out)

    def test_beyond_and_wheelhouse_without_pricelabs(self):
        code, out, rows = run({"beyond", "wheelhouse"}, beyond={"g1"}, wheelhouse={"g2"})
        self.assertEqual({pid: s["pricing_tool"] for pid, s in rows.items()}, {"g1": "beyond", "g2": "wheelhouse"})
        self.assertNotIn("no PriceLabs listing", out)

    def test_nothing_mapped_anywhere_is_a_stop(self):
        code, out, rows = run({"pricelabs", "wheelhouse"})
        self.assertEqual(code, 2)
        self.assertIn("CANNOT SET UP: No Guesty property maps to a listing in any connected pricing tool", out)
        self.assertEqual(rows, {})

    def test_an_explicit_tool_is_still_one_tool_for_every_property(self):
        code, out, rows = run({"pricelabs", "wheelhouse"}, pricelabs={"g1"}, wheelhouse={"g2"},
                              extra=("--pricing", "pricelabs"))
        self.assertEqual(set(rows), {"g1"})
        self.assertNotIn("per property", out)


class OneToolIsUnchanged(unittest.TestCase):
    """Snapshots of the single-tool path, taken from the script before per-property tools."""

    def test_pricelabs_only(self):
        code, out, rows = run({"pricelabs"}, pricelabs={"g1", "g2"})
        self.assertEqual(code, 0)
        missed = lines(out, "❌")
        self.assertEqual(len(missed), 3)
        for i, line in zip((3, 4, 5), missed):
            self.assertTrue(line.startswith(f"  ❌ House {i}: NOT IN PRICELABS under the same Guesty id (no PriceLabs "
                                            "listing has this PMS id"), line)
            self.assertTrue(line.endswith("The runner cannot price it."), line)
        self.assertEqual([x.split("  RankBreeze")[0] for x in lines(out, "✅")],
                         ["  ✅ House 1: PriceLabs ✅", "  ✅ House 2: PriceLabs ✅"])
        self.assertEqual({pid: s["pricing_tool"] for pid, s in rows.items()}, {"g1": "pricelabs", "g2": "pricelabs"})
        self.assertNotIn("per property", out)

    def test_wheelhouse_only(self):
        code, out, rows = run({"wheelhouse"}, wheelhouse={"g1"})
        self.assertEqual(code, 0)
        self.assertEqual([x.split("  RankBreeze")[0] for x in lines(out, "✅")], ["  ✅ House 1: Wheelhouse ✅ (Guesty id)"])
        self.assertEqual(lines(out, "❌")[-1], "  ❌ House 5: NOT MAPPED TO WHEELHOUSE (no active Wheelhouse listing has "
                         "its PMS id, Airbnb id or exact name). Marked Wheelhouse-priced; the runner cannot read it "
                         "until it is mapped.")
        self.assertEqual({s["pricing_tool"] for s in rows.values()}, {"wheelhouse"})
        self.assertEqual(len(rows), 5, "every property written, the unmapped ones with a named gap")

    def test_no_tool(self):
        code, out, rows = run(set())
        self.assertEqual(code, 3)
        self.assertIn("No pricing tool (PriceLabs or Beyond) is connected", out)


if __name__ == "__main__":
    unittest.main()
