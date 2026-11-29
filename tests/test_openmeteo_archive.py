import gzip
import io
import json
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

from ingest import openmeteo_archive as O


def fake_fetch(log, unavailable=()):
    """Answers like Open-Meteo: one object per location, hourly arrays for the requested variables."""
    def fetch(url):
        base, qs = url.split("?", 1)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(qs).items()}
        log.append((base, q))
        if q.get("run") in unavailable:
            raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(b'{"reason":"not available"}'))
        if "run" in q:
            t0 = datetime.fromisoformat(q["run"])
            times = [t0 + timedelta(hours=i) for i in range(int(q["forecast_hours"]))]
        else:
            d0, d1 = date.fromisoformat(q["start_date"]), date.fromisoformat(q["end_date"])
            n = ((d1 - d0).days + 1) * 24
            times = [datetime(d0.year, d0.month, d0.day) + timedelta(hours=i) for i in range(n)]
        lats = q["latitude"].split(",")
        out = []
        for i, la in enumerate(lats):
            h = {"time": [t.strftime("%Y-%m-%dT%H:%M") for t in times]}
            for v in q["hourly"].split(","):
                h[v] = [None if v == "visibility" and j == 0 else 1.5 * i + j for j in range(len(times))]
            out.append({"latitude": float(la), "longitude": float(q["longitude"].split(",")[i]),
                        "elevation": 500.0 + i, "hourly": h})
        return (out if len(out) > 1 else out[0]), {"X-RateLimit-Cost": "2.0"}
    return fetch


def rows(path):
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return fh.read().splitlines()


class SmallPeriod(unittest.TestCase):
    """Shrink the periods so a whole backfill is a few requests."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patches = [
            mock.patch.dict(O.HF_START, {"ecmwf_ifs": "2026-01-30", "gfs_seamless": "2026-01-30",
                                          "icon_eu": "2026-01-31"}, clear=True),
            mock.patch.dict(O.RUNS_PERIOD, {"ecmwf_ifs": ("2026-01-31T00:00", "2026-01-31T12:00")}, clear=True),
            mock.patch.dict(O.MODEL_FIELDS, {k: O.MODEL_FIELDS[k] for k in ("ecmwf_ifs", "gfs_seamless", "icon_eu")},
                            clear=True),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_main(self, log, today=date(2026, 2, 2), budget=1000, unavailable=()):
        return O.main(["--archive", str(self.root), "--budget", str(budget)], fetch=fake_fetch(log, unavailable),
                      sleep=lambda s: None, clock=lambda: 0.0, today=today)

    def test_backfill_then_nothing_left(self):
        log = []
        self.assertEqual(self.run_main(log, unavailable={"2026-01-31T06:00"}), 0)
        hf = rows(self.root / "hf/ecmwf_ifs/LBSF/2026-01.csv.gz")
        self.assertEqual(hf[0].split(",")[:3], ["time", "t", "td"])
        self.assertEqual(len(hf), 1 + 48)  # 30 and 31 January
        self.assertEqual(hf[1].split(",")[0], "2026-01-30T00:00:00Z")
        self.assertTrue((self.root / "hf/ecmwf_ifs/LBSF/2026-02.csv.gz").exists())
        # neighbourhood only October-April: January and February are in
        nb = rows(self.root / "hf/icon_eu/LBSF/nb/2026-01.csv.gz")
        self.assertEqual(nb[0], "time,dy,dx,lat,lon,elev_m,vis_m,cc_low,t,td,rh,wind_kt")
        self.assertEqual(len(nb), 1 + 24 * 8)
        runs = rows(self.root / "runs/ecmwf_ifs/LBWN/2026-01.csv.gz")
        self.assertEqual(runs[0].split(",")[:4], ["run", "lead_h", "time", "t"])
        self.assertEqual(len(runs), 1 + 2 * 25)  # 00Z and 12Z, leads 0..24; 06Z is not available
        nbr = rows(self.root / "runs/ecmwf_ifs/LBWN/nb/2026-01.csv.gz")
        self.assertEqual(len(nbr), 1 + 2 * 13 * 8)
        m = json.loads((self.root / "manifest.json").read_text())
        self.assertEqual(m["runs"]["ecmwf_ifs"]["runs_missing"], ["2026-01-31T06:00:00Z"])
        self.assertEqual(m["attribution"], "Weather data by Open-Meteo.com")
        self.assertEqual(m["hf"]["ecmwf_ifs"]["airports"]["LBSF"]["first_time"], "2026-01-30T00:00:00Z")
        self.assertEqual(m["hf"]["ecmwf_ifs"]["airports"]["LBSF"]["months"]["2026-01"]["hours"], 48)
        self.assertEqual(m["runs"]["ecmwf_ifs"]["airports"]["LBSF"]["months"]["2026-01"]["runs"], 2)
        self.assertTrue(all(q["wind_speed_unit"] == "kn" for _, q in log))
        # second run the same day: nothing to fetch
        log2 = []
        self.run_main(log2, unavailable={"2026-01-31T06:00"})
        self.assertEqual(log2, [])

    def test_next_day_tops_up_only_the_new_day(self):
        self.run_main([])
        log = []
        self.run_main(log, today=date(2026, 2, 3))
        hf = [q for base, q in log if base == O.HF_URL]
        self.assertEqual({(q["start_date"], q["end_date"]) for q in hf}, {("2026-02-01", "2026-02-02")})
        self.assertEqual(len(rows(self.root / "hf/gfs_seamless/LBPD/2026-02.csv.gz")), 1 + 48)

    def test_budget_stops_and_next_run_continues(self):
        log = []
        self.run_main(log, budget=30)
        self.assertTrue(0 < len(log) < 18)
        log2 = []
        self.run_main(log2, budget=10000)
        self.assertEqual(len(log) + len(log2), 18)
        self.assertFalse({json.dumps(q, sort_keys=True) for _, q in log} & {json.dumps(q, sort_keys=True) for _, q in log2})

    def test_files_are_deterministic(self):
        self.run_main([])
        p = self.root / "hf/ecmwf_ifs/LBSF/2026-01.csv.gz"
        before = p.read_bytes()
        O.store(self.root, "hf", "ecmwf_ifs", False, {"LBSF": []})
        self.assertEqual(p.read_bytes(), before)


class Units(unittest.TestCase):
    def test_cost(self):
        self.assertAlmostEqual(O.est_cost(1, 31, 72), 3.1)   # probe: 31 variables, 3 days
        self.assertAlmostEqual(O.est_cost(9, 6, 24), 9.0)    # probe: 9 cells, 6 variables
        self.assertAlmostEqual(O.est_cost(5, 20, 31 * 24), 5 * 2 * 31 * 24 / 336)

    def test_neighbourhood_cells(self):
        cells = O.nb_cells("icon_eu", 42.6875, 23.4375)
        self.assertEqual(len(cells), 8)
        self.assertIn((-1, 1, 42.625, 23.5), cells)
        self.assertNotIn((0, 0, 42.6875, 23.4375), cells)

    def test_cell_format(self):
        self.assertEqual([O._cell(x) for x in (None, 3.0, 2.5, 0)], ["", "3", "2.5", "0"])


if __name__ == "__main__":
    unittest.main()
