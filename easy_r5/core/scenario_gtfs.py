"""Write a scenario out as GTFS: the input feeds before, and edited copies after.

Pure stdlib — unit-testable outside QGIS. R5 has no GTFS export, so this re-applies
the four modification types BuildScenario writes to the feed tables, following what
R5 7.6 does in memory (RemoveTrips, AdjustSpeed, AdjustFrequency, AddTrips and
``applyScenarioIfAny`` in EasyR5Runner.java). New lines go into their own feed, so
their ids cannot collide with anything in the input.
"""

from __future__ import annotations

import csv
import io
import math
import shutil
import zipfile
from pathlib import Path

from . import scenario
from .gtfs_calendar import _gtfs_date, _iter_rows

SUPPORTED = ("add-trips",) + scenario.EASY_TYPES
NEW_FEED_ID = "easy_r5_scenario"
DAILY_SERVICE = "easy_r5_daily"

_DAYS = scenario._ALL_DAYS


class ExportError(ValueError):
    """The scenario cannot be written as GTFS."""


# --- small helpers ----------------------------------------------------------

def _seconds(text):
    """'25:01:30' -> 90090; blank -> None."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        h, m, s = (int(x) for x in text.split(":"))
    except ValueError:
        raise ExportError("Bad GTFS time {!r}.".format(text))
    return h * 3600 + m * 60 + s


def _hms(seconds):
    return "{:02d}:{:02d}:{:02d}".format(seconds // 3600, seconds % 3600 // 60, seconds % 60)


def _round(x):
    return int(math.floor(x + 0.5))  # Java Math.round, not Python's banker's rounding


def _header(zf, name):
    if name not in zf.namelist():
        return []
    with zf.open(name) as fh:
        first = next(csv.reader(io.TextIOWrapper(fh, encoding="utf-8-sig", newline="")), [])
    return [h.strip().lower() for h in first]


def _write_table(zout, name, header, rows):
    with zout.open(name, "w", force_zip64=True) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8", newline="")
        writer = csv.writer(text)
        writer.writerow(header)
        for row in rows:
            writer.writerow([row.get(h, "") for h in header])
        text.flush()
        text.detach()


def _unique(wanted, taken):
    name, n = wanted, 2
    while name in taken:
        name, n = "{}_{}".format(wanted, n), n + 1
    return name


# --- reading ----------------------------------------------------------------

class _Feed:
    def __init__(self, path):
        self.path = Path(path)
        try:
            self.zf = zipfile.ZipFile(self.path)
        except (OSError, zipfile.BadZipFile) as exc:
            raise ExportError("Cannot open {}: {}".format(self.path.name, exc))
        names = set(self.zf.namelist())
        missing = {"stops.txt", "routes.txt", "trips.txt", "stop_times.txt"} - names
        if missing:
            raise ExportError("{} is not a GTFS feed: missing {} at the zip root.".format(
                self.path.name, ", ".join(sorted(missing))))
        # Same rule as R5: feed_info.feed_id, else the file name.
        info = next(_iter_rows(self.zf, "feed_info.txt"), {})
        self.feed_id = info.get("feed_id", "").strip() or self.path.stem
        self.routes = {r["route_id"]: r for r in _iter_rows(self.zf, "routes.txt")}
        self.trips = {t["trip_id"]: t for t in _iter_rows(self.zf, "trips.txt")}
        # changes, filled by the modifications
        self.removed_routes = set()
        self.removed_trips = set()
        self.times = {}        # (trip_id, stop_sequence) -> (arrival, departure) strings
        self.new_trips = []    # trip rows
        self.new_stop_times = []
        self.new_frequencies = []
        self.daily_service = None

    def close(self):
        self.zf.close()

    @property
    def changed(self):
        return bool(self.removed_trips or self.removed_routes or self.times or self.new_trips)

    def stop_times_of(self, trip_ids):
        """{trip_id: [rows sorted by stop_sequence]} for the given trips."""
        out = {}
        for row in _iter_rows(self.zf, "stop_times.txt"):
            if row.get("trip_id") in trip_ids:
                out.setdefault(row["trip_id"], []).append(row)
        for rows in out.values():
            rows.sort(key=lambda r: int(r["stop_sequence"]))
        return out

    def current_times(self, row):
        key = (row["trip_id"], row["stop_sequence"].strip())
        if key in self.times:
            arr, dep = self.times[key]
        else:
            arr, dep = row.get("arrival_time", ""), row.get("departure_time", "")
        return _seconds(arr), _seconds(dep)

    def date_range(self):
        dates = []
        for r in _iter_rows(self.zf, "calendar.txt"):
            dates += [r.get("start_date", ""), r.get("end_date", "")]
        dates += [r.get("date", "") for r in _iter_rows(self.zf, "calendar_dates.txt")
                  if r.get("exception_type", "").strip() == "1"]
        out = []
        for d in dates:
            try:
                out.append(_gtfs_date(d))
            except (ValueError, IndexError):
                continue
        return out


def _resolve_routes(feeds, refs, warn):
    """[(feed, route_id)] per reference, tiers as in EasyR5Runner.resolveRoutes:
    feed:route_id, then route_id, then route_short_name; only routes that have trips."""
    with_trips = [(f, rid) for f in feeds
                  for rid in dict.fromkeys(t["route_id"] for t in f.trips.values())]
    keys = (
        lambda f, rid: "{}:{}".format(f.feed_id, rid),
        lambda f, rid: rid,
        lambda f, rid: f.routes.get(rid, {}).get("route_short_name", ""),
    )
    out = []
    for ref in refs:
        want = str(ref).strip()
        hits = []
        for key in keys:
            hits = [(f, rid) for f, rid in with_trips if key(f, rid) == want]
            if hits:
                break
        if not hits:
            raise ExportError("Route '{}' not found in the feeds (match by route_short_name, "
                              "route_id or feed:route_id).".format(want))
        if len(hits) > 1:
            warn("Route '{}' matches {} routes: {} - use feed:route_id to pick one.".format(
                want, len(hits), ", ".join("{}:{}".format(f.feed_id, r) for f, r in hits)))
        out += [h for h in hits if h not in out]
    return out


def _by_feed(hits):
    out = {}
    for feed, route_id in hits:
        out.setdefault(feed, set()).add(route_id)
    return out


# --- the modifications -------------------------------------------------------

def _adjust_speed(feed, route_ids, scale):
    """R5 AdjustSpeed: ride times / scale, dwell times kept, first arrival fixed."""
    trip_ids = {t for t, row in feed.trips.items() if row["route_id"] in route_ids}
    for trip_id, rows in feed.stop_times_of(trip_ids).items():
        clock, prev_dep = None, None
        for row in rows:
            arr, dep = feed.current_times(row)
            if arr is None and dep is None:
                continue  # untimed stop: R5 (and any reader) interpolates it again
            arr = dep if arr is None else arr
            dep = arr if dep is None else dep
            clock = float(arr) if clock is None else clock + (arr - prev_dep) / scale
            new_arr = _round(clock)
            clock += dep - arr
            feed.times[(trip_id, row["stop_sequence"].strip())] = (_hms(new_arr), _hms(_round(clock)))
            prev_dep = dep


def _set_headway(feed, route_id, headway_s, start_s, end_s):
    """R5 AdjustFrequency with retainTripsOutsideFrequencyEntries, as the runner builds it."""
    trip_ids = sorted(t for t, row in feed.trips.items() if row["route_id"] == route_id)
    name = feed.routes.get(route_id, {}).get("route_short_name") or route_id
    if any(r.get("trip_id") in set(trip_ids) for r in _iter_rows(feed.zf, "frequencies.txt")):
        raise ExportError("Route {} is already frequency-based (frequencies.txt); R5 cannot set a "
                          "new headway on it.".format(name))
    stop_times = feed.stop_times_of(set(trip_ids))

    # R5 trip pattern = stop sequence + pickup/drop-off types; trips are read in trip_id order.
    patterns = {}
    first_dep = {}
    for trip_id in trip_ids:
        rows = stop_times.get(trip_id)
        if not rows:
            continue
        arr, dep = feed.current_times(rows[0])
        dep = arr if dep is None else dep
        if dep is None:
            continue  # R5 skips trips whose first or last stop has no time
        first_dep[trip_id] = dep
        key = tuple((r["stop_id"], r.get("pickup_type", "") or "0",
                     r.get("drop_off_type", "") or "0") for r in rows)
        patterns.setdefault(key, []).append(trip_id)

    # One source trip per direction: the earliest trip of the busiest pattern.
    main = {}
    for trips in patterns.values():
        direction = feed.trips[trips[0]].get("direction_id", "") or "0"
        if direction not in main or len(trips) > len(main[direction]):
            main[direction] = trips
    taken = set(feed.trips)
    for direction in sorted(main):
        source = min(main[direction], key=lambda t: (first_dep[t], t))
        new_id = _unique(source + "__headway", taken)
        taken.add(new_id)
        feed.new_trips.append(dict(feed.trips[source], trip_id=new_id,
                                   service_id=feed.daily_service, block_id=""))
        offset = first_dep[source]
        for i, row in enumerate(stop_times[source]):
            arr, dep = feed.current_times(row)
            if i == 0:
                arr = dep = offset
            feed.new_stop_times.append(dict(
                row, trip_id=new_id,
                arrival_time="" if arr is None else _hms(arr - offset),
                departure_time="" if dep is None else _hms(dep - offset)))
        feed.new_frequencies.append({
            "trip_id": new_id, "start_time": _hms(start_s), "end_time": _hms(end_s),
            "headway_secs": str(headway_s), "exact_times": "0"})

    # R5 drops the service days of trips starting strictly inside the window.
    feed.removed_trips |= {t for t, dep in first_dep.items() if start_s < dep < end_s}


def _new_line_tables(mods, feed_id, timezone, start_date, end_date):
    """{file name: (header, rows)} for the feed that carries every ``add-trips``."""
    stops, routes, trips, stop_times, frequencies = [], [], [], [], []
    for k, mod in enumerate(mods, 1):
        name = str(mod.get("comment") or "new {}".format(k))
        points = mod.get("stops") or []
        if len(points) < 2 or any("lat" not in p or "lon" not in p for p in points):
            raise ExportError("New line '{}': every stop needs lat and lon (stops referenced by id "
                              "are not supported by the export).".format(name))
        route_id = "new_{}".format(k)
        stop_ids = ["{}_s{}".format(route_id, i) for i in range(1, len(points) + 1)]
        stops += [{"stop_id": s, "stop_name": "{} stop {}".format(name, i),
                   "stop_lat": str(p["lat"]), "stop_lon": str(p["lon"])}
                  for i, (s, p) in enumerate(zip(stop_ids, points), 1)]
        routes.append({"route_id": route_id, "agency_id": NEW_FEED_ID, "route_short_name": name,
                       "route_long_name": "", "route_type": str(mod.get("mode", 3))})
        for t, entry in enumerate(mod.get("frequencies") or [], 1):
            hops, dwells = entry.get("hopTimes"), entry.get("dwellTimes")
            if (entry.get("headwaySecs") is None or not hops or not dwells
                    or len(hops) != len(points) - 1 or len(dwells) != len(points)):
                raise ExportError("New line '{}': only frequency entries with hopTimes, dwellTimes, "
                                  "headwaySecs, startTime and endTime can be exported.".format(name))
            directions = [(0, stop_ids, hops, dwells)]
            if mod.get("bidirectional", True):
                directions.append((1, stop_ids[::-1], hops[::-1], dwells[::-1]))
            for direction, ids, hop, dwell in directions:
                trip_id = "{}_t{}_d{}".format(route_id, t, direction)
                trips.append({"route_id": route_id, "service_id": DAILY_SERVICE,
                              "trip_id": trip_id, "direction_id": str(direction)})
                clock = 0
                for i, stop_id in enumerate(ids):
                    departure = clock + int(dwell[i])
                    stop_times.append({"trip_id": trip_id, "arrival_time": _hms(clock),
                                       "departure_time": _hms(departure), "stop_id": stop_id,
                                       "stop_sequence": str(i + 1)})
                    clock = departure + (int(hop[i]) if i < len(hop) else 0)
                frequencies.append({
                    "trip_id": trip_id, "start_time": _hms(int(entry["startTime"])),
                    "end_time": _hms(int(entry["endTime"])),
                    "headway_secs": str(int(entry["headwaySecs"])), "exact_times": "0"})

    url = "https://github.com/GISBoost/easy-R5"
    tables = {
        "agency.txt": [{"agency_id": NEW_FEED_ID, "agency_name": "Easy-R5 scenario",
                        "agency_url": url, "agency_timezone": timezone}],
        "feed_info.txt": [{"feed_publisher_name": "Easy-R5", "feed_publisher_url": url,
                           "feed_lang": "en", "feed_id": feed_id}],
        "calendar.txt": [_daily_calendar(DAILY_SERVICE, start_date, end_date)],
        "stops.txt": stops, "routes.txt": routes, "trips.txt": trips,
        "stop_times.txt": stop_times, "frequencies.txt": frequencies,
    }
    return {name: (list(rows[0]), rows) for name, rows in tables.items()}


def _daily_calendar(service_id, start_date, end_date):
    row = {"service_id": service_id}
    row.update({d: "1" for d in _DAYS})
    row.update({"start_date": start_date.strftime("%Y%m%d"), "end_date": end_date.strftime("%Y%m%d")})
    return row


# --- writing ----------------------------------------------------------------

def _write_feed(feed, out_path, start_date, end_date):
    """Copy ``feed`` to ``out_path``, rewriting only the tables the scenario touches."""
    gone_t, gone_r = feed.removed_trips, feed.removed_routes

    def keep(row):
        return not (row.get("trip_id") in gone_t or row.get("route_id") in gone_r
                    or row.get("from_trip_id") in gone_t or row.get("to_trip_id") in gone_t
                    or row.get("from_route_id") in gone_r or row.get("to_route_id") in gone_r)

    def kept(name):
        return (r for r in _iter_rows(feed.zf, name) if keep(r))

    def stop_times():
        for row in kept("stop_times.txt"):
            key = (row["trip_id"], row.get("stop_sequence", "").strip())
            if key in feed.times:
                row["arrival_time"], row["departure_time"] = feed.times[key]
            yield row
        yield from feed.new_stop_times

    def chain(first, extra):
        yield from first
        yield from extra

    tables = {}  # name -> (header, rows)

    def table(name, rows, needed=()):
        header = _header(feed.zf, name)
        header += [h for h in needed if h not in header]
        tables[name] = (header, rows)

    for name in ("routes.txt", "transfers.txt", "fare_rules.txt"):
        if name in feed.zf.namelist() and (gone_t or gone_r):
            table(name, kept(name))
    if gone_t or feed.new_trips:
        table("trips.txt", chain(kept("trips.txt"), feed.new_trips))
    if gone_t or feed.times or feed.new_stop_times:
        table("stop_times.txt", stop_times())
    if feed.new_frequencies:
        table("frequencies.txt", chain(kept("frequencies.txt"), feed.new_frequencies),
              needed=list(feed.new_frequencies[0]))
    elif gone_t and "frequencies.txt" in feed.zf.namelist():
        table("frequencies.txt", kept("frequencies.txt"))
    if feed.new_trips:
        daily = _daily_calendar(feed.daily_service, start_date, end_date)
        table("calendar.txt", chain(_iter_rows(feed.zf, "calendar.txt"), [daily]), needed=list(daily))

    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in feed.zf.infolist():
            if info.filename in tables or info.is_dir():
                continue
            with feed.zf.open(info) as src, zout.open(info.filename, "w", force_zip64=True) as dst:
                shutil.copyfileobj(src, dst)
        for name, (header, rows) in tables.items():
            _write_table(zout, name, header, rows)


def export_scenario(data, gtfs_paths, out_dir, *, info=lambda _: None, warn=lambda _: None):
    """Write ``out_dir/before`` (copies of ``gtfs_paths``) and ``out_dir/after``.

    ``data`` is a scenario dict (``scenario.load_scenario``). Both folders must be
    empty or absent: each is meant to be given to Build R5 network as it is.
    Returns ``{"before": Path, "after": Path, "feeds": [file names written to after]}``.
    """
    mods = data["modifications"]
    bad = sorted({m.get("type") for m in mods} - set(SUPPORTED))
    if bad:
        raise ExportError("Only the changes Build scenario writes can be exported as GTFS; this "
                          "file also has: {}.".format(", ".join(bad)))
    out_dir = Path(out_dir)
    before, after = out_dir / "before", out_dir / "after"
    for folder in (before, after):
        if folder.exists() and any(folder.iterdir()):
            raise ExportError("{} is not empty - choose another output folder.".format(folder))
    if not gtfs_paths:
        raise ExportError("No GTFS .zip feeds given.")

    feeds = []
    try:
        for p in gtfs_paths:
            feeds.append(_Feed(p))
        ids = [f.feed_id for f in feeds]
        if len(set(ids)) != len(ids):
            raise ExportError("Two feeds share the same feed_id - R5 cannot load them together.")

        dates = [d for f in feeds for d in f.date_range()]
        if not dates:
            raise ExportError("The feeds have no service dates (calendar.txt / calendar_dates.txt).")
        start_date, end_date = min(dates), max(dates)
        for f in feeds:
            services = {t["service_id"] for t in f.trips.values()}
            f.daily_service = _unique(DAILY_SERVICE, services)

        def of_type(name):
            return [m for m in mods if m["type"] == name]

        # R5 sorts modifications: speed (0), headway (50), removal (60), new lines (70).
        for m in of_type("easy-adjust-speed"):
            scale = float(m.get("scale", 1.0))
            if scale <= 0:
                raise ExportError("Speed scale must be positive.")
            for feed, route_ids in _by_feed(_resolve_routes(feeds, m["routes"], warn)).items():
                _adjust_speed(feed, route_ids, scale)
                info("{}: speed x{} on routes {}".format(
                    feed.path.name, scale, ", ".join(sorted(route_ids))))

        removed = []
        for m in of_type("easy-remove-routes"):
            removed += _resolve_routes(feeds, m["routes"], warn)

        headway_done = []
        for m in of_type("easy-set-headway"):
            headway_s = _round(float(m.get("headway_minutes", 10)) * 60)
            start_s = scenario.hhmm_seconds(m.get("start", "05:00"))
            end_s = scenario.hhmm_seconds(m.get("end", "23:00"))
            for feed, route_id in _resolve_routes(feeds, m["routes"], warn):
                if (feed, route_id) in removed or (feed, route_id) in headway_done:
                    raise ExportError("Route {} is changed twice (removed or re-timed) - R5 cannot "
                                      "apply that.".format(route_id))
                headway_done.append((feed, route_id))
                _set_headway(feed, route_id, headway_s, start_s, end_s)
                info("{}: route {} every {} s, {}-{}".format(
                    feed.path.name, route_id, headway_s, _hms(start_s), _hms(end_s)))

        for feed, route_ids in _by_feed(removed).items():
            feed.removed_routes |= route_ids
            trips = {t for t, row in feed.trips.items() if row["route_id"] in route_ids}
            feed.removed_trips |= trips
            info("{}: removed routes {} ({} trips)".format(
                feed.path.name, ", ".join(sorted(route_ids)), len(trips)))

        before.mkdir(parents=True, exist_ok=True)
        after.mkdir(parents=True, exist_ok=True)
        written = []
        for f in feeds:
            shutil.copyfile(f.path, before / f.path.name)
            if f.changed:
                _write_feed(f, after / f.path.name, start_date, end_date)
            else:
                shutil.copyfile(f.path, after / f.path.name)
            written.append(f.path.name)

        new_lines = of_type("add-trips")
        if new_lines:
            feed_id = _unique(NEW_FEED_ID, set(ids))
            timezone = next((a.get("agency_timezone", "") for a in _iter_rows(
                feeds[0].zf, "agency.txt")), "")
            if not timezone:
                raise ExportError("{} has no agency_timezone.".format(feeds[0].path.name))
            tables = _new_line_tables(new_lines, feed_id, timezone, start_date, end_date)
            name = _unique(feed_id, {Path(w).stem for w in written}) + ".zip"
            with zipfile.ZipFile(after / name, "w", zipfile.ZIP_DEFLATED) as zout:
                for table_name, (header, rows) in tables.items():
                    _write_table(zout, table_name, header, rows)
            written.append(name)
            info("{}: {} new line(s)".format(name, len(new_lines)))
    finally:
        for f in feeds:
            f.close()
    return {"before": before, "after": after, "feeds": written}
