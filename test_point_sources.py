"""Offline checks for public station and offshore provenance, missing data and source reuse."""

from contextlib import redirect_stderr
from datetime import UTC, datetime
import io
import unittest
from unittest.mock import patch

import h5py
import numpy as np

import marine
import stations
from point_sources import stamp


NOW = datetime(2026, 11, 10, 19, tzinfo=UTC)


class StationTests(unittest.TestCase):
    def test_wis2_correction_keeps_observation_time_and_replaces_original_across_pages(self):
        station = "0-20000-0-68712"
        prefix = stations.PREFIX + station + "_20261216T"
        correction = prefix + "060000-1797406075.0.bufr4"
        original = prefix + "060000.bufr4"
        following = prefix + "070000.bufr4"
        first = f"""<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
            <Contents><Key>{correction}</Key><ETag>rev1</ETag><LastModified>2026-12-16T07:27:56.000Z</LastModified></Contents>
            <NextContinuationToken>more</NextContinuationToken></ListBucketResult>"""
        second = f"""<ListBucketResult>
            <Contents><Key>{original}</Key><ETag>rev0</ETag><LastModified>2026-12-16T06:35:05.000Z</LastModified></Contents>
            <Contents><Key>{following}</Key><ETag>next</ETag><LastModified>2026-12-16T07:20:08.000Z</LastModified></Contents>
            </ListBucketResult>"""
        now = datetime(2026, 12, 16, 8, tzinfo=UTC)
        with patch.object(stations, "fetch", side_effect=[(first.encode(), {}), (second.encode(), {})]):
            reports = stations.latest_reports(station, now)
        self.assertEqual(reports, [
            (now.replace(hour=7), following, "next", "2026-12-16T07:20:08.000Z"),
            (now.replace(hour=6), correction, "rev1", "2026-12-16T07:27:56.000Z"),
        ])

    def test_bad_keys_do_not_hide_valid_reports_or_bypass_the_observation_window(self):
        station = "0-20000-0-68712"
        prefix = stations.PREFIX + station + "_"

        def index(*names):
            contents = "".join(f"<Contents><Key>{prefix}{name}.bufr4</Key><ETag>r</ETag>"
                               "<LastModified>2026-11-10T18:30:00Z</LastModified></Contents>" for name in names)
            return f"<ListBucketResult>{contents}</ListBucketResult>".encode(), {}

        invalid = ("20261110T250000", "20261110T170000-other", "bad")
        page = index(*invalid, "20261110T180000", "20261108T010000-123.0", "20261110T200000")
        with patch.object(stations, "fetch", return_value=page), redirect_stderr(io.StringIO()):
            reports = stations.latest_reports(station, NOW)
        self.assertEqual([stamp(r[0]) for r in reports], ["2026-11-10T18:00:00Z"])
        # A changed upstream format must not look like a quiet station.
        with patch.object(stations, "fetch", return_value=index(*invalid)), self.assertRaises(ValueError):
            stations.latest_reports(station, NOW)

    def test_wis2_uses_publication_time_even_if_revisions_arrive_out_of_order(self):
        station = "0-20000-0-68712"
        prefix = stations.PREFIX + station + "_20261110T180000"
        page = f"""<ListBucketResult>
            <Contents><Key>{prefix}-1.bufr4</Key><ETag>a</ETag><LastModified>2026-11-10T18:31:00Z</LastModified></Contents>
            <Contents><Key>{prefix}-2.bufr4</Key><ETag>b</ETag><LastModified>2026-11-10T18:45:00Z</LastModified></Contents>
            <Contents><Key>{prefix}-3.bufr4</Key><ETag>c</ETag><LastModified>2026-11-10T18:40:00Z</LastModified></Contents>
            <Contents><Key>{prefix}-4.bufr4</Key><ETag>d</ETag><LastModified>bad</LastModified></Contents>
            </ListBucketResult>"""
        with patch.object(stations, "fetch", return_value=(page.encode(), {})), redirect_stderr(io.StringIO()):
            reports = stations.latest_reports(station, NOW)
        self.assertEqual(reports, [(NOW.replace(hour=18), prefix + "-2.bufr4", "b", "2026-11-10T18:45:00Z")])

    def test_humidity_uses_measured_value_then_dewpoint(self):
        self.assertEqual(stations.humidity(80, None, None)[0], 80)
        self.assertEqual(stations.humidity(None, 287.15, 287.15)[0], 100)
        self.assertTrue(70 < stations.humidity(None, 293.15, 288.15)[0] < 75)
        self.assertEqual(stations.humidity(None, 285, None), (None, None))
        self.assertEqual(stations.humidity(None, 285, 297), (None, None))

    def test_station_cache_uses_matching_revision_and_preserves_measurement_time(self):
        slug = "paternoster"
        station = stations.STATIONS[slug][0]
        prior = {"station_id": station, "source_etag": "rev1", "observed_utc": stamp(NOW)}
        item = (NOW, "unused", "rev1", stamp(NOW))
        with (patch.dict(stations.STATIONS, {slug: stations.STATIONS[slug]}, clear=True),
              patch.object(stations, "collect_bulletins", return_value=([], {}, [])),
              patch.object(stations, "latest_reports", return_value=[item]),
              patch.object(stations, "fetch", side_effect=AssertionError("cached payload downloaded"))):
            result = stations.update_stations({"towns": {slug: prior}}, now=NOW)
        self.assertEqual(result["towns"][slug], prior)
        self.assertEqual(result["history"][slug], [prior])
        self.assertEqual(result["refresh_errors"], [])
        self.assertNotIn("darling", result["towns"])

    def test_failure_at_one_station_does_not_update_times_or_drop_other_reports(self):
        old = {"towns": {"paternoster": {"station_id": stations.STATIONS["paternoster"][0],
                                         "observed_utc": "2026-11-09T12:00:00Z"}}}
        def list_reports(station, now):
            if station == stations.STATIONS["paternoster"][0]:
                raise OSError("source offline")
            return []
        with (patch.object(stations, "latest_reports", side_effect=list_reports),
              patch.object(stations, "collect_bulletins", return_value=([], {}, [])), redirect_stderr(io.StringIO())):
            result = stations.update_stations(old, now=NOW)
        self.assertEqual(result["towns"], old["towns"])
        self.assertEqual(result["refresh_errors"], ["paternoster"])
        self.assertEqual(result["history"]["paternoster"], [old["towns"]["paternoster"]])


class OffshoreTests(unittest.TestCase):
    def test_swell_index_selects_only_partition_one(self):
        idx = b"1:0:d=t:HTSGW:surface:\n2:10:d=t:SWELL:1 in sequence:\n3:20:d=t:SWELL:2 in sequence:\n4:40:d=t:SWPER:1 in sequence:\n5:50:d=t:SWPER:2 in sequence:\n"
        with patch.object(marine, "fetch", return_value=(idx, {})):
            _, fields, _ = marine.wave_index(NOW, 3)
        self.assertEqual(fields, {"SWELL": (10, 19), "SWPER": (40, 49)})

    def test_current_wave_and_sst_versions_only_probe_metadata(self):
        with (patch.object(marine, "wave_index", return_value=("wave-url", {}, "digest")),
              patch.object(marine, "fetch", return_value=(b"", {"ETag": "revision"})) as wave):
            token = {"source_url": "wave-url", "index_sha256": "digest", "etag": "revision"}
            self.assertEqual(marine.read_waves(NOW, token, True), (token, None))
        wave.assert_called_once_with("wave-url", limit=0, method="HEAD")
        url = marine.OISST + "/202611/oisst-avhrr-v02r01.20261109_preliminary.nc"
        with patch.object(marine, "fetch", return_value=(b"", {"ETag": "version"})) as sst:
            token = {"source_url": url, "etag": "version", "last_modified": None}
            self.assertEqual(marine.read_sst(NOW, token, True), (token, None))
        sst.assert_called_once_with(url, limit=0, method="HEAD")

    def test_daily_sst_uses_source_datum_time_units_and_wet_mask(self):
        data = io.BytesIO()
        with h5py.File(data, "w") as f:
            f.attrs["time_coverage_start"] = np.bytes_("2026-11-09T00:00:00Z")
            f.attrs["time_coverage_end"] = np.bytes_("2026-11-09T23:59:59Z")
            f["time"] = [17844.]
            f["time"].attrs["units"] = np.bytes_("days since 1978-01-01 12:00:00")
            f["lat"] = np.arange(720) * .25 - 89.875
            f["lon"] = np.arange(1440) * .25 + .125
            v = f.create_dataset("sst", (1, 1, 720, 1440), dtype="i2", fillvalue=-999, chunks=(1, 1, 1, 40))
            v.attrs.update({"units": np.bytes_("Celsius"), "_FillValue": [-999],
                            "scale_factor": [.01], "add_offset": [0]})
            lat, lon = marine.AREAS["columbine"][2]
            v[0, 0, round((lat + 89.875) / .25), round((lon - .125) / .25)] = 1651
        rows = marine.sample_sst(data.getvalue(), datetime(2026, 11, 9).date(), "test-source")
        self.assertEqual(set(rows), {"columbine"})
        self.assertEqual(rows["columbine"]["temperature_c"], 16.51)
        self.assertEqual(rows["columbine"]["valid_utc"], "2026-11-09T12:00:00Z")
        with self.assertRaises(ValueError):
            marine.sample_sst(data.getvalue(), NOW.date(), "test-source")

    def test_missing_wave_retains_original_while_sst_updates_only_at_named_coast(self):
        name = marine.AREAS["saldanha"][0]
        prior = {"valid_utc": "2026-11-09T03:00:00Z", "swell_height_m": 1.2}
        previous = {"towns": {"langebaan": {"area_name": name, "wave": prior}}}
        sample = {"valid_utc": stamp(NOW), "latitude": -33.125, "longitude": 17.625, "temperature_c": 17}
        complete_sst = {area: {**sample, "latitude": spec[2][0], "longitude": spec[2][1]}
                        for area, spec in marine.AREAS.items()}
        with (patch.object(marine, "read_sst", return_value=({}, complete_sst)),
              patch.object(marine, "read_waves", side_effect=OSError("no waves")), redirect_stderr(io.StringIO())):
            result = marine.update_marine(previous, now=NOW)
        self.assertEqual(result["towns"]["langebaan"]["wave"], prior)
        self.assertEqual(result["towns"]["langebaan"]["sst"]["distance_km"], 38.17)
        self.assertIn("Offshore", result["towns"]["langebaan"]["area_name"])
        self.assertNotIn("malmesbury", result["towns"])
        self.assertEqual(result["refresh_errors"], ["wave"])


if __name__ == "__main__":
    unittest.main()
