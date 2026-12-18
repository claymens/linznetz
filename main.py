import sys
import os
import traceback
from datetime import datetime, timedelta

LASTRUN_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lastrun.log")
OK = "✅ "
FAIL = "❌ "


class _Tee:
    def __init__(self, *streams):
        self._streams = streams

    def write(self, data):
        for s in self._streams:
            s.write(data)
            s.flush()  # keep lastrun.log complete even if the process is killed

    def flush(self):
        for s in self._streams:
            s.flush()


def run():
    from get_data import run_archiver
    from db_update import main as update_db

    ha_full = "--ha_full" in sys.argv
    ha = "--ha" in sys.argv or ha_full

    ha_full_period = None
    if ha_full:
        idx = sys.argv.index("--ha_full")
        if idx + 1 < len(sys.argv) and not sys.argv[idx + 1].startswith("-"):
            ha_full_period = sys.argv[idx + 1]

    # Determine which months to force re-download from the portal
    force_months = None
    force_all = False
    if ha_full:
        now = datetime.now()
        if ha_full_period == "1m":
            # Last 30 days can span two calendar months
            since = now - timedelta(days=30)
            months = set()
            d = since
            while d <= now:
                months.add(d.strftime("%Y-%m"))
                d += timedelta(days=1)
            force_months = sorted(months)
        else:
            force_all = True

    steps = 3 if ha else 2

    print("━" * 50)
    print(f"  Step 1/{steps} — Downloading data from portal")
    print("━" * 50)
    # A failed download (portal down, login or page changed) must not end as "All done":
    # the remaining steps still run (they only re-send what the database has), but the run
    # exits 1 so cron-run.sh raises the alert.
    download_ok = run_archiver(force_months=force_months, force_all=force_all)

    print("━" * 50)
    print(f"  Step 2/{steps} — Updating database")
    print("━" * 50)
    update_db()

    if ha:
        import asyncio
        from ha_import import main as ha_import
        print("━" * 50)
        print(f"  Step 3/{steps} — Pushing to Home Assistant")
        print("━" * 50)
        asyncio.run(ha_import(full=ha_full, last_period=ha_full_period))

    if not download_ok:
        print(f"{FAIL}Download from portal failed: no new data (see step 1).\n")
        raise SystemExit(1)
    print(f"{OK}All done.\n")


if __name__ == "__main__":
    with open(LASTRUN_LOG, "w") as _log:
        _log.write(f"Run: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n")
        _log.flush()
        sys.stdout = _Tee(sys.__stdout__, _log)
        sys.stderr = _Tee(sys.__stderr__, _log)
        exit_code = 0
        try:
            run()
        except SystemExit as e:
            exit_code = e.code
            if e.code not in (None, 0):
                print(f"{FAIL}Exited with code {e.code}", file=sys.stderr)
        except BaseException:
            # print while stderr still goes to lastrun.log (cron output is lost otherwise)
            traceback.print_exc()
            print(f"{FAIL}Run failed (traceback above)", file=sys.stderr)
            exit_code = 1
        finally:
            sys.stdout = sys.__stdout__
            sys.stderr = sys.__stderr__
    sys.exit(exit_code)
