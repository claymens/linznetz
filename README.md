# LINZ NETZ Power Data Archiver

![Vibe Coded](https://img.shields.io/badge/coded-by%20vibes-purple?style=for-the-badge)

> **Disclaimer:** This project was built purely for private pleasure to quickly have something working. It was not developed with any real requirements for code quality, robustness, or production readiness. Use at your own risk.

Scrapes quarter-hourly power consumption data from the LINZ NETZ portal, stores it in a SQLite database, and provides a browser-based viewer. Optionally pushes the data to Home Assistant. Intended to run daily as a cron job.

- ⚡ **Quarter-hourly data** scraped from the LINZ NETZ portal via Playwright
- 🗄️ **SQLite archive** with full history and incremental updates
- 🌐 **Browser-based viewer** — filter, sort, export CSV, no server needed
- 🏠 **Home Assistant integration** — Energy Dashboard with full historical data, plus the daily quarter-hour peak (kW)
- 📋 **Last run log** — `lastrun.log` always shows the output of the most recent run
- 🚨 **Failures are visible** — if the portal cannot be read (portal down, login or page changed, a month failed), `main.py` still finishes the database/HA steps but ends with `❌ Download from portal failed` and exit code 1 (also `get_data.py` on its own), so cron/monitoring notices

## Files

| File | Purpose |
|------|---------|
| `main.py` | Runs `get_data.py` then `db_update.py`; optionally `ha_import.py` with `--ha`; writes `lastrun.log` |
| `get_data.py` | Downloads CSVs from the LINZ NETZ portal via Playwright |
| `db_update.py` | Imports CSVs from `power_archive/` into `power_data.db` |
| `viewer.html` | Browser-based viewer for the SQLite database |
| `ha_import.py` | Pushes history to Home Assistant for the Energy Dashboard (optional) |
| `clear_sensor_stats.py` | Interactive tool to clear or range-delete HA statistics for any sensor |

## Setup

### 1. Virtual Environment
```bash
python3 -m venv venv
source venv/bin/activate.fish  # or activate (bash)
```

### 2. Install Dependencies
```bash
pip install -r requirements.txt
playwright install chromium --only-shell
```

### 3. Configure Credentials

Copy `.env.example` to `.env` and fill in:
```
LINZNETZ_USER=your_username
LINZNETZ_PWD=your_password
START_MONTH=2024-01
# END_MONTH defaults to the current month if omitted
# END_MONTH=2024-12

# Optional — required only for python main.py --ha
# HA_URL=ws://192.168.x.x:8123/api/websocket
# HA_TOKEN=your_long_lived_access_token
```

## Usage

### Run everything at once
```bash
python main.py              # download + update database
python main.py --ha         # download + update database + push to Home Assistant (incremental)
python main.py --ha_full 1m # re-download last 30 days from portal + reimport last 30 days into HA
python main.py --ha_full    # re-download all months from portal + full HA reimport from scratch
```

#### `--ha_full 1m` vs `--ha_full`

| Flag | Portal download | HA reimport |
|------|----------------|-------------|
| `--ha` | current month only | new complete days only |
| `--ha_full 1m` | last 30 days (1–2 months) | last 30 days |
| `--ha_full` | all months (full re-download) | full history |

**`--ha_full 1m` is useful whenever the portal silently revises past readings** — which happens with energy community data and estimated values that get corrected retroactively. Because the portal has a ~2-day lag and sometimes updates values days later, running `--ha_full 1m` periodically ensures those corrections are reflected in Home Assistant.

#### Recommended cron setup

A sensible setup runs the normal job daily and a 30-day reimport once a week to catch late portal updates:

```
# Daily at 02:21 — incremental update
21 2 * * * cd /path/to/linznetz && venv/bin/python main.py --ha

# Every Sunday at 03:00 — re-download last 30 days in case the portal revised past values
0 3 * * 0 cd /path/to/linznetz && venv/bin/python main.py --ha_full 1m
```

Or run the steps individually:

### 1. Download data from portal
```bash
python get_data.py           # normal run
python get_data.py --debug   # also print page URL and title at each navigation step
```
- Skips months already in `power_archive/` — no login needed if everything is up to date
- Always re-downloads the current month if not yet downloaded today (readings accumulate throughout the month)
- Months with no portal data get a `_NO_DATA` marker and are silently skipped on future runs

### 2. Update the database
```bash
python db_update.py           # import any files changed since last run
python db_update.py --last    # also print the last 20 entries
```
- Checks each file's modification time against the last run timestamp
- For any newer file: drops that month's rows and re-imports clean
- On first run, imports all files

### 3. View the data
Open `viewer.html` directly in a browser:
- First open: click **Open power_data.db** and locate the file — remembered for the session
- Reloads within the same browser session auto-load without prompting

Or serve via HTTP for fully automatic loading on every open:
```bash
python -m http.server 8000
# open http://localhost:8000/viewer.html
```

## Output Files

```
power_archive/power_data_YYYY-MM_<original_filename>.csv   downloaded data
power_archive/power_data_YYYY-MM_NO_DATA                   no-data marker
power_data.db                                               SQLite database
lastrun.log                                                 output of the last run
```

## Database Schema

Table: `consumption`

| Column | Type | Description |
|--------|------|-------------|
| `timestamp_from` | TEXT (PK) | Interval start (ISO 8601) |
| `timestamp_to` | TEXT | Interval end |
| `energy_kwh` | REAL | Total consumption in kWh |
| `is_estimated` | INTEGER | 1 if marked as substitute value (Ersatzwert) |
| `grid_kwh` | REAL | kWh drawn from the public grid after community offset |
| `community_kwh` | REAL | kWh supplied by the energy community (`energy_kwh − grid_kwh`) |
| `community_status` | TEXT | Community processing status (see legend below) |

### Community Status Legend

| Code | Meaning |
|------|---------|
| `M` | Measured |
| `EB` | Non-measured, trusted |
| `NV` | Value missing |
| `EN` | Non-measured, not trusted |
| `F` | Community data absent — `grid_kwh` equals `energy_kwh`, `community_kwh` is 0 |
| *(null)* | No community processing yet — `grid_kwh` equals `energy_kwh`, `community_kwh` is 0 |

## Home Assistant Integration (optional)

`ha_import.py` (run via `python main.py --ha`) pushes the hourly history into Home Assistant's long-term statistics over the WebSocket API, as **external statistics**:

| Statistic ID | Name | Column |
|---|---|---|
| `linznetz:energy` | Linz Netz Energy | `energy_kwh` |
| `linznetz:grid` | Linz Netz Grid | `grid_kwh` |
| `linznetz:community` | Linz Netz Community | `community_kwh` |
| `linznetz:peak_15min` | Linz Netz Quarter-hour Peak | `energy_kwh × 4` (kW) |
| `linznetz:peak_15min_before` / `_after` | … (before / from `HA_PEAK_SPLIT`) | same, split at that day — only if `HA_PEAK_SPLIT` is set |
| `linznetz:energy_before` / `_after` | Linz Netz Energy (before / from `HA_PEAK_SPLIT`) | `energy_kwh`, split at that day; `_after` sums from 0 at the split — only if `HA_PEAK_SPLIT` is set |

`linznetz:peak_15min` is a power statistic, not an energy sum: each hourly row holds the mean, min and max of that hour's four quarter-hour average powers in kW (total consumption, the value the Leistungspreis is billed on). HA derives daily/monthly rows from the hourly ones, so a **Statistics graph** card with `period: day` and `stat_types: [max]` shows the daily quarter-hour peak:

```yaml
type: statistics-graph
entities:
  - {entity: "linznetz:peak_15min", name: Peak}
period: day
stat_types: [max]
chart_type: bar
days_to_show: 14
```

**Optional before/after colouring.** The statistics graph colours per series, not per bar. To mark the days from a certain date (e.g. after a change that should lower the peak), set `HA_PEAK_SPLIT=YYYY-MM-DD` in `.env`. The import then also sends two disjoint series, `linznetz:peak_15min_before` and `linznetz:peak_15min_after`; stacked, every day has exactly one bar:

```yaml
type: statistics-graph
entities:
  - {entity: "linznetz:peak_15min_before", name: Peak, color: grey}
  - {entity: "linznetz:peak_15min_after", name: Peak, color: green}
period: day
stat_types: [max]
chart_type: bar-stack
days_to_show: 14
```

The same setting also splits daily consumption into `linznetz:energy_before` and `linznetz:energy_after` (energy sums; the `_after` sum starts at 0 on the split day, so its first day is a normal bar):

```yaml
type: statistics-graph
entities:
  - {entity: "linznetz:energy_before", name: Consumption, color: grey}
  - {entity: "linznetz:energy_after", name: Consumption, color: green}
period: day
stat_types: [change]
chart_type: bar-stack
days_to_show: 14
```

To change the date later, delete all four split statistics in HA (**Developer Tools → Statistics**) and their `ha_imported:…` keys in the `meta` table, then run the import again.

Its full history is backfilled once on the first `--ha` run after updating (tracked per series in the `meta` table: `ha_peak_imported`, `ha_imported:<statistic_id>`); later runs send it incrementally with the other series.

External statistics live only in HA's statistics tables. There are **no entities and nothing to add to `configuration.yaml`**: nothing in HA polls, logs warnings, or shows as unavailable, and the Energy Dashboard uses them directly. Re-running the import is safe — existing hours are updated, new ones are appended.

> Do **not** create sensors for this data (SQL, template or otherwise). An entity that reports a value makes HA compile its own statistics, which double-counts against the import; an entity without a value shows up as unavailable in Energy validation.

### Step 1 — Create a Long-Lived Access Token in HA

**Profile → Security → Long-Lived Access Tokens → Create token** — copy it, shown only once.

### Step 2 — Configure `.env`

```
HA_URL=ws://homeassistant.local:8123/api/websocket
HA_TOKEN=your_long_lived_access_token
```

### Step 3 — Run the initial import

```bash
python main.py --ha_full
```

Re-downloads all months from the portal, updates the database, and pushes the full hourly history to HA. No restart required. After this one-time backfill, use `python main.py --ha` for ongoing incremental updates.

### Step 4 — Configure the Energy Dashboard

1. **Settings → Dashboards → Energy**
2. Under **Electricity grid → Grid consumption**, click **Add consumption**
3. Search for **Linz Netz Grid** and select it
4. Optionally add **Linz Netz Community** as a second source or Solar source.
5. Save — historical data appears immediately

### Migrating from older versions

Older versions imported into `sensor.linz_netz_*` and needed SQL sensors (reading `/config/power_data.db`) or template sensors in `configuration.yaml` to anchor them. The SQL sensors logged `... returned no results` three times every 30 seconds; either kind shows as unavailable in Energy validation. To migrate:

1. Update this repo and run `python main.py --ha_full` (or, without re-downloading, `python -c "import asyncio, ha_import; asyncio.run(ha_import.main(full=True))"`) to create the `linznetz:*` statistics.
2. In **Settings → Dashboards → Energy**, replace the old Linz Netz sources with the new **Linz Netz Grid** / **Linz Netz Community** entries.
3. Remove the `Linz Netz` sensors (`sql:` or `template:`) from `configuration.yaml` and restart HA. Delete any placeholder `/config/power_data.db`.
4. If the old entities linger (template sensors with a `unique_id`), delete them under **Settings → Entities**.
5. Under **Developer Tools → Statistics**, delete the old `sensor.linz_netz_*` statistics (HA lists them as having no entity).

## Clearing HA Statistics (`clear_sensor_stats.py`)

A utility for removing wrong or duplicate historical statistics from Home Assistant — useful after a bad import, a sensor replacement, or portal data corrections.

```bash
python clear_sensor_stats.py              # list all HA sensors, pick interactively
python clear_sensor_stats.py <search>     # pre-filter the list by search string
```

**Examples:**
```bash
python clear_sensor_stats.py eve          # shows only sensors containing "eve"
python clear_sensor_stats.py pv           # shows only sensors containing "pv"
```

**Interactive flow:**

1. Connects to HA and lists all statistic IDs (filtered if a search string was given)
2. You pick a sensor by number
3. You enter an optional date range (`YYYY-MM-DD` or `YYYY-MM-DDTHH:MM:SS`)
4. A summary of what will be deleted is shown
5. Type `yes` to confirm — nothing is deleted until then

**No date range → clear all:**
Uses `recorder/clear_statistics` via the WebSocket API. Wipes the entire history for that sensor instantly. Irreversible.

**With date range → SSH + SQLite:**
The HA WebSocket API has no range-delete command, so the script SSHes into the HA host and deletes rows directly from `home-assistant_v2.db`. Requires passwordless SSH access to the HA host (key-based auth).

Additional `.env` keys for the SSH path (both optional):

```
HA_SSH_USER=root          # SSH user on the HA host (default: root)
HA_DB_PATH=/config/home-assistant_v2.db   # path to the HA SQLite DB on the host (default shown)
```

> **Note:** After a range-delete, cumulative sum sensors (energy, gas, water) will show a gap or jump at the deletion boundary. Use `ha_import.py` or HA's **Recorder → Adjust sum statistics** to correct the running total if needed.

## License

MIT — see [LICENSE](LICENSE).
