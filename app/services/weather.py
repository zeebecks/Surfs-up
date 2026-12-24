"""Small, persistent provider cache. Network I/O never runs in a page request."""

import asyncio
import json
import logging
import math
import os
import re
from datetime import datetime, timedelta, timezone
from threading import RLock
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import text

from . import lake_waves
from .spot_repo import get_all_spots
from .util import get_session

log = logging.getLogger(__name__)
UTC = timezone.utc
REFRESH_SECONDS = 600
FORECAST_DAYS = 7  # UTC days; always covers the five local days on spot pages.
FORECAST_MAX_AGE = timedelta(hours=3)
OBS_MAX_AGE = timedelta(hours=2)
LOCAL_TIME = ZoneInfo("America/Chicago")
LAKE_RUN_MAX_AGE = timedelta(hours=14)  # Runs are six hours apart; tolerates a missed one.
BUOY_WINTER = {10, 11, 12, 1, 2, 3, 4, 5}  # Months when seasonal buoys come ashore.
BUOY_QUIET = timedelta(days=3)  # Shorter gaps are outages, not the end of a season.
BUOY_SEASON = timedelta(days=240)  # Silent for longer than this means it missed a season.
GFS_CELL = 0.1171875  # Degrees between points on the 13 km GFS grid.

STATIONS = [
    dict(
        id="45002",
        name="North Michigan",
        kind="Offshore buoy",
        lat=45.344,
        lng=-86.411,
        context="Northern basin · watch northerly wind building down the lake",
        scope="basin",
        returns="in May",
    ),
    dict(
        id="45214",
        name="South Michigan Spotter",
        kind="Offshore buoy",
        lat=42.674,
        lng=-87.026,
        context="Southern basin · measured waves and water temperature",
        scope="basin",
    ),
    dict(
        id="45210",
        name="Rawley Point East",
        kind="Offshore buoy",
        lat=44.055,
        lng=-87.050,
        context="Off Rawley Point · measured waves east of the Two Rivers area",
        scope="basin",
        returns="in May",
    ),
    dict(
        id="45218",
        name="Off Sheboygan",
        kind="Nearshore buoy",
        lat=43.731,
        lng=-87.624,
        context="About 4 miles off the Elbow · waves, wind, and water temperature",
        scope="basin",
        returns="in May or June",
        # NOAA removes a station's live file after about 45 silent days.
        last_known="2025-12-18T18:20:00+00:00",
    ),
    dict(
        id="45013",
        name="Atwater Park, Milwaukee",
        kind="Nearshore buoy",
        lat=43.098,
        lng=-87.850,
        context="South of Port Washington · waves, wind, and water temperature",
        scope="basin",
        returns="in April",
        home=False,
    ),
    dict(
        id="KWNW3",
        name="Kewaunee",
        kind="Coastal wind station",
        lat=44.465,
        lng=-87.496,
        context="Local wind context for Kewaunee; not a breaking-wave measurement",
        scope="local",
    ),
    dict(
        id="SGNW3",
        name="Sheboygan",
        kind="Coastal wind station",
        lat=43.749,
        lng=-87.693,
        context="Local wind context for Sheboygan; not a breaking-wave measurement",
        scope="local",
    ),
    dict(
        id="PWAW3",
        name="Port Washington",
        kind="Coastal wind station",
        lat=43.388,
        lng=-87.867,
        context="Local wind context for Port Washington; wind readings are useful on their own",
        scope="local",
    ),
]
for station in STATIONS:
    station["url"] = f"https://www.ndbc.noaa.gov/station_page.php?station={station['id']}"


def utcnow():
    return datetime.now(UTC)


def stamp(value):
    return value.isoformat()


def parse_time(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return result.replace(tzinfo=UTC) if result.tzinfo is None else result.astimezone(UTC)


def number(value, minimum=None, maximum=None):
    try:
        result = float(value)
        if (
            not math.isfinite(result)
            or (minimum is not None and result < minimum)
            or (maximum is not None and result > maximum)
        ):
            return None
        return result
    except (ValueError, TypeError):
        return None


def direction(value):
    names = "N NNE NE ENE E ESE SE SSE S SSW SW WSW W WNW NW NNW".split()
    if isinstance(value, str) and value.upper() in names:
        return names.index(value.upper()) * 22.5
    result = number(value, 0, 360)
    return result % 360 if result is not None else None


def speed(value):
    """NWS textual mph or knots; unknown units and missing data stay missing."""
    if not isinstance(value, str):
        return None
    values = [float(v) for v in re.findall(r"\d+(?:\.\d+)?", value)]
    if not values:
        return None
    factor = 0.868976 if "mph" in value else 1 if "kt" in value or "knot" in value else None
    return sum(values) / len(values) * factor if factor is not None else None


def parse_nws(payload):
    rows = []
    for p in payload.get("properties", {}).get("periods", []):
        try:
            start, end = parse_time(p["startTime"]), parse_time(p["endTime"])
        except (KeyError, ValueError, TypeError):
            continue
        if end <= start or end - start > timedelta(hours=2):
            continue
        rows.append(
            dict(
                time=stamp(start),
                end=stamp(end),
                wind_kts=speed(p.get("windSpeed")),
                wind_dir_deg=direction(p.get("windDirection")),
                gust_kts=speed(p.get("windGust")),
            )
        )
    if not any(r["wind_kts"] is not None for r in rows):
        raise ValueError("No usable hourly wind forecast")
    return rows


def nws_intervals(field):
    """Yield usable (start, end, value) entries from one raw NWS grid field."""
    for entry in field.get("values", []):
        try:
            start_text, duration = entry["validTime"].split("/")
            match = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", duration)
            if not match:
                continue
            days, hours, minutes = (int(value or 0) for value in match.groups())
            start = parse_time(start_text)
            end = start + timedelta(days=days, hours=hours, minutes=minutes)
            value = number(entry.get("value"), 0)
        except (AttributeError, KeyError, OverflowError, ValueError, TypeError):
            continue
        if value is not None:
            yield start, end, value


def add_nws_gusts(rows, payload):
    """The hourly summary omits gusts; obtain them from the NWS raw grid."""
    field = payload.get("properties", {}).get("windGust", {})
    factor = {
        "wmoUnit:km_h-1": 1 / 1.852,
        "wmoUnit:m_s-1": 1.943844,
        "wmoUnit:kn": 1,
        "wmoUnit:mi_h-1": 0.868976,
    }.get(field.get("uom"))
    if factor is None:
        return rows
    for start, end, value in nws_intervals(field):
        for row in rows:
            if start <= parse_time(row["time"]) < end:
                row["gust_kts"] = round(value * factor, 3)
    return rows


def parse_openmeteo(payload, marine=False):
    hourly = payload.get("hourly", {})
    rows = []
    fields = (
        {
            "wave_height": "wave_height_m",
            "wave_peak_period": "wave_period_s",
            "wave_direction": "wave_dir_deg",
        }
        if marine
        else {
            "wind_speed_10m": "wind_kts",
            "wind_gusts_10m": "gust_kts",
            "wind_direction_10m": "wind_dir_deg",
        }
    )
    for i, value in enumerate(hourly.get("time", [])):
        start = parse_time(value)
        row = dict(time=stamp(start), end=stamp(start + timedelta(hours=1)))
        for key, target in fields.items():
            values = hourly.get(key, [])
            row[target] = (
                number(values[i], 0, 360 if "direction" in key else None)
                if i < len(values)
                else None
            )
        rows.append(row)
    primary = "wave_height_m" if marine else "wind_kts"
    if not any(r[primary] is not None for r in rows):
        raise ValueError("No usable model values")
    return rows


def blend_wind(cells, lat, lng):
    """Interpolate surrounding GFS grid points to the spot, as point forecasts do."""
    weighted = []
    for cell in cells:
        y, x = number(cell.get("latitude")), number(cell.get("longitude"))
        if y is None or x is None:
            raise ValueError("Missing wind grid location")
        weight = max(0, 1 - abs(y - lat) / GFS_CELL) * max(0, 1 - abs(x - lng) / GFS_CELL)
        if weight:
            weighted.append((weight, parse_openmeteo(cell)))
    if not weighted:
        raise ValueError("Wind grid is too far from this spot")
    rows = []
    for group in zip(*(rows for _, rows in weighted)):
        if len({row["time"] for row in group}) != 1:
            raise ValueError("Wind grid times do not match")
        row = {**group[0]}
        pairs = [(weight, cell) for (weight, _), cell in zip(weighted, group)]
        for field in ("wind_kts", "gust_kts"):
            known = [(w, cell[field]) for w, cell in pairs if cell[field] is not None]
            total = sum(w for w, _ in known)
            row[field] = round(sum(w * v for w, v in known) / total, 3) if known else None
        # Average direction as vectors so 350 and 10 degrees meet at north.
        angles = [
            (w, math.radians(cell["wind_dir_deg"]))
            for w, cell in pairs
            if cell["wind_dir_deg"] is not None
        ]
        east = sum(w * math.sin(angle) for w, angle in angles)
        north = sum(w * math.cos(angle) for w, angle in angles)
        row["wind_dir_deg"] = (
            round(math.degrees(math.atan2(east, north)) % 360, 1) if angles else None
        )
        rows.append(row)
    return rows


def parse_ndbc(raw, now=None):
    """Read independent sensor timestamps; never interpret MM or sentinels as zero."""
    now = now or utcnow()
    lines = raw.splitlines()
    header = next((line.lstrip("#").split() for line in lines if line.startswith("#YY")), None)
    if not header:
        raise ValueError("Missing NDBC header")
    fields = {
        "WDIR": ("wind_dir_deg", 1, 0, 360),
        "WSPD": ("wind_kts", 1.943844, 0, 100),
        "GST": ("gust_kts", 1.943844, 0, 120),
        "WVHT": ("wave_height_m", 1, 0, 30),
        "DPD": ("wave_period_s", 1, 0.1, 40),
        "MWD": ("wave_dir_deg", 1, 0, 360),
        "WTMP": ("water_temp_c", 1, -5, 45),
    }
    rows = []
    last_seen = None
    for line in lines:
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) != len(header):
            continue
        try:
            year, month, day, hour, minute = map(int, parts[:5])
            observed = datetime(year, month, day, hour, minute, tzinfo=UTC)
        except (ValueError, TypeError):
            continue
        if observed > now + timedelta(minutes=5):
            continue
        values = dict(zip(header, parts))
        row = {"time": stamp(observed)}
        for key, (target, factor, low, high) in fields.items():
            v = number(values.get(key), low, high)
            # Legacy numeric missing markers used by NDBC archives.
            if values.get(key) in {"99.0", "99.00", "999", "999.0", "9999"}:
                v = None
            row[target] = round(v * factor, 3) if v is not None else None
        if any(row[target] is not None for target, *_ in fields.values()):
            last_seen = max(last_seen or observed, observed)
        if now - observed <= timedelta(hours=24):
            rows.append(row)
    rows.sort(key=lambda row: row["time"], reverse=True)
    latest = {}
    for target, *_ in fields.values():
        match = next((row for row in rows if row[target] is not None), None)
        latest[target] = {"value": match[target], "time": match["time"]} if match else None
    return {
        "measurements": latest,
        "history": rows[:150],
        "last_seen": stamp(last_seen) if last_seen else None,
    }


def buoy_rest(station, last_seen, now):
    """Say why a seasonal buoy is quiet: ashore for winter, or absent for a whole season."""
    if not station.get("returns") or not last_seen:
        return None
    quiet = now - parse_time(last_seen)
    if quiet > BUOY_SEASON:
        return "missing"
    if quiet > BUOY_QUIET and now.astimezone(LOCAL_TIME).month in BUOY_WINTER:
        return "winter"
    return None


class WeatherStore:
    def __init__(self):
        self.records = {}
        self.lock = RLock()
        self.refreshing = False
        self.ready = False
        self.demo = False
        self._guard = None
        self._lake_lock = asyncio.Lock()
        self._lake_retry = None

    def load(self):
        with get_session() as db:
            records = db.execute(text("SELECT key, payload FROM weather_cache")).all()
        with self.lock:
            for key, payload in records:
                try:
                    self.records[key] = json.loads(payload)
                except (ValueError, TypeError):
                    log.warning("Ignoring malformed cache record %s", key)
            self.ready = bool(self.records)

    def get(self, key):
        with self.lock:
            return json.loads(json.dumps(self.records.get(key)))

    def save(self, key, payload):
        with get_session() as db:
            db.execute(
                text(
                    "INSERT INTO weather_cache (key,payload) VALUES (:key,:payload) ON CONFLICT(key) DO UPDATE SET payload=excluded.payload"
                ),
                {"key": key, "payload": json.dumps(payload)},
            )
            db.commit()
        with self.lock:
            self.records[key] = payload

    async def refresh(self, spots):
        if self._guard is None:
            self._guard = asyncio.Lock()
        if self._guard.locked():
            return
        async with self._guard:
            self.refreshing = True
            semaphore = asyncio.Semaphore(4)
            headers = {
                "User-Agent": os.getenv("NWS_USER_AGENT", "LakeSurf/0.2 (local development)")
            }
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(10, connect=5), headers=headers, follow_redirects=True
            ) as client:

                async def cached(key, fetch):
                    async with semaphore:
                        previous = self.get(key)
                        now = utcnow()
                        retry_after = 60 if previous and previous.get("error") else REFRESH_SECONDS
                        # Refetch records saved before the current sources or format.
                        marker = {
                            "wind": "backup",
                            "waves": "backup",
                            "conditions": "daylight_history",
                        }.get(key.split(":")[0])
                        compatible = previous and (
                            marker is None or marker in previous or previous.get("error")
                        )
                        if (
                            previous
                            and compatible
                            and now - parse_time(previous["attempted_at"])
                            < timedelta(seconds=retry_after)
                        ):
                            return
                        try:
                            payload = await asyncio.wait_for(fetch(client), timeout=40)
                            payload.update(
                                fetched_at=stamp(now), attempted_at=stamp(now), error=None
                            )
                        except (
                            httpx.HTTPError,
                            ValueError,
                            KeyError,
                            TypeError,
                            TimeoutError,
                        ) as error:
                            log.warning(
                                "Weather source %s unavailable: %s", key, type(error).__name__
                            )
                            payload = previous or {"rows": [], "fetched_at": None}
                            payload.update(
                                attempted_at=stamp(now), error="Source temporarily unavailable"
                            )
                        self.save(key, payload)

                jobs = []
                for spot in spots:
                    jobs.extend(
                        [
                            cached(f"wind:{spot.id}", lambda c, s=spot: self.fetch_wind(c, s)),
                            cached(f"waves:{spot.id}", lambda c, s=spot: self.fetch_waves(c, s)),
                            cached(
                                f"conditions:{spot.id}",
                                lambda c, s=spot: self.fetch_conditions(c, s),
                            ),
                        ]
                    )
                for station in STATIONS:
                    jobs.append(
                        cached(f"buoy:{station['id']}", lambda c, s=station: self.fetch_buoy(c, s))
                    )
                try:
                    await asyncio.gather(*jobs)
                finally:
                    self.refreshing = False
                    self.ready = True

    async def fetch_conditions(self, client, spot):
        from .conditions import fetch_conditions

        return await fetch_conditions(client, spot)

    async def nws_url(self, client, spot):
        """Resolve an NWS forecast address, remembering it for a week."""
        key = f"point:{spot.id}"
        point = self.get(key)
        if not point or utcnow() - parse_time(point["fetched_at"]) > timedelta(days=7):
            response = await client.get(
                f"https://api.weather.gov/points/{spot.lat:.4f},{spot.lng:.4f}", timeout=6
            )
            response.raise_for_status()
            url = response.json()["properties"]["forecastHourly"]
            if not url.startswith("https://api.weather.gov/"):
                raise ValueError("Unexpected forecast host")
            point = {"url": url, "fetched_at": stamp(utcnow())}
            self.save(key, point)
        return point["url"]

    async def fetch_wind(self, client, spot):
        try:
            return await self.fetch_gfs_wind(client, spot)
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as error:
            log.warning("GFS wind unavailable for %s: %s", spot.id, type(error).__name__)
            return await self.fetch_nws_wind(client, spot)

    async def fetch_gfs_wind(self, client, spot):
        corners = [(-1, -1), (-1, 1), (1, -1), (1, 1)]
        response = await client.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                # Half a cell each way selects the four grid points around the spot.
                "latitude": ",".join(f"{spot.lat + dy * GFS_CELL / 2:.5f}" for dy, _ in corners),
                "longitude": ",".join(f"{spot.lng + dx * GFS_CELL / 2:.5f}" for _, dx in corners),
                "cell_selection": "nearest",
                "hourly": "wind_speed_10m,wind_direction_10m,wind_gusts_10m",
                # The default blend switches models after two days; stay on one.
                "models": "gfs_global",
                "wind_speed_unit": "kn",
                "timezone": "UTC",
                "forecast_days": FORECAST_DAYS,
            },
        )
        response.raise_for_status()
        cells = response.json()
        return {
            "rows": blend_wind(cells if isinstance(cells, list) else [cells], spot.lat, spot.lng),
            "source": "GFS (Open-Meteo)",
            "source_url": "https://open-meteo.com/en/docs/gfs-api",
            "backup": False,
        }

    async def fetch_nws_wind(self, client, spot):
        url = await self.nws_url(client, spot)
        response = await client.get(url, timeout=6)
        response.raise_for_status()
        rows = parse_nws(response.json())
        if url.endswith("/forecast/hourly"):
            try:
                grid = await client.get(url.removesuffix("/forecast/hourly"), timeout=4)
                grid.raise_for_status()
                add_nws_gusts(rows, grid.json())
            except (httpx.HTTPError, ValueError, TypeError):
                pass  # Gusts are optional; do not discard a valid wind forecast.
        return {"rows": rows, "source": "NWS", "source_url": url, "backup": True}

    async def fetch_waves(self, client, spot):
        try:
            lake = await self.lake_run(client)
            return {
                "rows": lake["spots"][spot.id],
                "source": "NOAA Great Lakes",
                "source_url": lake_waves.SOURCE_URL,
                "run": lake["run"],
                "backup": False,
            }
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as error:
            log.warning("NOAA waves unavailable for %s: %s", spot.id, type(error).__name__)
            return await self.fetch_ecmwf_waves(client, spot)

    async def lake_run(self, client):
        """Share one download of each NOAA wave run between all spots."""
        async with self._lake_lock:
            now = utcnow()
            saved = self.get("lakewaves")
            saved_run = parse_time(saved["run"]) if saved else None
            runs = [
                run for run in lake_waves.recent_runs(now) if saved_run is None or run > saved_run
            ]
            if runs and (self._lake_retry is None or now >= self._lake_retry):
                # A late run should not be requested again for every spot.
                self._lake_retry = now + timedelta(minutes=5)
                points = {spot.id: (spot.lat, spot.lng) for spot in get_all_spots()}
                for run in runs:
                    try:
                        response = await asyncio.wait_for(
                            client.get(
                                lake_waves.URL, params=lake_waves.request_params(run, points)
                            ),
                            timeout=14,
                        )
                        response.raise_for_status()
                        decoded_run, rows = lake_waves.decode(response.content, points)
                        if decoded_run != run:
                            raise ValueError("Unexpected wave model run")
                    except (httpx.HTTPError, TimeoutError, ValueError) as error:
                        log.warning("NOAA wave run %s: %s", stamp(run), type(error).__name__)
                        continue
                    saved, saved_run = {"run": stamp(run), "spots": rows}, run
                    self.save("lakewaves", saved)
                    self._lake_retry = None
                    break
            if saved_run is None or now - saved_run > LAKE_RUN_MAX_AGE:
                raise ValueError("No recent NOAA wave run")
            return saved

    async def fetch_ecmwf_waves(self, client, spot):
        response = await client.get(
            "https://marine-api.open-meteo.com/v1/marine",
            params={
                "latitude": spot.lat,
                "longitude": spot.lng,
                # Peak period is comparable to NOAA's primary wave period.
                "hourly": "wave_height,wave_peak_period,wave_direction",
                "models": "ecmwf_wam",
                "timezone": "UTC",
                "forecast_days": FORECAST_DAYS,
                "cell_selection": "sea",
            },
        )
        response.raise_for_status()
        data = response.json()
        lat, lng = number(data.get("latitude")), number(data.get("longitude"))
        if lat is None or lng is None or abs(lat - spot.lat) > 0.3 or abs(lng - spot.lng) > 0.3:
            raise ValueError("Model cell is too far from this spot")
        return {
            "rows": parse_openmeteo(data, marine=True),
            "source": "ECMWF (Open-Meteo)",
            "source_url": "https://open-meteo.com/en/docs/marine-weather-api",
            "grid": [lat, lng],
            "backup": True,
        }

    async def fetch_buoy(self, client, station):
        response = await client.get(f"https://www.ndbc.noaa.gov/data/realtime2/{station['id']}.txt")
        origin = {"source": "NOAA NDBC", "source_url": station["url"]}
        previous = (self.get(f"buoy:{station['id']}") or {}).get("last_seen")
        if response.status_code == 404 and station.get("returns"):
            # A seasonal buoy's file disappears once it has been ashore for a while.
            return {"measurements": {}, "history": [], "last_seen": previous, **origin}
        response.raise_for_status()
        data = parse_ndbc(response.text)
        return {**data, "last_seen": data["last_seen"] or previous, **origin}

    def forecast(self, spot_id, at):
        result = {
            "wind_kts": None,
            "gust_kts": None,
            "wind_dir_deg": None,
            "wave_height_m": None,
            "wave_period_s": None,
            "wave_dir_deg": None,
            "status": "unavailable",
            "wave_status": "unavailable",
        }
        now = utcnow()
        for kind in ("wind", "waves"):
            # Read-only and called for every hour shown, so skip get()'s defensive copy.
            with self.lock:
                data = self.records.get(f"{kind}:{spot_id}")
            if not data:
                continue
            row = next(
                (
                    row
                    for row in data.get("rows", [])
                    if parse_time(row["time"]) <= at < parse_time(row["end"])
                ),
                None,
            )
            if not row:
                continue
            result.update({k: v for k, v in row.items() if k not in {"time", "end"}})
            recent = (
                data.get("fetched_at") and now - parse_time(data["fetched_at"]) < FORECAST_MAX_AGE
            )
            state = (
                "demo" if self.demo else "fresh" if recent and not data.get("error") else "stale"
            )
            if kind == "wind":
                result.update(
                    status=state,
                    source=data.get("source"),
                    fetched_at=data.get("fetched_at"),
                    source_url=data.get("source_url"),
                    backup=bool(data.get("backup")),
                )
            else:
                result.update(
                    wave_status=state,
                    wave_source=data.get("source"),
                    wave_fetched_at=data.get("fetched_at"),
                    grid=data.get("grid"),
                    wave_backup=bool(data.get("backup")),
                )
        return result

    def stations(self):
        now = utcnow()
        result = []
        for station in STATIONS:
            data = self.get(f"buoy:{station['id']}") or {}
            measurements = data.get("measurements", {})
            for field, reading in measurements.items():
                if reading:
                    reading["status"] = (
                        "demo"
                        if self.demo
                        else "fresh"
                        if now - parse_time(reading["time"]) < OBS_MAX_AGE
                        else "stale"
                    )
            # A wave-only buoy is still reporting. Each sensor keeps its own age.
            statuses = {reading["status"] for reading in measurements.values() if reading}
            status = next(
                (state for state in ("demo", "fresh", "stale") if state in statuses),
                "unavailable",
            )
            last_seen = data.get("last_seen") or station.get("last_known")
            result.append(
                {
                    **station,
                    "last_seen": last_seen,
                    "rest": buoy_rest(station, last_seen, now) if status == "unavailable" else None,
                    "measurements": measurements,
                    "history": data.get("history", []),
                    "status": status,
                    "error": data.get("error"),
                    "fetched_at": data.get("fetched_at"),
                }
            )
        return result

    def load_demo(self, spots):
        """Explicit in-memory fixtures; never persist demo readings into the live cache."""
        now = utcnow().replace(minute=0, second=0, microsecond=0)
        self.demo = True
        for i, spot in enumerate(spots):
            rows, waves = [], []
            for hour in range(24 * FORECAST_DAYS):
                time = now + timedelta(hours=hour)
                rows.append(
                    dict(
                        time=stamp(time),
                        end=stamp(time + timedelta(hours=1)),
                        wind_kts=round(max(2, 16 + i - hour * 0.25), 1),
                        gust_kts=round(max(4, 21 + i - hour * 0.25), 1),
                        wind_dir_deg=45 + (hour // 8) * 22.5,
                    )
                )
                waves.append(
                    dict(
                        time=stamp(time),
                        end=stamp(time + timedelta(hours=1)),
                        wave_height_m=round(max(0.1, 1.1 - hour * 0.018 + i * 0.03), 2),
                        wave_period_s=6,
                        wave_dir_deg=67.5,
                    )
                )
            for kind, data in (("wind", rows), ("waves", waves)):
                self.records[f"{kind}:{spot.id}"] = dict(
                    rows=data, source="Demo fixture", fetched_at=stamp(now), attempted_at=stamp(now)
                )
            local = now.astimezone(LOCAL_TIME)
            days = {}
            for offset in range(FORECAST_DAYS):
                day = local + timedelta(days=offset)
                days[day.date().isoformat()] = {
                    "sunrise": stamp(day.replace(hour=6, minute=45)),
                    "sunset": stamp(day.replace(hour=18, minute=15)),
                }
            self.records[f"conditions:{spot.id}"] = {
                "rows": [
                    {
                        "time": row["time"],
                        "end": row["end"],
                        "temperature_f": 62 + i,
                        "description": "Partly cloudy",
                        "icon": "partly-cloudy",
                    }
                    for row in rows
                ],
                "days": days,
                "source": "Demo fixture",
                "fetched_at": stamp(now),
            }
        for i, station in enumerate(STATIONS):
            history = [
                dict(
                    time=stamp(now - timedelta(minutes=30 * j)),
                    wind_kts=round(18 + i + math.sin(j / 3) * 3, 1),
                    wind_dir_deg=45,
                    gust_kts=24 + i,
                )
                for j in range(24)
            ]
            measurements = {
                key: {"value": value, "time": stamp(now)}
                for key, value in history[0].items()
                if key != "time"
            }
            if station["scope"] == "basin":
                measurements.update(
                    wave_height_m={"value": 1.1, "time": stamp(now)},
                    wave_period_s={"value": 5, "time": stamp(now)},
                    water_temp_c={"value": 17, "time": stamp(now)},
                )
                for row in history:
                    row.update(wave_height_m=1.1, wave_period_s=5, water_temp_c=17)
            if station["id"] in {"45214", "45210"}:
                for field in ("wind_kts", "wind_dir_deg", "gust_kts"):
                    measurements[field] = None
                    for row in history:
                        row[field] = None
            self.records[f"buoy:{station['id']}"] = dict(
                measurements=measurements, history=history, fetched_at=stamp(now)
            )
        self.ready = True


weather = WeatherStore()


async def refresh_loop(spots):
    while True:
        try:
            await weather.refresh(spots)
        except Exception:
            log.exception("Weather refresh failed; serving the previous cache")
        # Successful sources retain their ten-minute TTL; retry failures sooner.
        await asyncio.sleep(60)
