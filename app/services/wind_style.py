"""A fixed wind speed scale shared by forecasts and their legend.

The colors are CSS variables; theme.css defines them for each theme.
"""

import math

# Keep thresholds fixed across locations and hours so the colors remain comparable.
WIND_LEGEND = (
    {
        "band": "lavender",
        "class_name": "wind-band-lavender",
        "min_kts": 0,
        "max_kts": 5,
        "label": "0–4 kt",
        "color": "var(--wind-lavender)",
        "tint": "var(--wind-lavender-tint)",
    },
    {
        "band": "light-blue",
        "class_name": "wind-band-light-blue",
        "min_kts": 5,
        "max_kts": 10,
        "label": "5–9 kt",
        "color": "var(--wind-light-blue)",
        "tint": "var(--wind-light-blue-tint)",
    },
    {
        "band": "blue",
        "class_name": "wind-band-blue",
        "min_kts": 10,
        "max_kts": 15,
        "label": "10–14 kt",
        "color": "var(--wind-blue)",
        "tint": "var(--wind-blue-tint)",
    },
    {
        "band": "teal",
        "class_name": "wind-band-teal",
        "min_kts": 15,
        "max_kts": 20,
        "label": "15–19 kt",
        "color": "var(--wind-teal)",
        "tint": "var(--wind-teal-tint)",
    },
    {
        "band": "green",
        "class_name": "wind-band-green",
        "min_kts": 20,
        "max_kts": 25,
        "label": "20–24 kt",
        "color": "var(--wind-green)",
        "tint": "var(--wind-green-tint)",
    },
    {
        "band": "yellow",
        "class_name": "wind-band-yellow",
        "min_kts": 25,
        "max_kts": 30,
        "label": "25–29 kt",
        "color": "var(--wind-yellow)",
        "tint": "var(--wind-yellow-tint)",
    },
    {
        "band": "orange",
        "class_name": "wind-band-orange",
        "min_kts": 30,
        "max_kts": 35,
        "label": "30–34 kt",
        "color": "var(--wind-orange)",
        "tint": "var(--wind-orange-tint)",
    },
    {
        "band": "coral",
        "class_name": "wind-band-coral",
        "min_kts": 35,
        "max_kts": None,
        "label": "35+ kt",
        "color": "var(--wind-coral)",
        "tint": "var(--wind-coral-tint)",
    },
)


def wind_track(colors):
    """CSS gradient giving each hour its wind color along the slider's track."""
    last = len(colors) - 1
    stops = [
        # The thumb's center stops 12px short of each end of the track.
        f"{color} calc(12px + (100% - 24px) * {hour / last:.4f})"
        for hour, color in enumerate(colors)
        # Inside a run of one color only its two ends matter.
        if hour in (0, last) or not colors[hour - 1] == color == colors[hour + 1]
    ]
    return f"linear-gradient(to right,{','.join(stops)})"


def wind_style(value):
    """Return presentation metadata; missing values never masquerade as calm wind."""
    unknown = {
        "band": "unknown",
        "class_name": "wind-band-unknown",
        "color": "var(--wind-unknown)",
        "tint": "var(--wind-unknown-tint)",
        "height": 0,
        "label": "Wind unavailable",
        "available": False,
    }
    if value is None or isinstance(value, bool):
        return unknown
    try:
        knots = float(value)
    except (TypeError, ValueError, OverflowError):
        return unknown
    if not math.isfinite(knots) or knots < 0:
        return unknown

    band = next(b for b in WIND_LEGEND if b["max_kts"] is None or knots < b["max_kts"])
    return {
        **band,
        "height": min(knots / 40 * 100, 100),
        "available": True,
    }
