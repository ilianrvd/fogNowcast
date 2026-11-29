"""One-off probe for the Open-Meteo archive (docs/openmeteo_archive.md, stage 2). Read-only, writes nothing.

Run only from GitHub Actions (.github/workflows/probe-openmeteo-archive.yml); the sandbox cannot reach
Open-Meteo. It checks what the documentation says but we have not seen ourselves:
  1. Historical Forecast: from when each model has data at LBSF and which variables are not empty;
  2. Single Runs: whether the first documented runs exist (IFS 2024-03-14, others 2026-04-02);
  3. neighbourhood: whether one-cell steps around LBSF return 9 distinct grid points per model;
  4. response headers, in case Open-Meteo reports usage or rate limits there.
"""
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HF_URL = "https://historical-forecast-api.open-meteo.com/v1/forecast"
SR_URL = "https://single-runs-api.open-meteo.com/v1/forecast"
UA = "fogNowcast-probe/0.1 (+https://github.com/ilianrvd/fogNowcast)"
LBSF = (42.696667, 23.411389, 531)

VARS = [
    "temperature_2m", "dew_point_2m", "relative_humidity_2m",
    "wind_direction_10m", "wind_speed_10m", "wind_gusts_10m", "visibility",
    "cloud_cover", "cloud_cover_low", "cloud_cover_mid", "cloud_cover_high",
    "precipitation", "rain", "showers", "snowfall", "weather_code",
    "cape", "lifted_index", "convective_inhibition", "boundary_layer_height", "freezing_level_height",
    "pressure_msl", "soil_temperature_0cm",
] + [f"{v}_{p}hPa" for p in (925, 850)
     for v in ("temperature", "relative_humidity", "wind_direction", "wind_speed")]

MODELS = ["ecmwf_ifs", "icon_eu", "gfs_seamless", "chmi_aladin_central_europe_2km"]
# (start, end): early 2022, the documented ICON-EU start, then one winter week per year, plus summers for ALADIN
HF_WINDOWS = [("2022-01-10", "2022-01-12"), ("2022-11-22", "2022-11-26"), ("2023-01-10", "2023-01-12"),
              ("2024-01-10", "2024-01-12"), ("2025-01-10", "2025-01-12"), ("2026-01-10", "2026-01-12")]
# Run 46245426549 (2026-11-29): ALADIN was empty in every winter window above and in 2022-06, then the job hit
# its time limit. Look for its start with a few short windows instead.
ALADIN_EXTRA = [("2025-06-10", "2025-06-10"), ("2026-04-02", "2026-04-02"), ("2026-10-01", "2026-10-01")]
ONLY = sys.argv[1:]  # optional: section numbers to run, e.g. "2 3"
SR_RUNS = {
    "ecmwf_ifs": ["2024-03-13T12:00", "2024-03-14T00:00", "2024-12-15T06:00", "2025-01-15T18:00"],
    "icon_eu": ["2026-04-01T00:00", "2026-04-02T00:00"],
    "gfs_seamless": ["2026-04-01T00:00", "2026-04-02T00:00"],
    "chmi_aladin_central_europe_2km": ["2026-04-01T00:00", "2026-04-02T00:00"],
}
STEPS = {"ecmwf_ifs": (0.1, 0.1), "icon_eu": (0.0625, 0.0625), "gfs_seamless": (0.11, 0.11),
         "chmi_aladin_central_europe_2km": (0.021, 0.028)}
NB_VARS = ["visibility", "cloud_cover_low", "temperature_2m", "dew_point_2m", "relative_humidity_2m",
           "wind_speed_10m"]


def get(url, q):
    req = urllib.request.Request(url + "?" + urllib.parse.urlencode(q), headers={"User-Agent": UA})
    for attempt, wait in enumerate((5, None)):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                hdr = dict(r.headers)
                print(f"   cost={hdr.get('X-RateLimit-Cost')}")
                return json.load(r), hdr
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode("utf-8", "replace")
            if e.code == 429 and wait:
                time.sleep(int(e.headers.get("Retry-After") or 60))
                continue
            return {"error": f"HTTP {e.code}", "body": body}, dict(e.headers)
        except Exception as e:  # noqa: BLE001
            if wait is None:
                return {"error": f"{type(e).__name__}: {e}"}, {}
            time.sleep(wait)
    return {"error": "gave up"}, {}


def present(d, variables):
    h = d.get("hourly", {})
    n = len(h.get("time", []))
    full = [v for v in variables if h.get(v) and all(x is not None for x in h[v])]
    part = [f"{v}={sum(x is not None for x in h[v])}" for v in variables
            if h.get(v) and v not in full and any(x is not None for x in h[v])]
    empty = [v for v in variables if not h.get(v) or all(x is None for x in h[v])]
    return n, full, part, empty


def report(label, d):
    if "error" in d:
        print(f"{label}: {d}")
        return
    n, full, part, empty = present(d, VARS)
    t = d["hourly"]["time"]
    print(f"{label}: hours={n} {t[0] if t else '-'}..{t[-1] if t else '-'} grid={d.get('latitude')},{d.get('longitude')} "
          f"elev={d.get('elevation')}")
    print(f"   full ({len(full)}): {' '.join(full)}")
    if part:
        print(f"   partial: {' '.join(part)}")
    print(f"   empty ({len(empty)}): {' '.join(empty)}")


def main() -> int:
    lat, lon, elev = LBSF
    base = {"latitude": lat, "longitude": lon, "elevation": elev, "hourly": ",".join(VARS),
            "wind_speed_unit": "kn", "timezone": "UTC"}
    shown_headers = False

    print("== 1. Historical Forecast, LBSF")
    if ONLY and "1" not in ONLY:
        print("   skipped")
    for model in (MODELS if not ONLY or "1" in ONLY else []):
        windows = ALADIN_EXTRA if model.startswith("chmi") else HF_WINDOWS
        for start, end in windows:
            d, hdr = get(HF_URL, {**base, "models": model, "start_date": start, "end_date": end})
            if not shown_headers:
                print(f"   response headers: {hdr}")
                shown_headers = True
            report(f"HF {model} {start}..{end}", d)
            time.sleep(2)

    print("== 2. Single Runs, LBSF, 25 hours")
    for model, runs in SR_RUNS.items():
        for run in runs:
            d, _ = get(SR_URL, {**base, "models": model, "run": run, "forecast_hours": 25})
            report(f"SR {model} run {run}", d)
            time.sleep(2)

    print("== 3. Neighbourhood 3x3 around LBSF (Historical Forecast, 2026-01-10, nearest cell, model elevation)")
    for model, (dlat, dlon) in STEPS.items():
        lats, lons = [], []
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                lats.append(f"{lat + dy * dlat:.4f}")
                lons.append(f"{lon + dx * dlon:.4f}")
        d, _ = get(HF_URL, {"latitude": ",".join(lats), "longitude": ",".join(lons), "models": model,
                            "start_date": "2026-01-10", "end_date": "2026-01-10", "hourly": ",".join(NB_VARS),
                            "cell_selection": "nearest", "wind_speed_unit": "kn", "timezone": "UTC"})
        if isinstance(d, dict) and "error" in d:
            print(f"NB {model}: {d}")
        else:
            cells = [(x.get("latitude"), x.get("longitude"), x.get("elevation")) for x in d]
            print(f"NB {model}: {len(cells)} answers, {len(set(c[:2] for c in cells))} distinct cells: {cells}")
        time.sleep(2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
