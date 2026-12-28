"""Scenario -> before/after GTFS. Pure Python — run: py -m pytest easy_r5/test/test_scenario_gtfs.py -v"""

import csv
import io
import zipfile

import pytest

from easy_r5.core import scenario, scenario_gtfs


def _zip(path, tables):
    with zipfile.ZipFile(path, "w") as z:
        for name, text in tables.items():
            z.writestr(name, text)
    return path


def _rows(path, name):
    with zipfile.ZipFile(path) as z:
        return list(csv.DictReader(io.StringIO(z.read(name).decode("utf-8-sig"))))


def _times(path, trip_id):
    return [(r["arrival_time"], r["departure_time"])
            for r in _rows(path, "stop_times.txt") if r["trip_id"] == trip_id]


def _feed(path, extra=None):
    """Route 86 (two trips out at 04:00 and 07:00, one back at 07:30) and route 9."""
    st = "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
    for trip, start, stops in (("a1", "04:00", "ABC"), ("a2", "07:00", "ABC"),
                               ("b1", "07:30", "CBA"), ("n1", "08:00", "AB")):
        h, m = (int(x) for x in start.split(":"))
        for i, stop in enumerate(stops):
            arr = h * 60 + m + i * 10
            dep = arr + (1 if i == 1 else 0)
            st += "{},{:02d}:{:02d}:00,{:02d}:{:02d}:00,{},{}\n".format(
                trip, arr // 60, arr % 60, dep // 60, dep % 60, stop, i + 1)
    tables = {
        "agency.txt": "agency_id,agency_name,agency_url,agency_timezone\nx,X,http://x.pl,Europe/Warsaw\n",
        "stops.txt": "stop_id,stop_name,stop_lat,stop_lon\nA,A,51.0,19.0\nB,B,51.1,19.0\nC,C,51.2,19.0\n",
        # BOM + quoted comma, as Polish feeds ship them
        "routes.txt": '﻿route_id,route_short_name,route_long_name,route_type\n'
                      'R86,86,"A, C",3\nR9,9,,3\n',
        "trips.txt": "route_id,service_id,trip_id,direction_id,block_id\n"
                     "R86,wk,a1,0,k\nR86,wk,a2,0,k\nR86,wk,b1,1,\nR9,wk,n1,0,\n",
        "stop_times.txt": st,
        # calendar_dates only, no calendar.txt
        "calendar_dates.txt": "service_id,date,exception_type\nwk,20261102,1\nwk,20261106,1\n",
        "transfers.txt": "from_stop_id,to_stop_id,from_route_id,to_route_id,transfer_type\n"
                         "A,A,R9,R86,0\nB,B,,,0\n",
        "shapes.txt": "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n",
    }
    tables.update(extra or {})
    return _zip(path, tables)


def _export(tmp_path, mods, **feed_kw):
    src = _feed(tmp_path / "city.zip", **feed_kw)
    result = scenario_gtfs.export_scenario({"modifications": mods}, [src], tmp_path / "out")
    return src, result["after"] / "city.zip", result


def test_remove_routes(tmp_path):
    src, after, result = _export(tmp_path, [{"type": "easy-remove-routes", "routes": ["9"]}])
    assert (result["before"] / "city.zip").read_bytes() == src.read_bytes()
    assert [r["route_id"] for r in _rows(after, "routes.txt")] == ["R86"]
    assert [t["trip_id"] for t in _rows(after, "trips.txt")] == ["a1", "a2", "b1"]
    assert {r["trip_id"] for r in _rows(after, "stop_times.txt")} == {"a1", "a2", "b1"}
    assert [r["from_stop_id"] for r in _rows(after, "transfers.txt")] == ["B"]
    with zipfile.ZipFile(after) as z:
        assert "shapes.txt" in z.namelist()  # untouched tables are copied
    assert _rows(after, "routes.txt")[0]["route_long_name"] == "A, C"


def test_speed_scales_ride_time_and_keeps_dwell(tmp_path):
    _, after, _ = _export(tmp_path, [
        {"type": "easy-adjust-speed", "routes": ["city:R86"], "scale": 0.5}])
    # rides 10 min and 9 min double; the 1 min dwell at B stays
    assert _times(after, "a2") == [("07:00:00", "07:00:00"), ("07:20:00", "07:21:00"),
                                   ("07:39:00", "07:39:00")]
    assert _times(after, "n1")[1] == ("08:10:00", "08:11:00")  # other route untouched


def test_new_headway(tmp_path):
    _, after, _ = _export(tmp_path, [{"type": "easy-set-headway", "routes": ["86"],
                                      "headway_minutes": 5, "start": "05:00", "end": "23:00"}])
    trips = {t["trip_id"]: t for t in _rows(after, "trips.txt")}
    # a2 and b1 start inside the window -> gone; a1 (04:00) stays as scheduled
    assert set(trips) == {"a1", "n1", "a1__headway", "b1__headway"}
    assert trips["a1__headway"]["service_id"] == "easy_r5_daily"
    assert trips["a1__headway"]["block_id"] == ""
    assert _times(after, "a1__headway") == [("00:00:00", "00:00:00"), ("00:10:00", "00:11:00"),
                                            ("00:20:00", "00:20:00")]
    freq = {r["trip_id"]: r for r in _rows(after, "frequencies.txt")}
    assert freq["b1__headway"] == {"trip_id": "b1__headway", "start_time": "05:00:00",
                                   "end_time": "23:00:00", "headway_secs": "300",
                                   "exact_times": "0"}
    daily = _rows(after, "calendar.txt")[0]
    assert (daily["service_id"], daily["monday"], daily["sunday"]) == ("easy_r5_daily", "1", "1")
    assert (daily["start_date"], daily["end_date"]) == ("20261102", "20261106")


def test_new_line_goes_into_its_own_feed(tmp_path):
    line = scenario.line_to_add_trips([(19.0, 51.0), (19.0, 51.01), (19.0, 51.03)], mode="TRAM",
                                      name="T1", dwell_seconds=20, headway_minutes=6,
                                      start="06:00", end="22:00")
    src, after, result = _export(tmp_path, [line])
    assert result["feeds"] == ["city.zip", "easy_r5_scenario.zip"]
    assert after.read_bytes() == src.read_bytes()  # nothing else changed
    new = result["after"] / "easy_r5_scenario.zip"
    assert _rows(new, "feed_info.txt")[0]["feed_id"] == "easy_r5_scenario"
    assert _rows(new, "agency.txt")[0]["agency_timezone"] == "Europe/Warsaw"
    route = _rows(new, "routes.txt")[0]
    assert (route["route_short_name"], route["route_type"]) == ("T1", "0")
    assert [t["direction_id"] for t in _rows(new, "trips.txt")] == ["0", "1"]
    hops = line["frequencies"][0]["hopTimes"]
    out, back = _times(new, "new_1_t1_d0"), _times(new, "new_1_t1_d1")
    assert out[0] == ("00:00:00", "00:00:20")
    assert out[1][0] == scenario_gtfs._hms(20 + hops[0])
    assert back[1][0] == scenario_gtfs._hms(20 + hops[1])  # reversed hop order
    assert [r["stop_id"] for r in _rows(new, "stop_times.txt")][3:] == [
        "new_1_s3", "new_1_s2", "new_1_s1"]
    assert {r["headway_secs"] for r in _rows(new, "frequencies.txt")} == {"360"}


@pytest.mark.parametrize("mods, message", [
    ([{"type": "remove-stops"}], "remove-stops"),
    ([{"type": "easy-remove-routes", "routes": ["404"]}], "not found"),
    ([{"type": "easy-remove-routes", "routes": ["86"]},
      {"type": "easy-set-headway", "routes": ["86"]}], "changed twice"),
])
def test_refused_scenarios_write_nothing(tmp_path, mods, message):
    with pytest.raises(scenario_gtfs.ExportError, match=message):
        _export(tmp_path, mods)
    assert not (tmp_path / "out").exists()


def test_headway_on_frequency_route_is_refused(tmp_path):
    freq = "trip_id,start_time,end_time,headway_secs\na1,06:00:00,09:00:00,600\n"
    with pytest.raises(scenario_gtfs.ExportError, match="frequency-based"):
        _export(tmp_path, [{"type": "easy-set-headway", "routes": ["86"]}],
                extra={"frequencies.txt": freq})


def test_output_folder_must_be_empty(tmp_path):
    (tmp_path / "out" / "after").mkdir(parents=True)
    (tmp_path / "out" / "after" / "old.zip").write_bytes(b"x")
    with pytest.raises(scenario_gtfs.ExportError, match="not empty"):
        _export(tmp_path, [{"type": "easy-remove-routes", "routes": ["9"]}])
