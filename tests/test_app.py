"""Offline regression checks. Never opens or modifies the developer's surf.db."""

import asyncio
import atexit
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

_test_directory = tempfile.TemporaryDirectory(prefix="lake-surf-tests-")
atexit.register(_test_directory.cleanup)
os.environ["DATABASE_URL"] = "sqlite:///" + str(Path(_test_directory.name) / "test.db")
os.environ["WEATHER_REFRESH"] = "0"
os.environ["SURF_DEMO"] = "0"

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.database import engine, init_db
from app.main import app
from app.services.scoring import rate
from app.services.spot_repo import get_all_spots, seed_spots_if_empty
from app.services.weather import (
    GFS_CELL,
    STATIONS,
    WeatherStore,
    add_nws_gusts,
    blend_wind,
    buoy_rest,
    direction,
    parse_ndbc,
    parse_nws,
    speed,
    stamp,
    utcnow,
    weather,
)


def fixture_rows(now=None):
    now = (now or utcnow()).replace(minute=0, second=0, microsecond=0)
    return [
        dict(
            time=stamp(now + timedelta(hours=i)),
            end=stamp(now + timedelta(hours=i + 1)),
            wind_kts=15 + i,
            wind_dir_deg=90,
            gust_kts=20 + i,
        )
        for i in range(49)
    ]


def forecast(**changes):
    return {
        "wind_kts": 15,
        "wind_dir_deg": 90,
        "gust_kts": 20,
        "wave_height_m": 1,
        "wave_period_s": 5,
        "wave_dir_deg": 90,
        "status": "fresh",
        "wave_status": "fresh",
        **changes,
    }


class Base(unittest.TestCase):
    def setUp(self):
        init_db()
        with engine.begin() as db:
            for table in ("spots", "checkins", "weather_cache"):
                db.execute(text(f"DELETE FROM {table}"))
        seed_spots_if_empty()
        weather.records.clear()
        weather.ready = False
        weather.demo = False
        weather.refreshing = False
        self.spots = get_all_spots()
        self.spot = next(s for s in self.spots if s.id == "sheboygan-elbow")


class ScoringTests(Base):
    def test_longer_peak_period_rates_better(self):
        scores = [
            rate(self.spot, forecast(wave_period_s=period))["surf_score"] for period in (4, 6, 8)
        ]
        self.assertEqual(scores, sorted(set(scores)))

    def test_flat_water_cannot_score_as_surf(self):
        result = rate(self.spot, forecast(wave_height_m=0))
        self.assertEqual(result["surf_score"], 0)
        self.assertGreater(result["wind_score"], 0)

    def test_calm_wind_has_no_building_potential(self):
        result = rate(self.spot, forecast(wind_kts=0, gust_kts=0, wave_height_m=0))
        self.assertEqual(result["wind_score"], 0)
        self.assertEqual(result["surf_score"], 0)

    def test_wind_only_is_still_useful(self):
        result = rate(self.spot, forecast(wave_height_m=None))
        self.assertIsNotNone(result["wind_score"])
        self.assertIsNone(result["surf_score"])
        self.assertEqual(result["confidence"], "Wind model only")

    def test_missing_wind_is_not_north_or_calm(self):
        for field in ("wind_kts", "wind_dir_deg"):
            self.assertIsNone(rate(self.spot, forecast(**{field: None}))["wind_score"])

    def test_offshore_cleanup_beats_strong_onshore_for_existing_waves(self):
        clean = rate(self.spot, forecast(wind_kts=8, wind_dir_deg=270, gust_kts=10))
        choppy = rate(self.spot, forecast(wind_kts=28, wind_dir_deg=90, gust_kts=34))
        self.assertGreater(clean["surf_score"], choppy["surf_score"])
        self.assertLess(clean["wind_score"], choppy["wind_score"])

    def test_wrong_wave_direction_does_not_rate_well(self):
        self.assertEqual(rate(self.spot, forecast(wave_dir_deg=270))["surf_score"], 0)

    def test_stale_forecast_is_not_ranked(self):
        result = rate(self.spot, forecast(status="stale"))
        self.assertIsNone(result["surf_score"])
        self.assertIsNone(result["wind_score"])

    def test_stale_waves_allow_only_wind_rating(self):
        result = rate(self.spot, forecast(wave_status="stale"))
        self.assertIsNone(result["surf_score"])
        self.assertIsNotNone(result["wind_score"])


class ParserTests(unittest.TestCase):
    def test_wave_only_buoy_preserves_waves_without_inventing_wind(self):
        now = utcnow().replace(second=0, microsecond=0)
        raw = (
            "#YY MM DD hh mm WDIR WSPD GST WVHT DPD APD MWD PRES ATMP WTMP DEWP VIS PTDY TIDE\n"
            + now.strftime("%Y %m %d %H %M")
            + " MM MM MM 1.6 MM MM 89 MM MM 21.5 MM MM MM MM\n"
        )
        result = parse_ndbc(raw, now)
        self.assertEqual(result["measurements"]["wave_height_m"]["value"], 1.6)
        self.assertEqual(result["measurements"]["water_temp_c"]["value"], 21.5)
        self.assertIsNone(result["measurements"]["wave_period_s"])
        self.assertIsNone(result["measurements"]["wind_kts"])
        self.assertIsNone(result["measurements"]["wind_dir_deg"])
        self.assertEqual(result["history"][0]["wave_height_m"], 1.6)

    def test_grid_gusts_honor_units_and_intervals(self):
        now = utcnow().replace(minute=0, second=0, microsecond=0)
        rows = fixture_rows(now)
        for row in rows:
            row["gust_kts"] = None
        add_nws_gusts(
            rows,
            {
                "properties": {
                    "windGust": {
                        "uom": "wmoUnit:km_h-1",
                        "values": [
                            {"validTime": stamp(now) + "/PT2H", "value": 37.04},
                            {"validTime": stamp(now + timedelta(hours=2)) + "/PT1H", "value": None},
                        ],
                    }
                }
            },
        )
        self.assertEqual(rows[0]["gust_kts"], 20)
        self.assertEqual(rows[1]["gust_kts"], 20)
        self.assertIsNone(rows[2]["gust_kts"])

    def test_ndbc_each_field_keeps_its_own_time(self):
        now = utcnow().replace(second=0, microsecond=0)
        header = "#YY MM DD hh mm WDIR WSPD GST WVHT DPD MWD WTMP\n#yr mo dy hr mn degT m/s m/s m sec degT degC\n"
        raw = header + now.strftime("%Y %m %d %H %M") + " 30 8 10 MM MM MM 18\n"
        raw += (now - timedelta(minutes=10)).strftime("%Y %m %d %H %M") + " 45 9 11 1.0 5 32 18.1\n"
        data = parse_ndbc(raw, now)["measurements"]
        self.assertAlmostEqual(data["wind_kts"]["value"], 15.551, places=3)
        self.assertEqual(data["wave_height_m"]["value"], 1)
        self.assertNotEqual(data["wind_kts"]["time"], data["wave_height_m"]["time"])

    def test_ndbc_bad_future_and_old_rows_do_not_become_readings(self):
        now = utcnow()
        raw = "#YY MM DD hh mm WDIR WSPD GST WVHT DPD MWD WTMP\n"
        raw += (now + timedelta(days=1)).strftime("%Y %m %d %H %M") + " 0 8 10 1 5 30 18\n"
        raw += (now - timedelta(days=2)).strftime("%Y %m %d %H %M") + " 0 8 10 1 5 30 18\n"
        raw += now.strftime("%Y %m %d %H %M") + " MM NaN -1 99 99 999 999\n"
        self.assertTrue(all(v is None for v in parse_ndbc(raw, now)["measurements"].values()))

    def test_ndbc_calm_and_north_are_real_values(self):
        now = utcnow()
        raw = (
            "#YY MM DD hh mm WDIR WSPD GST WVHT DPD MWD WTMP\n"
            + now.strftime("%Y %m %d %H %M")
            + " 0 0 0 0 MM MM 0\n"
        )
        data = parse_ndbc(raw, now)["measurements"]
        self.assertEqual(data["wind_kts"]["value"], 0)
        self.assertEqual(data["wind_dir_deg"]["value"], 0)
        self.assertEqual(data["water_temp_c"]["value"], 0)

    def test_wind_parsing_preserves_missing_fields_and_units(self):
        self.assertIsNone(speed(None))
        self.assertIsNone(direction("VRB"))
        self.assertIsNone(direction(None))
        self.assertAlmostEqual(speed("10 to 20 mph"), 13.03464)
        self.assertEqual(speed("10 knots"), 10)
        self.assertIsNone(speed("10 unknown"))
        self.assertEqual(direction("NNE"), 22.5)

    def test_nws_does_not_invent_gusts(self):
        now = utcnow()
        data = {
            "properties": {
                "periods": [
                    {
                        "startTime": stamp(now),
                        "endTime": stamp(now + timedelta(hours=1)),
                        "windSpeed": "15 mph",
                        "windDirection": "E",
                    }
                ]
            }
        }
        self.assertIsNone(parse_nws(data)[0]["gust_kts"])

    def test_nws_rejects_non_hourly_fallback(self):
        now = utcnow()
        data = {
            "properties": {
                "periods": [
                    {
                        "startTime": stamp(now),
                        "endTime": stamp(now + timedelta(hours=12)),
                        "windSpeed": "15 mph",
                        "windDirection": "E",
                    }
                ]
            }
        }
        with self.assertRaises(ValueError):
            parse_nws(data)


class CacheTests(Base):
    def fetch(self, method, respond):
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                return await getattr(WeatherStore(), method)(client, self.spot)

        return asyncio.run(run())

    def test_gfs_is_the_primary_wind_forecast(self):
        now = utcnow().replace(minute=0, second=0, microsecond=0)

        def respond(request):
            self.assertEqual(request.url.host, "api.open-meteo.com")
            self.assertEqual(request.url.params["models"], "gfs_global")
            self.assertEqual(request.url.params["forecast_days"], "7")
            return httpx.Response(
                200,
                json={
                    "latitude": self.spot.lat,
                    "longitude": self.spot.lng,
                    "hourly": {
                        "time": [stamp(now)],
                        "wind_speed_10m": [16],
                        "wind_direction_10m": [45],
                        "wind_gusts_10m": [22],
                    },
                },
            )

        result = self.fetch("fetch_wind", respond)
        self.assertEqual(result["source"], "GFS (Open-Meteo)")
        self.assertFalse(result["backup"])
        self.assertEqual(result["rows"][0]["wind_kts"], 16)

    def test_wind_blends_the_surrounding_grid_points(self):
        def cell(dy, dx, wind, degrees, time="2026-12-23T18:00"):
            return {
                "latitude": 44 + dy * GFS_CELL,
                "longitude": -87 + dx * GFS_CELL,
                "hourly": {
                    "time": [time],
                    "wind_speed_10m": [wind],
                    "wind_direction_10m": [degrees],
                    "wind_gusts_10m": [None],
                },
            }

        # A quarter of the way north from the first cell, and exactly on its longitude.
        cells = [cell(-0.25, 0, 10, 350), cell(0.75, 0, 20, 10), cell(-0.25, 1, 99, 180)]
        row = blend_wind(cells, 44, -87)[0]
        self.assertAlmostEqual(row["wind_kts"], 12.5)
        self.assertAlmostEqual(row["wind_dir_deg"], 355, delta=0.2)
        self.assertIsNone(row["gust_kts"])
        with self.assertRaises(ValueError):
            blend_wind([cell(3, 3, 10, 90)], 44, -87)
        with self.assertRaises(ValueError):
            blend_wind([cells[0], cell(0.75, 0, 20, 10, "2026-12-23T19:00")], 44, -87)

    def test_gfs_failure_uses_labeled_nws_backup(self):
        now = utcnow().replace(minute=0, second=0, microsecond=0)

        def respond(request):
            if request.url.host == "api.open-meteo.com":
                return httpx.Response(503)
            if request.url.path.startswith("/points/"):
                url = "https://api.weather.gov/gridpoints/MKX/95,99/forecast/hourly"
                return httpx.Response(200, json={"properties": {"forecastHourly": url}})
            if request.url.path.endswith("/forecast/hourly"):
                period = {
                    "startTime": stamp(now),
                    "endTime": stamp(now + timedelta(hours=1)),
                    "windSpeed": "20 mph",
                    "windDirection": "E",
                }
                return httpx.Response(200, json={"properties": {"periods": [period]}})
            gust = {
                "uom": "wmoUnit:km_h-1",
                "values": [{"validTime": stamp(now) + "/PT3H", "value": 37.04}],
            }
            return httpx.Response(200, json={"properties": {"windGust": gust}})

        result = self.fetch("fetch_wind", respond)
        self.assertEqual(result["source"], "NWS")
        self.assertTrue(result["backup"])
        self.assertAlmostEqual(result["rows"][0]["wind_kts"], 17.37952)
        self.assertEqual(result["rows"][0]["gust_kts"], 20)

    def test_far_away_marine_grid_is_rejected(self):
        def respond(request):
            if request.url.host == "nomads.ncep.noaa.gov":
                return httpx.Response(503)
            return httpx.Response(200, json={"latitude": 10, "longitude": 20})

        with self.assertRaises(ValueError):
            self.fetch("fetch_waves", respond)

    def test_refresh_workflows_are_bounded(self):
        store = WeatherStore()
        active = 0
        peak = 0

        async def fetch(*args):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.001)
            active -= 1
            return {"rows": []}

        store.fetch_wind = fetch
        store.fetch_conditions = fetch
        store.fetch_waves = fetch
        store.fetch_buoy = fetch
        asyncio.run(store.refresh(self.spots))
        self.assertLessEqual(peak, 4)
        self.assertGreater(peak, 1)

    def test_selects_actual_forecast_interval_not_nearest(self):
        store = WeatherStore()
        now = utcnow().replace(minute=0, second=0, microsecond=0)
        store.records["wind:spot"] = {
            "rows": fixture_rows(now),
            "fetched_at": stamp(now),
            "source": "NWS",
        }
        self.assertEqual(store.forecast("spot", now + timedelta(hours=3))["wind_kts"], 18)
        self.assertIsNone(store.forecast("spot", now - timedelta(hours=1))["wind_kts"])
        self.assertIsNone(store.forecast("spot", now + timedelta(hours=60))["wind_kts"])

    def test_stale_cache_keeps_original_time(self):
        store = WeatherStore()
        now = utcnow()
        old = stamp(now - timedelta(hours=5))
        store.records["wind:spot"] = {"rows": fixture_rows(now), "fetched_at": old, "source": "NWS"}
        result = store.forecast("spot", now)
        self.assertEqual(result["status"], "stale")
        self.assertEqual(result["fetched_at"], old)

    def test_missing_cache_is_unavailable(self):
        result = WeatherStore().forecast("spot", utcnow())
        self.assertIsNone(result["wind_kts"])
        self.assertEqual(result["status"], "unavailable")

    def test_demo_does_not_overwrite_live_cache(self):
        store = WeatherStore()
        store.save("wind:live", {"value": "actual"})
        store.load_demo(self.spots)
        fresh = WeatherStore()
        fresh.load()
        self.assertEqual(fresh.get("wind:live"), {"value": "actual"})
        self.assertIsNone(fresh.get("wind:sheboygan-elbow"))

    def test_refresh_reuses_recent_cache(self):
        store = WeatherStore()
        store.fetch_wind = AsyncMock(return_value={"rows": fixture_rows(), "backup": False})
        store.fetch_conditions = AsyncMock(return_value={"rows": [], "daylight_history": True})
        store.fetch_waves = AsyncMock(return_value={"rows": [], "backup": False})
        store.fetch_buoy = AsyncMock(return_value={"measurements": {}, "history": []})

        async def run():
            await store.refresh(self.spots)
            await store.refresh(self.spots)

        asyncio.run(run())
        self.assertEqual(store.fetch_wind.await_count, 6)
        self.assertEqual(store.fetch_buoy.await_count, len(STATIONS))
        self.assertEqual(
            {call.args[1]["id"] for call in store.fetch_buoy.await_args_list},
            {"45002", "45214", "45210", "45218", "45013", "KWNW3", "SGNW3", "PWAW3"},
        )

    def test_forecasts_saved_from_previous_sources_are_replaced(self):
        store = WeatherStore()
        now = stamp(utcnow())
        for kind in ("wind", "waves"):
            store.records[f"{kind}:{self.spot.id}"] = {
                "rows": [],
                "fetched_at": now,
                "attempted_at": now,
            }
        store.fetch_wind = AsyncMock(return_value={"rows": [], "backup": False})
        store.fetch_waves = AsyncMock(return_value={"rows": [], "backup": False})
        store.fetch_conditions = AsyncMock(return_value={"rows": [], "daylight_history": True})
        store.fetch_buoy = AsyncMock(return_value={})
        for _ in range(2):
            asyncio.run(store.refresh([self.spot]))
            store._guard = None
        store.fetch_wind.assert_awaited_once()
        store.fetch_waves.assert_awaited_once()

    def test_provider_failure_keeps_last_good_readings(self):
        store = WeatherStore()
        old = stamp(utcnow() - timedelta(minutes=30))
        store.save(
            f"wind:{self.spot.id}",
            {"rows": fixture_rows(), "source": "NWS", "fetched_at": old, "attempted_at": old},
        )
        store.fetch_wind = AsyncMock(side_effect=httpx.ConnectError("offline"))
        store.fetch_conditions = AsyncMock(side_effect=httpx.ConnectError("offline"))
        store.fetch_waves = AsyncMock(side_effect=httpx.ConnectError("offline"))
        store.fetch_buoy = AsyncMock(side_effect=httpx.ConnectError("offline"))
        asyncio.run(store.refresh([self.spot]))
        result = store.forecast(self.spot.id, utcnow())
        self.assertEqual(result["status"], "stale")
        self.assertIsNotNone(result["wind_kts"])
        self.assertEqual(result["fetched_at"], old)

    def test_observation_freshness_is_independent_of_forecast_selection(self):
        store = WeatherStore()
        old = stamp(utcnow() - timedelta(hours=3))
        store.records["buoy:45002"] = {
            "measurements": {
                "wind_kts": {"value": 20, "time": stamp(utcnow())},
                "wave_height_m": {"value": 1, "time": old},
            }
        }
        station = store.stations()[0]
        self.assertEqual(station["status"], "fresh")
        self.assertEqual(station["measurements"]["wave_height_m"]["status"], "stale")
        self.assertEqual(station["measurements"]["wave_height_m"]["time"], old)

    def test_seasonal_buoys_rest_only_in_the_cold_months_after_a_real_gap(self):
        buoy, shore = {"returns": "in May"}, {}
        december = datetime(2026, 12, 24, tzinfo=timezone.utc)
        july = datetime(2026, 7, 10, tzinfo=timezone.utc)
        for station, now, days, expected in (
            (buoy, december, 40, "winter"),
            (buoy, december, 2, None),
            (buoy, july, 40, None),
            (buoy, december, 370, "missing"),
            (shore, december, 40, None),
        ):
            with self.subTest(now=now, days=days):
                seen = stamp(now - timedelta(days=days))
                self.assertEqual(buoy_rest(station, seen, now), expected)
        self.assertIsNone(buoy_rest(buoy, None, december))

    def test_removed_buoy_file_is_not_an_outage_and_keeps_the_last_reading(self):
        store = WeatherStore()
        seen = "2026-11-11T22:30:00+00:00"
        store.records["buoy:45002"] = {"measurements": {}, "last_seen": seen}
        by_id = {station["id"]: station for station in STATIONS}

        async def fetch(station_id):
            transport = httpx.MockTransport(lambda request: httpx.Response(404, request=request))
            async with httpx.AsyncClient(transport=transport) as client:
                return await store.fetch_buoy(client, by_id[station_id])

        self.assertEqual(asyncio.run(fetch("45002"))["last_seen"], seen)
        with self.assertRaises(httpx.HTTPStatusError):
            asyncio.run(fetch("SGNW3"))

    def test_last_seen_reaches_past_the_readings_window(self):
        raw = (
            "#YY MM DD hh mm WDIR WSPD GST WVHT DPD MWD WTMP\n"
            "2026 11 12 00 00 MM MM MM MM MM MM MM\n"
            "2026 11 11 22 30 40 4.0 7.0 MM MM MM 10.5\n"
        )
        data = parse_ndbc(raw, now=datetime(2026, 12, 24, tzinfo=timezone.utc))
        self.assertEqual(data["last_seen"], "2026-11-11T22:30:00+00:00")
        self.assertEqual(data["history"], [])
        self.assertIsNone(data["measurements"]["wind_kts"])

    def test_wave_only_station_status_uses_observations_and_their_age(self):
        for hours, expected in ((0, "fresh"), (3, "stale")):
            with self.subTest(hours=hours):
                store = WeatherStore()
                observed = stamp(utcnow() - timedelta(hours=hours))
                store.records["buoy:45214"] = {
                    "measurements": {
                        "wind_kts": None,
                        "wave_height_m": {"value": 0, "time": observed},
                    }
                }
                station = next(s for s in store.stations() if s["id"] == "45214")
                self.assertEqual(station["status"], expected)
                self.assertEqual(station["measurements"]["wave_height_m"]["status"], expected)
                self.assertEqual(station["measurements"]["wave_height_m"]["time"], observed)
                self.assertIsNone(station["measurements"]["wind_kts"])

    def test_fresh_wave_does_not_make_old_wind_fresh(self):
        store = WeatherStore()
        store.records["buoy:45002"] = {
            "measurements": {
                "wind_kts": {"value": 20, "time": stamp(utcnow() - timedelta(hours=3))},
                "wave_height_m": {"value": 1.6, "time": stamp(utcnow())},
            }
        }
        station = store.stations()[0]
        self.assertEqual(station["status"], "fresh")
        self.assertEqual(station["measurements"]["wind_kts"]["status"], "stale")


class RouteTests(Base):
    def setUp(self):
        super().setUp()
        self.client = TestClient(app)

    def test_default_spot_order_and_manitowoc_rename(self):
        with engine.begin() as db:
            db.execute(
                text(
                    "UPDATE spots SET name='Manitowoc — South Pier' WHERE id='manitowoc-south-pier'"
                )
            )
        seed_spots_if_empty()
        expected = [
            "north-pier-two-rivers",
            "sheboygan-elbow",
            "sheboygan-blue-harbor",
            "port-washington",
            "manitowoc-south-pier",
            "kewaunee",
        ]
        spots = get_all_spots()
        self.assertEqual([spot.id for spot in spots], expected)
        self.assertEqual(spots[4].name, "Manitowoc - Yacht Club")
        page = self.client.get("/").text
        positions = [page.index(f'data-spot-id="{spot_id}"') for spot_id in expected]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn('class="spot-number"', page)
        self.assertIn('value="default">Default order', page)

    def test_restart_seed_preserves_edited_notes(self):
        with engine.begin() as db:
            db.execute(
                text(
                    "UPDATE spots SET notes='Good cleanup',notes_edited_by='Zach',notes_edited_at='2026-09-20T12:00:00+00:00' WHERE id='sheboygan-elbow'"
                )
            )
        seed_spots_if_empty()
        spot = next(s for s in get_all_spots() if s.id == self.spot.id)
        self.assertEqual(spot.notes, "Good cleanup")
        self.assertEqual(spot.notes_edited_by, "Zach")

    def test_pages_render_without_weather_or_external_requests(self):
        with patch(
            "httpx.AsyncClient.get", side_effect=AssertionError("Page requested external data")
        ):
            for path in (
                "/",
                "/?h=6",
                "/buoys",
                "/crew",
                "/about",
                "/api/status",
                *[f"/spots/{s.id}" for s in self.spots],
            ):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, path)
        self.assertIn("Forecast unavailable", self.client.get("/").text)

    def test_about_is_personal_and_keeps_required_credits(self):
        page = self.client.get("/about").text
        for credit in ("https://open-meteo.com/", "licenses/by/4.0", "openstreetmap.org/copyright"):
            self.assertIn(credit, page)
        self.assertNotIn("scoring", page)
        for photo in ("about-lighthouse.jpg", "about-crew.jpg"):
            self.assertIn(photo, page)
            self.assertEqual(self.client.get(f"/static/{photo}").status_code, 200)

    def test_demo_pages_are_explicit(self):
        weather.load_demo(self.spots)
        for path in ("/", "/buoys", f"/spots/{self.spot.id}"):
            self.assertIn("DEMO MODE", self.client.get(path).text)

    def test_offshore_cards_show_waves_on_home_and_buoy_pages(self):
        observed = stamp(utcnow())
        for station_id in ("45002", "45214", "45210"):
            weather.records[f"buoy:{station_id}"] = {
                "measurements": {
                    "wave_height_m": {"value": 1.6, "time": observed},
                    "wind_kts": None,
                },
                "history": [{"time": observed, "wave_height_m": 1.6}],
            }
        for path in ("/", "/buoys"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                for station_id in ("45002", "45214", "45210"):
                    card = response.text.split(f'id="station-{station_id}"', 1)[1].split(
                        "</article>", 1
                    )[0]
                    self.assertIn("Wave height", card)
                    self.assertIn("5.2<small>ft</small>", card)
                    self.assertIn('class="status fresh">Reporting', card)
                    self.assertIn("Wind not reported", card)
                    self.assertNotIn("No recent wind", card)
                    if path == "/buoys":
                        self.assertIn("Waves (ft)", card)
                        self.assertIn("<td>5.2</td>", card)
                self.assertNotIn("45007", response.text)
        self.assertIn("<strong>05</strong> lake buoys", self.client.get("/").text)

    def test_page_code_is_linked_by_version_so_browsers_cannot_reuse_old_files(self):
        for path in ("/", "/buoys", "/crew", "/about", f"/spots/{self.spot.id}"):
            page = self.client.get(path).text
            links = re.findall(r'"(/static/[^"]+\.(?:js|css|json)[^"]*)"', page)
            self.assertTrue(links)
            for link in links:
                self.assertRegex(link, r"\?v=[0-9a-f]+$")
                self.assertEqual(self.client.get(link).status_code, 200, link)

    def test_wintering_buoys_say_so_and_shore_stations_fill_in(self):
        winter = datetime(2026, 12, 24, 4, tzinfo=timezone.utc)
        observed = stamp(winter)
        for station_id, seen in (("45002", "2026-11-11"), ("45210", "2026-11-15")):
            weather.records[f"buoy:{station_id}"] = {
                "measurements": {},
                "last_seen": f"{seen}T18:00:00+00:00",
            }
        for station_id in ("45214", "KWNW3", "SGNW3"):
            weather.records[f"buoy:{station_id}"] = {
                "measurements": {"wind_kts": {"value": 12, "time": observed}},
                "last_seen": observed,
            }
        with (
            patch("app.services.weather.utcnow", return_value=winter),
            patch("app.routers.ui.utcnow", return_value=winter),
        ):
            home = self.client.get("/").text
            buoys = self.client.get("/buoys").text
        self.assertIn("Out for the winter: North Michigan and Rawley Point East.", home)
        for station_id in ("45214", "KWNW3", "SGNW3"):
            self.assertIn(f'id="station-{station_id}"', home)
        for station_id in ("45002", "45210", "45218"):
            self.assertNotIn(f'id="station-{station_id}"', home)
        card = buoys.split('id="station-45002"', 1)[1].split("</article>", 1)[0]
        self.assertIn("Out for the winter", card)
        self.assertIn("Last reading Nov 11 · Usually back in May", card)
        self.assertNotIn("Not reported", card)
        missing = buoys.split('id="station-45218"', 1)[1].split("</article>", 1)[0]
        self.assertIn("Last reading Dec 18, 2025", missing)
        self.assertNotIn("winter", missing)
        self.assertLess(buoys.index("station-45214"), buoys.index("station-45002"))

    def test_saved_notes_never_reach_the_page_as_markup(self):
        with patch.dict(os.environ, {"NOTES_ADMIN_PASSWORD": "test-password"}):
            response = self.client.post(
                "/spot-notes",
                data={
                    "spot_id": self.spot.id,
                    "notes": '<img src=x onerror="alert(1)">',
                    "editor_name": "<script>bad</script>",
                    "password": "test-password",
                },
            )
        self.assertEqual(response.status_code, 200)
        saved = next(s for s in get_all_spots() if s.id == self.spot.id)
        self.assertIn("<img", saved.notes)
        self.assertNotIn("<img src=x", response.text)
        self.assertNotIn("<script>bad</script>", response.text)

    def test_note_password_failure_does_not_write(self):
        original = self.spot.notes
        with patch.dict(os.environ, {"NOTES_ADMIN_PASSWORD": "right"}):
            self.client.post(
                "/spot-notes",
                data={
                    "spot_id": self.spot.id,
                    "notes": "changed",
                    "editor_name": "test",
                    "password": "wrong",
                },
            )
        self.assertEqual(next(s for s in get_all_spots() if s.id == self.spot.id).notes, original)

    def test_checkin_token_is_fragment_only_and_delete_is_post(self):
        response = self.client.post(
            "/checkins",
            data={
                "user_id": "Surfer",
                "spot_id": self.spot.id,
                "arrive_start": "10:00",
                "arrive_end": "12:00",
                "note": "Longboard",
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        url = urlsplit(response.headers["location"])
        self.assertEqual(url.query, "")
        values = parse_qs(url.fragment)
        ident, token = values["checkin_id"][0], values["token"][0]
        self.assertNotIn(token, self.client.get("/crew").text)
        self.assertEqual(self.client.get("/checkins/delete").status_code, 405)
        self.client.post("/checkins/delete", data={"id": ident, "token": "wrong"})
        self.assertIn("Surfer", self.client.get("/crew").text)
        self.client.post("/checkins/delete", data={"id": ident, "token": token})
        self.assertNotIn("Surfer", self.client.get("/crew").text)

    def test_bad_checkin_input_is_rejected(self):
        for data in (
            {"spot_id": "missing"},
            {"arrive_end": "08:00"},
            {"arrive_start": "nonsense"},
            {"user_id": " "},
        ):
            response = self.client.post(
                "/checkins",
                data={
                    "user_id": "Surfer",
                    "spot_id": self.spot.id,
                    "arrive_start": "10:00",
                    "arrive_end": "12:00",
                    **data,
                },
            )
            self.assertIn(response.status_code, (404, 422))

    def test_old_checkins_hidden_at_local_day_boundary(self):
        with engine.begin() as db:
            db.execute(
                text(
                    "INSERT INTO checkins (user_id,spot_id,created_at) VALUES ('Yesterday',:spot,'2020-01-01 00:00:00')"
                ),
                {"spot": self.spot.id},
            )
        self.assertNotIn("Yesterday", self.client.get("/crew").text)

    def test_invalid_hour_falls_back_without_crashing(self):
        for h in ("bad", "-1", "999999"):
            self.assertEqual(self.client.get("/?h=" + h).status_code, 200)

    def test_unknown_spot_and_camera_return_404(self):
        self.assertEqual(self.client.get("/spots/missing").status_code, 404)
        self.assertEqual(self.client.get("/camera/missing").status_code, 404)

    def test_camera_uses_one_connection_and_closes_it(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(
                200,
                content=b"test-frame",
                headers={"content-type": "multipart/x-mixed-replace; boundary=frame"},
            )

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with patch("app.routers.ui.httpx.AsyncClient", return_value=upstream):
            response = self.client.get("/camera/two-rivers")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"test-frame")
        self.assertEqual(len(requests), 1)
        self.assertTrue(upstream.is_closed)

    def test_camera_upstream_error_is_handled(self):
        upstream = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(503))
        )
        with patch("app.routers.ui.httpx.AsyncClient", return_value=upstream):
            self.assertEqual(self.client.get("/camera/two-rivers").status_code, 503)
        self.assertTrue(upstream.is_closed)


if __name__ == "__main__":
    unittest.main()
