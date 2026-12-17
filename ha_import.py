"""
Push power_data.db statistics into Home Assistant for the Energy Dashboard.
Run once to backfill all history; safe to re-run after new data is imported —
only complete days are ever sent, so HA never shows a partial-day bar.

Requires in .env:
  HA_URL   = ws://192.168.x.x:8123/api/websocket
  HA_TOKEN = <long-lived access token>
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import websockets
from dotenv import load_dotenv

load_dotenv()

DB_PATH  = os.path.join(os.path.dirname(os.path.abspath(__file__)), "power_data.db")
HA_URL   = os.getenv("HA_URL", "ws://homeassistant.local:8123/api/websocket")
HA_TOKEN = os.getenv("HA_TOKEN")
TZ       = ZoneInfo("Europe/Vienna")
CHUNK    = 2000  # hourly entries per WebSocket message


# External statistics: "<source>:<id>" with source != "recorder". They live only in
# HA's statistics tables and need no entity, so nothing in HA polls, warns, or shows
# as unavailable. The Energy Dashboard picks them up by name.
SOURCE = "linznetz"
SERIES = [
    (f"{SOURCE}:energy",    "Linz Netz Energy",    "energy_kwh"),
    (f"{SOURCE}:grid",      "Linz Netz Grid",      "grid_kwh"),
    (f"{SOURCE}:community", "Linz Netz Community", "community_kwh"),
]

# Quarter-hour peak power (Leistungspreis): one hourly row per hour with mean/min/max
# of that hour's four quarter-hour averages in kW (energy_kwh * 4 = total consumption,
# the value the power price is billed on). HA derives day/week/month rows from the
# hourly ones, so a statistics-graph card with period "day" and stat_types [max]
# shows the daily quarter-hour peak.
#
# Optional: HA_PEAK_SPLIT=YYYY-MM-DD in .env (e.g. the day a change was made) also
# imports the peak as two disjoint series, before and from that day, so a stacked
# bar chart can colour them differently (statistics-graph colours per series, not
# per bar). Not set = only linznetz:peak_15min.
PEAK_SERIES = [
    # (statistic_id, name, lower bound, upper bound) — bounds are local hours, None = open
    (f"{SOURCE}:peak_15min", "Linz Netz Quarter-hour Peak", None, None),
]
_split = os.getenv("HA_PEAK_SPLIT", "").strip()
if _split:
    try:
        PEAK_MARK = datetime.strptime(_split, "%Y-%m-%d").strftime("%Y-%m-%dT00:00:00")
    except ValueError:
        raise SystemExit(f"HA_PEAK_SPLIT must be YYYY-MM-DD, got {_split!r}")
    PEAK_SERIES += [
        (f"{SOURCE}:peak_15min_before", f"Linz Netz Quarter-hour Peak (before {_split})", None,      PEAK_MARK),
        (f"{SOURCE}:peak_15min_after",  f"Linz Netz Quarter-hour Peak (from {_split})",   PEAK_MARK, None),
    ]

# With HA_PEAK_SPLIT set, daily consumption is split the same way (stacked bars with
# stat_types [change]): two energy sum series, before and from that day. The "after"
# series counts its sum from 0 at the split, so its first day is not a jump.
SPLIT_SUM_SERIES = []
if _split:
    SPLIT_SUM_SERIES = [
        # (statistic_id, name, column, lower bound, upper bound)
        (f"{SOURCE}:energy_before", f"Linz Netz Energy (before {_split})", "energy_kwh", None,      PEAK_MARK),
        (f"{SOURCE}:energy_after",  f"Linz Netz Energy (from {_split})",   "energy_kwh", PEAK_MARK, None),
    ]


def peak_meta_key(statistic_id: str) -> str:
    """meta key set once a peak (or split energy) series' full history has been backfilled."""
    return "ha_peak_imported" if statistic_id == f"{SOURCE}:peak_15min" else f"ha_imported:{statistic_id}"


def get_meta(key: str) -> str | None:
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row[0] if row else None


def set_last_import(until_hour: str) -> None:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('ha_last_import', ?)",
        (datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),)
    )
    # Store the actual data boundary so the next incremental run starts from here,
    # not from the wall-clock time this script ran (which would be after until_hour).
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('ha_last_until', ?)",
        (until_hour,)
    )
    # Track the highest boundary ever sent. If a day later loses rows and falls below
    # the complete-day threshold, HA still holds entries for that range with old
    # cumulative sums. ha_max_until lets us detect and overwrite those stale entries.
    prev_max = conn.execute(
        "SELECT value FROM meta WHERE key = 'ha_max_until'"
    ).fetchone()
    if not prev_max or until_hour > prev_max[0]:
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('ha_max_until', ?)",
            (until_hour,)
        )
    conn.commit()
    conn.close()


def get_complete_until_hour() -> str | None:
    """Return midnight after the last complete day, or None if no complete days exist.

    A day is complete when it has >= 92 quarter-hour readings. 92 is the minimum
    for any real complete day (spring-forward loses 1h → 23h × 4 = 92 slots).
    Normal and fall-back days produce 96 stored rows (fall-back duplicates are
    dropped by the PRIMARY KEY on timestamp_from).
    """
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("""
        SELECT DATE(timestamp_from) AS day
        FROM consumption
        GROUP BY day
        HAVING COUNT(*) >= 92
        ORDER BY day DESC
        LIMIT 1
    """).fetchone()
    conn.close()
    if not row:
        return None
    last_complete = datetime.strptime(row[0], "%Y-%m-%d")
    until = last_complete + timedelta(days=1)
    return until.strftime("%Y-%m-%dT%H:00:00")


def load_hourly(col: str, since_hour: str | None, until_hour: str | None,
                base_hour: str | None = None) -> list[dict]:
    """Aggregate 15-min intervals into hourly buckets with a running cumulative sum.
    Always computes the full cumulative sum; only returns entries in [since_hour, until_hour).
    base_hour: count the sum from 0 at that hour (hours before it are not added)."""
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute(f"""
        SELECT strftime('%Y-%m-%dT%H:00:00', timestamp_from) AS hour,
               ROUND(SUM({col}), 4) AS kwh
        FROM consumption
        GROUP BY hour
        ORDER BY hour
    """).fetchall()
    conn.close()

    result, running = [], 0.0
    for hour, kwh in rows:
        kwh = kwh or 0.0
        if base_hour and hour < base_hour:
            continue
        running = round(running + kwh, 4)
        after_since = since_hour is None or hour >= since_hour
        before_until = until_hour is None or hour < until_hour
        if after_since and before_until:
            dt = datetime.fromisoformat(hour).replace(tzinfo=TZ)
            result.append({"start": dt.isoformat(), "sum": running, "state": kwh})
    return result


def load_hourly_peak(since_hour: str | None, until_hour: str | None) -> list[dict]:
    """Hourly mean/min/max of the quarter-hour average power in kW, in [since_hour, until_hour)."""
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("""
        SELECT strftime('%Y-%m-%dT%H:00:00', timestamp_from) AS hour,
               AVG(energy_kwh) * 4, MIN(energy_kwh) * 4, MAX(energy_kwh) * 4
        FROM consumption
        WHERE energy_kwh IS NOT NULL
        GROUP BY hour
        ORDER BY hour
    """).fetchall()
    conn.close()

    result = []
    for hour, mean, lo, hi in rows:
        if (since_hour is None or hour >= since_hour) and (until_hour is None or hour < until_hour):
            dt = datetime.fromisoformat(hour).replace(tzinfo=TZ)
            result.append({"start": dt.isoformat(), "mean": round(mean, 3),
                           "min": round(lo, 3), "max": round(hi, 3)})
    return result


async def send_chunks(ws, msg_id: int, metadata: dict, stats: list[dict]) -> tuple[int, bool]:
    all_ok = True
    for i in range(0, len(stats), CHUNK):
        await ws.send(json.dumps({
            "id": msg_id,
            "type": "recorder/import_statistics",
            "metadata": metadata,
            "stats": stats[i : i + CHUNK],
        }))
        result = json.loads(await ws.recv())
        ok = result.get("success", False)
        all_ok = all_ok and ok
        end = min(i + CHUNK, len(stats))
        print(f"  {'✅' if ok else '❌'} entries {i + 1}–{end}" +
              (f"  error: {result.get('error')}" if not ok else ""))
        msg_id += 1
    return msg_id, all_ok


async def import_peak(ws, msg_id: int, statistic_id: str, name: str,
                      since_hour: str | None, until_hour: str | None) -> tuple[int, bool]:
    stats = load_hourly_peak(since_hour, until_hour)
    print(f"{name}: {len(stats)} entries")
    return await send_chunks(ws, msg_id, {
        "has_mean": True,
        "has_sum":  False,
        "mean_type":  1,          # StatisticMeanType.ARITHMETIC
        "unit_class": "power",
        "name":     name,
        "source":   SOURCE,
        "statistic_id": statistic_id,
        "unit_of_measurement": "kW",
    }, stats)


def clamp(since: str | None, until: str | None, lo: str | None, hi: str | None):
    """Intersect [since, until) with [lo, hi); returns None if empty."""
    a = max(x for x in (since, lo) if x) if (since or lo) else None
    b = min(x for x in (until, hi) if x) if (until or hi) else None
    return None if (a and b and a >= b) else (a, b)


async def import_series(ws, msg_id: int, statistic_id: str, name: str, col: str,
                        since_hour: str | None, until_hour: str | None,
                        base_hour: str | None = None) -> tuple[int, bool]:
    stats = load_hourly(col, since_hour, until_hour, base_hour)
    print(f"{name}: {len(stats)} entries")
    all_ok = True
    for i in range(0, len(stats), CHUNK):
        chunk = stats[i : i + CHUNK]
        await ws.send(json.dumps({
            "id": msg_id,
            "type": "recorder/import_statistics",
            "metadata": {
                "has_mean": False,
                "has_sum":  True,
                # Required since HA 2026.11 (omitting them is deprecated and will be
                # rejected): 0 = StatisticMeanType.NONE, unit_class matches kWh.
                "mean_type":  0,
                "unit_class": "energy",
                "name":     name,
                "source":   SOURCE,
                "statistic_id": statistic_id,
                "unit_of_measurement": "kWh",
            },
            "stats": chunk,
        }))
        result = json.loads(await ws.recv())
        ok = result.get("success", False)
        if not ok:
            all_ok = False
        end = min(i + CHUNK, len(stats))
        print(f"  {'✅' if ok else '❌'} entries {i + 1}–{end}" +
              (f"  error: {result.get('error')}" if not ok else ""))
        msg_id += 1
    return msg_id, all_ok


async def main(full: bool = False, last_period: str | None = None):
    missing = [k for k, v in [("HA_URL", HA_URL), ("HA_TOKEN", HA_TOKEN)] if not v]
    if missing:
        raise SystemExit(f"{', '.join(missing)} not set — add to .env")

    until_hour = get_complete_until_hour()
    if not until_hour:
        print("No complete day data found — nothing to import.")
        return

    # Extend the upper bound to cover any entries HA may hold from a previous run
    # where more days were complete. Without this, a day that later loses rows (portal
    # revision drops it below 92 readings) leaves a stale HA entry with an old
    # cumulative sum — producing a negative spike at that boundary after any reimport.
    ha_max_until = get_meta("ha_max_until")
    effective_until = max(until_hour, ha_max_until) if ha_max_until else until_hour
    if effective_until != until_hour:
        print(f"Note: extending upper bound from {until_hour} to {effective_until} "
              f"to overwrite stale HA entries from a previous import.\n")

    if full:
        if last_period == "1m":
            since_hour = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%dT%H:00:00")
            print(f"Full reimport for last 30 days from {since_hour} → {effective_until}\n")
        else:
            since_hour = None
            print(f"Full reimport — sending complete history up to {effective_until}\n")
    else:
        last_import = get_meta("ha_last_import")
        last_run    = get_meta("last_run")  # unix timestamp written by db_update.py

        if last_import and last_run:
            last_import_dt = datetime.fromisoformat(last_import)
            last_run_dt    = datetime.fromtimestamp(float(last_run))
            if last_import_dt >= last_run_dt and all(get_meta(peak_meta_key(p[0])) for p in PEAK_SERIES + SPLIT_SUM_SERIES):
                print("Database unchanged since last import — nothing to do.")
                return

        last_until = get_meta("ha_last_until")
        if last_until:
            since_hour = last_until
            print(f"Incremental import from {since_hour} → {effective_until} (complete days only)\n")
        else:
            since_hour = None
            print(f"First import — sending full history up to {effective_until}\n")

    print(f"Connecting to {HA_URL} …")
    try:
        async with websockets.connect(HA_URL) as ws:
            msg = json.loads(await ws.recv())
            if msg.get("type") != "auth_required":
                raise SystemExit(f"Unexpected response from HA: {msg}")
            await ws.send(json.dumps({"type": "auth", "access_token": HA_TOKEN}))
            msg = json.loads(await ws.recv())
            if msg["type"] != "auth_ok":
                raise SystemExit("Authentication failed — check HA_TOKEN in .env")
            print("Authenticated.\n")

            all_ok = True
            msg_id = 1
            for statistic_id, name, col in SERIES:
                msg_id, ok = await import_series(ws, msg_id, statistic_id, name, col,
                                                 since_hour, effective_until)
                if not ok:
                    all_ok = False
                print()

            # A peak series not imported before gets its whole history once.
            new_peaks = []
            for statistic_id, name, lo, hi in PEAK_SERIES:
                backfill = not get_meta(peak_meta_key(statistic_id))
                rng = clamp(None if backfill else since_hour, effective_until, lo, hi)
                if rng is None:
                    continue
                msg_id, ok = await import_peak(ws, msg_id, statistic_id, name, *rng)
                all_ok = all_ok and ok
                if backfill:
                    new_peaks.append(statistic_id)
                print()

            # Split energy series: same backfill rule; "after" sums count from its lower bound.
            for statistic_id, name, col, lo, hi in SPLIT_SUM_SERIES:
                backfill = not get_meta(peak_meta_key(statistic_id))
                rng = clamp(None if backfill else since_hour, effective_until, lo, hi)
                if rng is None:
                    continue
                msg_id, ok = await import_series(ws, msg_id, statistic_id, name, col, *rng, base_hour=lo)
                all_ok = all_ok and ok
                if backfill:
                    new_peaks.append(statistic_id)
                print()

        if all_ok:
            set_last_import(effective_until)
            if new_peaks:
                conn = sqlite3.connect(DB_PATH)
                for statistic_id in new_peaks:
                    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                                 (peak_meta_key(statistic_id), datetime.now().strftime("%Y-%m-%dT%H:%M:%S")))
                conn.commit()
                conn.close()
            print("Import complete.")
        else:
            print("Import finished with errors — ha_last_import not updated, will retry next run.")

    except OSError as e:
        raise SystemExit(f"Cannot reach Home Assistant at {HA_URL}\n  {e}")
    except websockets.exceptions.InvalidURI:
        raise SystemExit(f"Invalid HA_URL format: {HA_URL}\n  Expected: ws://<host>:8123/api/websocket")
    except websockets.exceptions.WebSocketException as e:
        raise SystemExit(f"WebSocket error: {e}")


if __name__ == "__main__":
    asyncio.run(main())
