"""Open-Meteo archive of model forecasts at the airports (branch archive-openmeteo, docs/openmeteo_archive.md).

python -m ingest.openmeteo_archive --archive DIR [--budget N] [--max-minutes M] [--dry-run]

DIR is a checkout of archive-openmeteo (may be empty on the first run). Every run first tops up what is missing
(the current month of Historical Forecast), then continues the backfill, oldest first, until the call budget or
the time limit is reached. What is done is read back from the files themselves, so a run can stop at any point
and the next one continues. Costs are taken from the X-RateLimit-Cost header of every answer.

Runs in GitHub Actions; the dev sandbox cannot reach Open-Meteo.
"""
import argparse
import csv
import gzip
import hashlib
import io
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HF_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"
SR_URL = "https://single-runs-api.open-meteo.com/v1/forecast"
UA = "fogNowcast/0.1 (+https://github.com/ilianrvd/fogNowcast)"
SOURCE = ("Open-Meteo Historical Forecast and Single Runs APIs (open-meteo.com), CC BY 4.0; "
          "fogNowcast docs/openmeteo_archive.md")
ATTRIBUTION = "Weather data by Open-Meteo.com"

# id, lat, lon, elevation (m): static/points.json, type airport
AIRPORTS = [("LBBG", 42.569722, 27.515278, 41), ("LBGO", 43.151389, 25.712778, 87),
            ("LBPD", 42.067778, 24.850833, 182), ("LBSF", 42.696667, 23.411389, 531),
            ("LBWN", 43.232222, 27.825, 70)]

# field -> Open-Meteo variable; wind is requested in kt
VARIABLES = {
    "t": "temperature_2m", "td": "dew_point_2m", "rh": "relative_humidity_2m",
    "wind_dir": "wind_direction_10m", "wind_kt": "wind_speed_10m", "gust_kt": "wind_gusts_10m",
    "vis_m": "visibility",
    "cc": "cloud_cover", "cc_low": "cloud_cover_low", "cc_mid": "cloud_cover_mid", "cc_high": "cloud_cover_high",
    "precip_mm": "precipitation", "rain_mm": "rain", "showers_mm": "showers", "snow_cm": "snowfall",
    "wcode": "weather_code", "cape": "cape", "lifted_index": "lifted_index", "cin": "convective_inhibition",
    "blh_m": "boundary_layer_height", "fzl_m": "freezing_level_height", "pmsl_hpa": "pressure_msl",
    "t_soil0": "soil_temperature_0cm",
    "t_925": "temperature_925hPa", "rh_925": "relative_humidity_925hPa",
    "wind_dir_925": "wind_direction_925hPa", "wind_kt_925": "wind_speed_925hPa",
    "t_850": "temperature_850hPa", "rh_850": "relative_humidity_850hPa",
    "wind_dir_850": "wind_direction_850hPa", "wind_kt_850": "wind_speed_850hPa",
}
FIELDS = list(VARIABLES)
LEVELS = ["t_925", "rh_925", "wind_dir_925", "wind_kt_925", "t_850", "rh_850", "wind_dir_850", "wind_kt_850"]
# Only what each model gives (probe 2026-11-29, run 46246734809); the rest stays empty and costs nothing.
MODEL_FIELDS = {
    "ecmwf_ifs": [f for f in FIELDS if f not in LEVELS + ["lifted_index", "cin", "fzl_m"]],
    "icon_eu": [f for f in FIELDS if f not in ["lifted_index", "cin", "blh_m"]],
    "gfs_seamless": [f for f in FIELDS if f != "t_soil0"],
}
NB_FIELDS = ["vis_m", "cc_low", "t", "td", "rh", "wind_kt"]
NB_STEP = {"ecmwf_ifs": (0.1, 0.1), "icon_eu": (0.0625, 0.0625), "gfs_seamless": (0.11, 0.11)}
NB_MONTHS = {10, 11, 12, 1, 2, 3, 4}  # fog season only (decision of 2026-11-29)
NB_AIRPORTS = [a[0] for a in AIRPORTS]  # airports with a neighbourhood

HF_START = {"ecmwf_ifs": "2022-01-01", "gfs_seamless": "2022-01-01", "icon_eu": "2022-11-23"}
RUNS_PERIOD = {"ecmwf_ifs": ("2024-03-14T00:00", "2026-10-28T18:00"),
               "icon_eu": ("2026-04-02T00:00", "2026-10-28T18:00"),
               "gfs_seamless": ("2026-04-02T00:00", "2026-10-28T18:00")}
RUN_STEP_H = 6
RUN_LEADS_H = 24
NB_LEADS_H = 12

DEFAULT_BUDGET = 7500      # calls per run; free plan: 10 000 a day, 5 000 an hour, 600 a minute
HOURLY_PACE = 4000         # calls per hour we allow ourselves
RETRY_WAIT_S = (5, 15, 45)
RATE_LIMIT_WAIT_S = (60, 180, 300)


def iso_z(ts):
    """'2024-03-14T00:00' -> '2024-03-14T00:00:00Z'"""
    return ts if ts.endswith("Z") else ts + ":00Z"


def est_cost(n_locations, n_vars, hours):
    """Open-Meteo counts every location; variables by 10 and periods by 2 weeks (fractions, at least 1 each)."""
    return n_locations * max(1.0, n_vars / 10) * max(1.0, hours / 336)


# ---------------------------------------------------------------- HTTP

def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r), dict(r.headers)


class NotAvailable(Exception):
    """HTTP 400 from Open-Meteo, e.g. 'The requested model run is not available'."""


def get(url, q, fetch=http_json, sleep=time.sleep):
    """(data, cost). Retries network errors and HTTP 429; HTTP 400 raises NotAvailable."""
    full = url + "?" + urllib.parse.urlencode(q)
    n_err = n_429 = 0
    while True:
        try:
            data, headers = fetch(full)
            cost = headers.get("X-RateLimit-Cost") or headers.get("x-ratelimit-cost")
            return data, float(cost) if cost else None
        except urllib.error.HTTPError as e:
            if e.code == 400:
                raise NotAvailable(e.read()[:300].decode("utf-8", "replace")) from e
            if e.code == 429 and n_429 < len(RATE_LIMIT_WAIT_S):
                ra = e.headers.get("Retry-After") if e.headers else None
                sleep(min(600, int(ra)) if ra and ra.isdigit() else RATE_LIMIT_WAIT_S[n_429])
                n_429 += 1
                continue
            if e.code < 500 or n_err == len(RETRY_WAIT_S):
                raise
            sleep(RETRY_WAIT_S[n_err])
            n_err += 1
        except (urllib.error.URLError, TimeoutError, OSError):
            if n_err == len(RETRY_WAIT_S):
                raise
            sleep(RETRY_WAIT_S[n_err])
            n_err += 1


# ---------------------------------------------------------------- locations

def nb_cells(model, lat, lon):
    """The 8 cells around a point, one model cell apart: [(dy, dx, lat, lon)]."""
    dlat, dlon = NB_STEP[model]
    return [(dy, dx, round(lat + dy * dlat, 4), round(lon + dx * dlon, 4))
            for dy in (-1, 0, 1) for dx in (-1, 0, 1) if (dy, dx) != (0, 0)]


def point_query(model, fields):
    return {"latitude": ",".join(f"{a[1]:.6f}" for a in AIRPORTS),
            "longitude": ",".join(f"{a[2]:.6f}" for a in AIRPORTS),
            "elevation": ",".join(str(a[3]) for a in AIRPORTS),
            "models": model, "hourly": ",".join(VARIABLES[f] for f in fields),
            "wind_speed_unit": "kn", "timezone": "UTC"}


def nb_locations(model):
    """[(icao, dy, dx, lat, lon)] for all airports, 8 cells each."""
    return [(icao, dy, dx, la, lo) for icao, lat, lon, _ in AIRPORTS if icao in NB_AIRPORTS
            for dy, dx, la, lo in nb_cells(model, lat, lon)]


def nb_query(model):
    locs = nb_locations(model)
    return {"latitude": ",".join(f"{x[3]:.4f}" for x in locs), "longitude": ",".join(f"{x[4]:.4f}" for x in locs),
            "cell_selection": "nearest", "models": model, "hourly": ",".join(VARIABLES[f] for f in NB_FIELDS),
            "wind_speed_unit": "kn", "timezone": "UTC"}


def items(data, n):
    out = data if isinstance(data, list) else [data]
    if len(out) != n:
        raise RuntimeError(f"expected {n} locations, got {len(out)}")
    return out


def hourly_rows(d, fields, run=None, max_lead=None):
    """Rows of one location: {time, [run, lead_h], field...}; values None where missing."""
    h = d.get("hourly", {})
    rows = []
    for i, ts in enumerate(h.get("time", [])):
        row = {"time": iso_z(ts)}
        if run is not None:
            lead = int((datetime.fromisoformat(ts) - datetime.fromisoformat(run)).total_seconds() // 3600)
            if lead < 0 or lead > max_lead:
                continue
            row.update(run=iso_z(run), lead_h=lead)
        for f in fields:
            vals = h.get(VARIABLES[f])
            row[f] = vals[i] if vals else None
        rows.append(row)
    return rows


# ---------------------------------------------------------------- files

def columns(kind, nb):
    key = ["run", "lead_h", "time"] if kind == "runs" else ["time"]
    if nb:
        return key + ["dy", "dx", "lat", "lon", "elev_m"] + NB_FIELDS
    return key + FIELDS


def path_of(root, kind, model, icao, month, nb=False):
    return Path(root) / kind / model / icao / ("nb" if nb else "") / f"{month}.csv.gz"


def read_rows(path):
    if not path.exists():
        return []
    with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def row_key(kind, nb, r):
    k = (r.get("run", ""), r["time"]) if kind == "runs" else (r["time"],)
    return k + ((str(r["dy"]), str(r["dx"])) if nb else ())


def write_rows(path, kind, nb, old, new):
    """Union by key (new replaces old), sorted; deterministic gzip (mtime 0). True if the file changed."""
    cols = columns(kind, nb)
    by = {}
    for r in list(old) + list(new):
        row = {c: _cell(r.get(c)) for c in cols}
        by[row_key(kind, nb, row)] = row
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(cols)
    for k in sorted(by):
        w.writerow([by[k][c] for c in cols])
    raw = io.BytesIO()
    with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
        gz.write(buf.getvalue().encode("utf-8"))
    data = raw.getvalue()
    if path.exists() and path.read_bytes() == data:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return True


def store(root, kind, model, nb, rows_by_icao):
    changed = 0
    for icao, rows in rows_by_icao.items():
        months = {}
        for r in rows:
            months.setdefault((r.get("run") or r["time"])[:7], []).append(r)
        for month, new in months.items():
            p = path_of(root, kind, model, icao, month, nb)
            changed += write_rows(p, kind, nb, read_rows(p), new)
    return changed


# ---------------------------------------------------------------- what is missing

def month_range(start, end):
    """'YYYY-MM' from start to end (dates), inclusive."""
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        yield f"{y:04d}-{m:02d}"
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def hf_tasks(root, yesterday):
    """[(model, nb, first_day, last_day)] for Historical Forecast hours not yet in the files.
    A month is complete when the last row of the first airport is its last hour (or yesterday 23Z)."""
    tasks = []
    for model, start in HF_START.items():
        for nb in (False, True):
            for month in month_range(date.fromisoformat(start), yesterday):
                if nb and int(month[5:]) not in NB_MONTHS:
                    continue
                first = max(date.fromisoformat(month + "-01"), date.fromisoformat(start))
                nxt = date(first.year + (first.month == 12), first.month % 12 + 1, 1)
                last = min(nxt - timedelta(days=1), yesterday)
                rows = read_rows(path_of(root, "hf", model, (NB_AIRPORTS if nb else [a[0] for a in AIRPORTS])[0], month, nb))
                if rows:
                    have = datetime.fromisoformat(rows[-1]["time"].replace("Z", "")).date()
                    if rows[-1]["time"].endswith("T23:00:00Z") and have >= last:
                        continue
                    first = max(first, have)  # refetch the last day: it may have been partial
                tasks.append((model, nb, first.isoformat(), last.isoformat()))
    return tasks


def runs_done(root, model, nb):
    done = set()
    base = Path(root) / "runs" / model / (NB_AIRPORTS if nb else [a[0] for a in AIRPORTS])[0] / ("nb" if nb else "")
    for p in sorted(base.glob("*.csv.gz")):
        done.update(r["run"] for r in read_rows(p))
    return done


def run_tasks(root, missing):
    """[(model, nb, run)] for single runs not yet in the files nor known to be missing, oldest first."""
    tasks = []
    for model, (a, b) in RUNS_PERIOD.items():
        for nb in (False, True):
            done = runs_done(root, model, nb) | set(missing.get(model, []))
            t, end = datetime.fromisoformat(a), datetime.fromisoformat(b)
            while t <= end:
                run = t.strftime("%Y-%m-%dT%H:%M")
                if (not nb or t.month in NB_MONTHS) and iso_z(run) not in done:
                    tasks.append((model, nb, run))
                t += timedelta(hours=RUN_STEP_H)
    tasks.sort(key=lambda x: (x[2], x[0], x[1]))
    return tasks


def task_cost(task):
    if len(task) == 4:  # hf
        model, nb, a, b = task
        hours = ((date.fromisoformat(b) - date.fromisoformat(a)).days + 1) * 24
        n_loc = len(NB_AIRPORTS) * 8 if nb else len(AIRPORTS)
        return est_cost(n_loc, len(NB_FIELDS if nb else MODEL_FIELDS[model]), hours)
    model, nb, _ = task
    if nb:
        return est_cost(len(NB_AIRPORTS) * 8, len(NB_FIELDS), NB_LEADS_H + 1)
    return est_cost(len(AIRPORTS), len(MODEL_FIELDS[model]), RUN_LEADS_H + 1)


# ---------------------------------------------------------------- one task

def nb_rows(model, data, run=None, max_lead=None):
    locs = nb_locations(model)
    out = {}
    for (icao, dy, dx, _, _), d in zip(locs, items(data, len(locs))):
        for r in hourly_rows(d, NB_FIELDS, run, max_lead):
            r.update(dy=dy, dx=dx, lat=d.get("latitude"), lon=d.get("longitude"), elev_m=d.get("elevation"))
            out.setdefault(icao, []).append(r)
    return out


def point_rows(model, data, run=None, max_lead=None):
    return {a[0]: hourly_rows(d, MODEL_FIELDS[model], run, max_lead)
            for a, d in zip(AIRPORTS, items(data, len(AIRPORTS)))}


def do_task(root, task, fetch, sleep):
    """Fetch and store one task; returns the cost. NotAvailable propagates."""
    if len(task) == 4:
        model, nb, a, b = task
        q = nb_query(model) if nb else point_query(model, MODEL_FIELDS[model])
        q.update(start_date=a, end_date=b)
        data, cost = get(HF_URL, q, fetch, sleep)
        rows = nb_rows(model, data) if nb else point_rows(model, data)
        store(root, "hf", model, nb, rows)
    else:
        model, nb, run = task
        q = nb_query(model) if nb else point_query(model, MODEL_FIELDS[model])
        lead = NB_LEADS_H if nb else RUN_LEADS_H
        q.update(run=run, forecast_hours=lead + 1)
        data, cost = get(SR_URL, q, fetch, sleep)
        rows = nb_rows(model, data, run, lead) if nb else point_rows(model, data, run, lead)
        store(root, "runs", model, nb, rows)
    return cost if cost is not None else task_cost(task)


# ---------------------------------------------------------------- manifest

def build_manifest(root, old, now, missing, calls):
    root = Path(root)
    hf, runs = {}, {}
    for kind, out in (("hf", hf), ("runs", runs)):
        for model in (HF_START if kind == "hf" else RUNS_PERIOD):
            m = {"variables": MODEL_FIELDS[model], "nb_variables": NB_FIELDS, "airports": {}}
            if kind == "hf":
                m["period_requested"] = [HF_START[model], None]
            else:
                m["period_requested"] = [iso_z(x) for x in RUNS_PERIOD[model]]
                m["runs_missing"] = sorted(missing.get(model, []))
            for icao, *_ in AIRPORTS:
                a = {"months": {}, "nb_months": {}}
                first = last = None
                for nb in (False, True):
                    base = root / kind / model / icao / ("nb" if nb else "")
                    for p in sorted(base.glob("*.csv.gz")):
                        rows = read_rows(p)
                        if not rows:
                            continue
                        n = len({r.get("run") or r["time"] for r in rows})
                        a["nb_months" if nb else "months"][p.name[:7]] = {
                            ("runs" if kind == "runs" else "hours"): n,
                            "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                        if not nb:
                            k = "run" if kind == "runs" else "time"
                            first = first or rows[0][k]
                            last = max(last or "", max(r[k] for r in rows))
                a["first_" + ("run" if kind == "runs" else "time")] = first
                a["last_" + ("run" if kind == "runs" else "time")] = last
                m["airports"][icao] = a
            out[model] = m
    for model, m in hf.items():
        m["period_requested"][1] = max((a["last_time"] or "" for a in m["airports"].values()), default=None) or None
    return {"schema_version": 1, "generated_at": now, "source": SOURCE, "attribution": ATTRIBUTION,
            "status": "research, not for operational use",
            "units": {"wind": "kt", "vis_m": "m", "t": "degC", "precip": "mm", "snowfall": "cm", "heights": "m"},
            "calls_last_run": round(calls, 1), "hf": hf, "runs": runs}


# ---------------------------------------------------------------- main

def plan(root, yesterday, missing):
    """Top-up and backfill in the order they are done: Historical Forecast (oldest first), then single runs."""
    return hf_tasks(root, yesterday) + run_tasks(root, missing)


def main(argv=None, fetch=http_json, sleep=time.sleep, clock=time.monotonic, today=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive", required=True)
    ap.add_argument("--budget", type=float, default=DEFAULT_BUDGET, help="max calls in this run")
    ap.add_argument("--max-minutes", type=float, default=150)
    ap.add_argument("--dry-run", action="store_true", help="only print what is missing and its estimated cost")
    a = ap.parse_args(argv)
    today = today or datetime.now(timezone.utc).date()
    root = Path(a.archive)
    mpath = root / "manifest.json"
    old = json.loads(mpath.read_text(encoding="utf-8")) if mpath.exists() else {}
    missing = {m: list(v.get("runs_missing", [])) for m, v in old.get("runs", {}).items()}
    tasks = plan(root, today - timedelta(days=1), missing)
    total = sum(task_cost(t) for t in tasks)
    print(f"pending: {len(tasks)} requests, about {total:.0f} calls", flush=True)
    if a.dry_run:
        by = {}
        for t in tasks:
            k = ("hf" if len(t) == 4 else "runs", t[0], "nb" if t[1] else "point")
            n, c = by.get(k, (0, 0.0))
            by[k] = (n + 1, c + task_cost(t))
        for k, (n, c) in sorted(by.items()):
            print(f"  {' '.join(k)}: {n} requests, {c:.0f} calls")
        return 0
    t0, spent, failed, done = clock(), 0.0, 0, 0
    for t in tasks:
        est = task_cost(t)
        if spent + est > a.budget:
            print(f"budget reached: {spent:.0f} of {a.budget:.0f} calls", flush=True)
            break
        if (clock() - t0) / 60 > a.max_minutes:
            print(f"time limit reached after {done} requests", flush=True)
            break
        try:
            cost = do_task(root, t, fetch, sleep)
        except NotAvailable as e:
            if len(t) == 3:
                missing.setdefault(t[0], []).append(iso_z(t[2]))
                print(f"{t}: not available ({e})", flush=True)
            else:
                print(f"{t}: FAILED {e}", file=sys.stderr, flush=True)
                failed += 1
            cost = est
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError, KeyError, ValueError) as e:
            print(f"{t}: FAILED {e}", file=sys.stderr, flush=True)
            failed += 1
            cost = est
            if failed >= 20:
                print("20 failed requests; stopping", file=sys.stderr, flush=True)
                break
        spent += cost
        done += 1
        if done % 50 == 0:
            print(f"{done} requests, {spent:.0f} calls, last {t}", flush=True)
        # keep under HOURLY_PACE calls per hour on average
        ahead = spent / HOURLY_PACE * 3600 - (clock() - t0)
        if ahead > 0:
            sleep(ahead)
    for model in missing:
        missing[model] = sorted(set(missing[model]))
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text(json.dumps(build_manifest(root, old, now, missing, spent), ensure_ascii=False, indent=1) + "\n",
                     encoding="utf-8")
    left = sum(task_cost(t) for t in plan(root, today - timedelta(days=1), missing))
    print(f"done: {done} requests, {spent:.0f} calls, {failed} failed; still pending about {left:.0f} calls", flush=True)
    return 1 if done and failed == done else 0


if __name__ == "__main__":
    sys.exit(main())
