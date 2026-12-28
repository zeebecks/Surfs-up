"""Wind color thresholds and missing-data presentation."""

import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from test_app import Base

from app.main import app
from app.services.weather import stamp, weather
from app.services.wind_style import WIND_LEGEND, wind_style, wind_track

STATIC = Path("app/static")


def theme_colors():
    """The variables theme.css defines for each theme."""
    css = (STATIC / "theme.css").read_text()
    dark, light = re.findall(r"^:root[^{]*\{(.*?)^\}", css, re.M | re.S)
    return {
        name: dict(re.findall(r"(--[\w-]+):([^;\n]+)", block))
        for name, block in (("dark", dark), ("light", light))
    }


class WindStyleTests(unittest.TestCase):
    def test_thresholds_use_fixed_bands(self):
        for index, band in enumerate(WIND_LEGEND):
            with self.subTest(band=band["band"]):
                style = wind_style(band["min_kts"])
                self.assertEqual(style["band"], band["band"])
                self.assertEqual(style["color"], band["color"])
                self.assertTrue(style["available"])
                if index:
                    below = wind_style(band["min_kts"] - 0.01)
                    self.assertEqual(below["band"], WIND_LEGEND[index - 1]["band"])

    def test_calm_is_distinct_from_missing(self):
        calm, missing = wind_style(0), wind_style(None)
        self.assertTrue(calm["available"])
        self.assertEqual(calm["band"], "lavender")
        self.assertEqual(calm["height"], 0)
        self.assertFalse(missing["available"])
        self.assertEqual(missing["band"], "unknown")
        self.assertEqual(missing["height"], 0)

    def test_invalid_values_have_no_color_band_or_bar(self):
        for value in [-1, -0.01, float("nan"), float("inf"), True, False, "bad", {}]:
            with self.subTest(value=value):
                style = wind_style(value)
                self.assertFalse(style["available"])
                self.assertEqual(style["band"], "unknown")
                self.assertEqual(style["height"], 0)

    def test_bar_height_preserves_proportions_and_caps_at_40_knots(self):
        for value, expected in [(0, 0), (10, 25), (20, 50), (40, 100), (75, 100)]:
            with self.subTest(knots=value):
                self.assertEqual(wind_style(value)["height"], expected)
        self.assertEqual(wind_style(75)["band"], "coral")

    def test_wind_text_has_accessible_contrast_on_its_tint(self):
        def luminance(hex_color):
            channels = [int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
            linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
            return sum(c * weight for c, weight in zip(linear, (0.2126, 0.7152, 0.0722)))

        for theme, colors in theme_colors().items():
            for band in (*WIND_LEGEND, wind_style(None)):
                with self.subTest(theme=theme, band=band["band"]):
                    color, tint = (colors[band[key][4:-1]] for key in ("color", "tint"))
                    darker, lighter = sorted((luminance(color), luminance(tint)))
                    self.assertGreaterEqual((lighter + 0.05) / (darker + 0.05), 4.5)

    def test_both_themes_define_every_color_the_stylesheets_use(self):
        themes = theme_colors()
        self.assertEqual(themes["dark"].keys(), themes["light"].keys())
        sheets = "".join(path.read_text() for path in STATIC.glob("*.css"))
        scripts_and_pages = "".join(
            path.read_text()
            for path in (*STATIC.glob("*.js"), *Path("app/templates").glob("*.html"))
        )
        defined = set(re.findall(r"(--[\w-]+)[\"']?\s*[:,]", sheets + scripts_and_pages))
        self.assertEqual(set(re.findall(r"var\((--[\w-]+)", sheets)) - defined, set())

    def test_slider_track_places_each_color_at_its_hour(self):
        track = wind_track(["#a", "#a", "#a", "#b", "#c"])
        for color, position in [("#a", "0.0000"), ("#a", "0.5000"), ("#b", "0.7500")]:
            self.assertIn(f"{color} calc(12px + (100% - 24px) * {position})", track)
        self.assertNotIn("0.2500", track)


class WindRenderTests(Base):
    def test_hourly_colors_match_displayed_rounded_values_and_preserve_missing(self):
        start = datetime(2026, 7, 10, 5, tzinfo=timezone.utc)  # Midnight in Wisconsin.
        # One three-hour block per sample.
        samples = [
            sample
            for sample in [(14.8, 19.6), (19.6, 14.8), (0, 0), (None, None)]
            for _ in range(3)
        ]
        weather.records[f"wind:{self.spot.id}"] = {
            "fetched_at": stamp(start),
            "source": "NWS",
            "rows": [
                {
                    "time": stamp(start + timedelta(hours=i)),
                    "end": stamp(start + timedelta(hours=i + 1)),
                    "wind_kts": wind,
                    "gust_kts": gust,
                    "wind_dir_deg": 180,
                }
                for i, (wind, gust) in enumerate(samples)
            ],
        }
        with (
            patch("app.routers.ui.utcnow", return_value=start),
            patch("httpx.AsyncClient.get", side_effect=AssertionError("External request")),
        ):
            response = TestClient(app).get(f"/spots/{self.spot.id}?h=0")
        self.assertEqual(response.status_code, 200)
        cells = re.findall(
            r'<td class="(wind-cell|gust-cell) ([^"]*)" style="([^"]*)">'
            r"<span[^>]*>([^<]*)</span>",
            response.text,
        )
        for row, expected in [
            ("wind-cell", [("15", "teal"), ("20", "green"), ("0", "lavender"), ("—", "unknown")]),
            ("gust-cell", [("20", "green"), ("15", "teal"), ("0", "lavender"), ("—", "unknown")]),
        ]:
            actual = [
                (classes, style, value) for kind, classes, style, value in cells if kind == row
            ]
            self.assertEqual(len(actual), 40)
            for (classes, style, value), (displayed, band) in zip(actual, expected):
                with self.subTest(row=row, value=displayed):
                    self.assertEqual(value, displayed)
                    self.assertIn("wind-band-" + band, classes.split())
                    color = wind_style(None if displayed == "—" else int(displayed))["color"]
                    self.assertIn("--wind-color:" + color, style)
