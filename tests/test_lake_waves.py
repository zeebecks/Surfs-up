"""Decoding, sharing, and fallback behavior for NOAA's Great Lakes wave runs."""

import asyncio
import struct
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
from test_app import Base

from app.services import lake_waves
from app.services.weather import WeatherStore

RUN = datetime(2026, 12, 23, 13, tzinfo=timezone.utc)
HEIGHT, PERIOD, DIRECTION = 3, 11, 10


def message(run, hour, number, values, nx=2):
    """A minimal GRIB2 message; None marks land. Values are stored in hundredths."""

    def section(kind, body):
        return struct.pack(">IB", len(body) + 5, kind) + body

    micro = 1_000_000
    grid = struct.pack(">BIBBH", 0, len(values), 0, 0, 30) + b"\x06" + bytes(15)
    grid += struct.pack(">IIIIB", nx, len(values) // nx, 43_700_000, 272_290_000, 0)
    grid += struct.pack(">IIII", 25 * micro, 265 * micro, 2_539_703, 2_539_703)
    grid += b"\x00\x40" + struct.pack(">II", 25 * micro, 25 * micro) + bytes(8)
    product = struct.pack(">HHBB", 0, 0, 0, number) + bytes(6) + b"\x01"
    product += struct.pack(">I", hour) + bytes(12)
    present = [value for value in values if value is not None]
    bits = "".join("0" if value is None else "1" for value in values).ljust(8, "0")
    body = b"".join(
        [
            section(1, bytes(7) + struct.pack(">H5B", *run.timetuple()[:6]) + bytes(2)),
            section(3, grid),
            section(4, product),
            section(5, struct.pack(">IHfHHBB", len(present), 0, 0, 0, 2, 16, 0)),
            section(6, b"\x00" + bytes([int(bits, 2)])),
            section(7, struct.pack(f">{len(present)}H", *(round(v * 100) for v in present))),
            b"7777",
        ]
    )
    return b"GRIB\x00\x00\x0a\x02" + struct.pack(">Q", len(body) + 16) + body


def model_file(run=RUN, hours=150):
    # The first cell is land; the spot sits beside it, so its neighbor must be used.
    return b"".join(
        message(run, hour, number, [None, value, 9, 9])
        for hour in range(hours)
        for number, value in ((HEIGHT, 1.86), (PERIOD, 8.2), (DIRECTION, 145))
    )


class DecodeTests(Base):
    points = {"spot": (43.7, -87.71)}

    def test_reads_the_nearest_water_cell_without_rounding_to_feet(self):
        run, spots = lake_waves.decode(model_file(), self.points)
        self.assertEqual(run, RUN)
        self.assertEqual(len(spots["spot"]), 150)
        first = spots["spot"][0]
        self.assertEqual(first["time"], "2026-12-23T13:00:00+00:00")
        self.assertEqual(first["end"], "2026-12-23T14:00:00+00:00")
        self.assertEqual(
            (first["wave_height_m"], first["wave_period_s"], first["wave_dir_deg"]),
            (1.86, 8.2, 145),
        )

    def test_a_spot_far_from_water_is_left_out(self):
        _, spots = lake_waves.decode(model_file(), {**self.points, "inland": (43.7, -89)})
        self.assertEqual(set(spots), {"spot"})

    def test_bad_or_partial_files_are_rejected(self):
        good = model_file()
        for raw in (b"", b"<html>Not found</html>", good[:-10], model_file(hours=48)):
            with self.subTest(size=len(raw)), self.assertRaises(ValueError):
                lake_waves.decode(raw, self.points)

    def test_runs_are_requested_only_after_they_are_published(self):
        def newest(hour, minute):
            return lake_waves.recent_runs(datetime(2026, 12, 23, hour, minute, tzinfo=timezone.utc))

        self.assertEqual(newest(13, 39)[0].hour, 7)
        self.assertEqual(newest(13, 41), [RUN, RUN - timedelta(hours=6)])
        self.assertEqual(newest(0, 30)[0], datetime(2026, 12, 22, 19, tzinfo=timezone.utc))


class FetchTests(Base):
    now = RUN + timedelta(hours=1)

    def fetch(self, store, lake, now=None):
        """Fetch waves for two spots at once; ``lake`` maps a request to a response."""
        self.lake_requests = 0

        def respond(request):
            if request.url.host == "nomads.ncep.noaa.gov":
                self.lake_requests += 1
                return lake(request)
            self.assertEqual(request.url.params["models"], "ecmwf_wam")
            hourly = {
                "time": ["2026-12-23T18:00"],
                "wave_height": [1.5],
                "wave_peak_period": [6],
                "wave_direction": [150],
            }
            lat, lng = request.url.params["latitude"], request.url.params["longitude"]
            return httpx.Response(200, json={"latitude": lat, "longitude": lng, "hourly": hourly})

        spots = [s for s in self.spots if s.id.startswith("sheboygan")]

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                return await asyncio.gather(*(store.fetch_waves(client, spot) for spot in spots))

        with patch("app.services.weather.utcnow", return_value=now or self.now):
            return asyncio.run(run())

    def test_one_download_serves_every_spot_until_the_next_run(self):
        store = WeatherStore()

        def lake(request):
            self.assertEqual(request.url.params["dir"], "/glwu.20261223")
            self.assertEqual(request.url.params["file"], "glwu.grlc_2p5km.t13z.grib2")
            return httpx.Response(200, content=model_file())

        results = self.fetch(store, lake)
        self.assertEqual(self.lake_requests, 1)
        for result in results:
            self.assertEqual(result["source"], "NOAA Great Lakes")
            self.assertFalse(result["backup"])
            self.assertEqual(len(result["rows"]), 150)
        self.fetch(store, lake, self.now + timedelta(hours=3))
        self.assertEqual(self.lake_requests, 0)

    def test_a_late_run_keeps_the_previous_one(self):
        def lake(request):
            if ".t13z." in request.url.params["file"]:
                return httpx.Response(404)
            return httpx.Response(200, content=model_file(RUN - timedelta(hours=6)))

        results = self.fetch(WeatherStore(), lake)
        self.assertEqual(results[0]["run"], "2026-12-23T07:00:00+00:00")
        self.assertFalse(results[0]["backup"])

    def test_an_outage_uses_labeled_ecmwf_without_hammering_noaa(self):
        results = self.fetch(WeatherStore(), lambda request: httpx.Response(503))
        self.assertEqual(self.lake_requests, 2)  # The two newest runs, once each.
        for result in results:
            self.assertEqual(result["source"], "ECMWF (Open-Meteo)")
            self.assertTrue(result["backup"])
            self.assertEqual(result["rows"][0]["wave_period_s"], 6)

    def test_an_old_run_is_not_passed_off_as_current(self):
        store = WeatherStore()
        self.fetch(store, lambda request: httpx.Response(200, content=model_file()))
        later = self.now + timedelta(hours=20)
        results = self.fetch(store, lambda request: httpx.Response(503), later)
        self.assertTrue(all(result["backup"] for result in results))
