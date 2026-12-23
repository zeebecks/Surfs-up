"""Five local days in three-hour rows, built only from cached forecasts."""

import re
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient
from test_app import Base

from app.main import app
from app.routers.ui import daily_forecast, localtime
from app.services.weather import stamp, weather


class DailyForecastTests(Base):
    start = datetime(2026, 12, 23, 19, tzinfo=timezone.utc)  # Wednesday, 1 PM CST.

    def seed(self, start=None, hours=144, **wave_changes):
        start = start or self.start

        def rows(values):
            return [
                {
                    "time": stamp(start + timedelta(hours=i)),
                    "end": stamp(start + timedelta(hours=i + 1)),
                    **values(i),
                }
                for i in range(hours)
            ]

        weather.records[f"wind:{self.spot.id}"] = {
            "rows": rows(lambda i: {"wind_kts": 10, "gust_kts": 20 + i % 5, "wind_dir_deg": 180}),
            "fetched_at": stamp(start),
            "source": "GFS (Open-Meteo)",
            "backup": False,
        }
        weather.records[f"waves:{self.spot.id}"] = {
            "rows": rows(lambda i: {"wave_height_m": 2, "wave_period_s": 8, "wave_dir_deg": 150}),
            "fetched_at": stamp(start),
            "source": "NOAA Great Lakes",
            "backup": False,
            **wave_changes,
        }

    def page(self):
        with (
            patch("app.routers.ui.utcnow", return_value=self.start),
            patch("app.services.weather.utcnow", return_value=self.start),
            patch("httpx.AsyncClient.get", side_effect=AssertionError("External request")),
        ):
            return TestClient(app).get(f"/spots/{self.spot.id}").text

    def labels(self, day):
        return [localtime(row["label_at"], "%-I %p") for row in day["rows"]]

    def test_five_days_start_at_the_current_block(self):
        self.seed()
        days = daily_forecast(self.spot, self.start)["days"]
        self.assertEqual(
            [localtime(day["at"], "%a %-d") for day in days],
            ["Wed 23", "Thu 24", "Fri 25", "Sat 26", "Sun 27"],
        )
        self.assertEqual(self.labels(days[0]), ["12 PM", "3 PM", "6 PM", "9 PM"])
        # The block in progress shows the current hour, not one already past.
        self.assertEqual(days[0]["rows"][0]["at"], stamp(self.start))
        for day in days[1:]:
            self.assertEqual(
                self.labels(day),
                ["12 AM", "3 AM", "6 AM", "9 AM", "12 PM", "3 PM", "6 PM", "9 PM"],
            )
        self.assertIsNotNone(days[4]["rows"][-1]["wind"])
        self.assertEqual(days[1]["wind_range"], (10, 10))

    def test_gust_is_the_highest_in_the_block(self):
        self.seed()
        rows = daily_forecast(self.spot, self.start)["days"][0]["rows"]
        # The current block has two hours left (20, 21); the next covers 22, 23, 24.
        self.assertEqual([row["gust"] for row in rows[:2]], [21, 24])

    def test_clock_changes_keep_local_row_times(self):
        for start in (
            datetime(2027, 3, 13, 6, tzinfo=timezone.utc),
            datetime(2026, 10, 31, 5, tzinfo=timezone.utc),
        ):
            with self.subTest(start=start):
                self.seed(start)
                days = daily_forecast(self.spot, start)["days"]
                for day in days:
                    self.assertEqual(self.labels(day)[:3], ["12 AM", "3 AM", "6 AM"])
                    self.assertEqual(len(day["rows"]), 8)

    def test_only_rows_the_slider_can_reach_are_links(self):
        self.seed()
        outlook = daily_forecast(self.spot, self.start, 6)
        rows = [row for day in outlook["days"] for row in day["rows"]]
        self.assertEqual([row["hour"] for row in rows[:3]], [0, 2, 5])
        self.assertEqual([row["hour"] for row in rows if row["selected"]], [5])
        reachable = [row["hour"] for row in rows if row["hour"] is not None]
        self.assertLessEqual(max(reachable), 48)
        page = self.page()
        self.assertEqual(page.count("data-outlook-hour="), len(reachable))
        self.assertEqual(len(re.findall(r'<a class="outlook-time"', page)), len(reachable))
        self.assertEqual(len(re.findall(r'<span class="outlook-time"', page)), 36 - len(reachable))

    def test_missing_values_are_not_shown_as_calm(self):
        self.seed(hours=2)
        rows = daily_forecast(self.spot, self.start)["days"][1]["rows"]
        self.assertTrue(all(row["wind"] is None and row["wave_ft"] is None for row in rows))
        self.assertIn("<strong>—</strong>", self.page())

    def test_backup_and_stale_sources_are_labeled(self):
        self.seed()
        page = self.page()
        self.assertIn("Wind: GFS (Open-Meteo)", page)
        self.assertNotIn("(backup)", page)
        self.assertNotIn("outlook-notice", page)
        self.seed(
            source="ECMWF (Open-Meteo)",
            backup=True,
            fetched_at=stamp(self.start - timedelta(hours=5)),
        )
        page = self.page()
        self.assertIn("Waves: ECMWF (Open-Meteo) (backup)", page)
        self.assertIn("outlook-notice", page)

    def test_page_ends_with_the_forecast(self):
        self.seed()
        page = self.page()
        for section in ("EXPERIMENTAL MODEL", "LOCAL KNOWLEDGE", "station-grid", "crew-callout"):
            self.assertNotIn(section, page)
