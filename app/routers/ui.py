import gzip
import hmac
import os
import secrets
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from starlette.background import BackgroundTask

from ..services.catalog import CAMERAS, STREAMS, WINDFINDER
from ..services.conditions import conditions_at
from ..services.scoring import rate
from ..services.spot_repo import get_all_spots
from ..services.util import get_session
from ..services.weather import parse_time, stamp, utcnow, weather
from ..services.wind_style import WIND_LEGEND, wind_style, wind_track

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
APP_TIMEZONE = ZoneInfo(os.getenv("APP_TIMEZONE", "America/Chicago"))


def cardinal(degrees):
    return (
        "—"
        if degrees is None
        else "N NNE NE ENE E ESE SE SSE S SSW SW WSW W WNW NW NNW".split()[
            int((degrees + 11.25) // 22.5) % 16
        ]
    )


def age(value):
    if not value:
        return "Not available"
    minutes = max(0, int((utcnow() - parse_time(value)).total_seconds() / 60))
    return (
        "Just updated"
        if minutes < 1
        else f"{minutes}m ago"
        if minutes < 60
        else f"{minutes // 60}h {minutes % 60}m ago"
        if minutes < 1440
        else f"{minutes // 1440}d ago"
    )


def localtime(value, fmt="%a %-I:%M %p %Z"):
    if not value:
        return "—"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        # Reports saved by the original app used local time without an offset.
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=APP_TIMEZONE)
        return parsed.astimezone(APP_TIMEZONE).strftime(fmt)
    except (ValueError, TypeError):
        return "Unknown time"


def asset(name):
    """Link a static file by its last change, so browsers never pair new pages with old code."""
    return f"/static/{name}?v={Path('app/static', name).stat().st_mtime_ns // 1_000_000:x}"


templates.env.filters.update(cardinal=cardinal, age=age, localtime=localtime, wind_style=wind_style)
templates.env.globals.update(asset=asset)


def _today_utc_bounds():
    start = datetime.now(APP_TIMEZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    return tuple(
        t.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        for t in (start, start + timedelta(days=1))
    )


def _purge_stale_checkins(db):
    start, _ = _today_utc_bounds()
    db.execute(text("DELETE FROM checkins WHERE created_at < :start"), {"start": start})


def counts():
    start, end = _today_utc_bounds()
    with get_session() as db:
        return dict(
            db.execute(
                text(
                    "SELECT spot_id,COUNT(*) FROM checkins WHERE created_at >= :start AND created_at < :end GROUP BY spot_id"
                ),
                {"start": start, "end": end},
            ).all()
        )


def get_spot(spot_id):
    spot = next((s for s in get_all_spots() if s.id == spot_id), None)
    if not spot:
        raise HTTPException(404, "Spot not found")
    return spot


def hours(request):
    try:
        result = int(request.query_params.get("h", "0"))
    except ValueError:
        return 0
    return result if 0 <= result <= 48 else 0


def present(spot, at, checkins=0, forecast=None):
    fc = weather.forecast(spot.id, at) if forecast is None else forecast
    rating = rate(spot, fc)
    return {
        "spot": spot,
        "forecast": fc,
        "rating": rating,
        "camera": CAMERAS.get(spot.id),
        "checkins": checkins,
        "name": spot.name.replace(" — ", " / "),
        "windfinder": WINDFINDER.get(spot.id),
    }


def forecast_labels(at, hour):
    return {
        "hour": hour,
        "at": stamp(at),
        "caption": "Forecast for " + localtime(stamp(at), "%a, %b %-d · %-I:%M %p %Z"),
        "local_label": localtime(stamp(at), "%a, %b %-d · %-I:%M %p %Z"),
    }


def daylight_events(spot, start):
    """Place cached daylight events by elapsed time, including local clock changes."""
    data = weather.get(f"conditions:{spot.id}") or {}
    days = data.get("days", {})
    if not isinstance(days, dict):
        return []
    duration = timedelta(hours=48)
    end = start + duration
    events = {}
    for day in days.values():
        if not isinstance(day, dict):
            continue
        for kind in ("sunrise", "sunset"):
            value = day.get(kind)
            if not isinstance(value, str):
                continue
            try:
                at = parse_time(value)
            except (ValueError, OverflowError):
                continue
            if not start <= at <= end:
                continue
            timestamp = stamp(at)
            label = kind.capitalize() + " · " + localtime(timestamp, "%a, %b %-d · %-I:%M %p %Z")
            events[(kind, timestamp)] = {
                "kind": kind,
                "time": timestamp,
                "position": (at - start).total_seconds() / duration.total_seconds() * 100,
                "label": label,
                "title": label + " · " + spot.name,
            }
    return sorted(events.values(), key=lambda event: event["time"])


def whole(value):
    return None if value is None else round(value)


def value_range(values):
    values = [round(value) for value in values if value is not None]
    return (min(values), max(values)) if values else None


def daily_forecast(spot, start, selected=0):
    """Five local calendar days in three-hour rows, beginning with the current block."""
    today = start.astimezone(APP_TIMEZONE).date()

    def wall_clock(day, hour):
        # Resolve each local time separately so days with a clock change stay correct.
        local = datetime.combine(day, time(hour), tzinfo=APP_TIMEZONE)
        return local.astimezone(timezone.utc)

    days = []
    chosen = None
    for offset in range(5):
        date = today + timedelta(days=offset)
        rows = []
        for hour in range(0, 24, 3):
            begins = wall_clock(date, hour)
            ends = (
                wall_clock(date, hour + 3) if hour < 21 else wall_clock(date + timedelta(days=1), 0)
            )
            if ends <= start:
                continue
            at = max(begins, start)
            forecast = weather.forecast(spot.id, at)
            gusts = [forecast["gust_kts"]]
            later = at + timedelta(hours=1)
            while later < ends:
                gusts.append(weather.forecast(spot.id, later)["gust_kts"])
                later += timedelta(hours=1)
            sky = conditions_at(weather, spot.id, at)
            ahead = round((at - start).total_seconds() / 3600)
            wave = forecast["wave_height_m"]
            row = {
                "at": stamp(at),
                "label_at": stamp(begins),
                "hour": ahead if ahead <= 48 else None,
                "selected": False,
                "night": bool(
                    sky["sunrise"]
                    and sky["sunset"]
                    and not parse_time(sky["sunrise"]) <= at < parse_time(sky["sunset"])
                ),
                "wind": whole(forecast["wind_kts"]),
                "wind_dir": forecast["wind_dir_deg"],
                "gust": whole(max((g for g in gusts if g is not None), default=None)),
                "wave_ft": None if wave is None else wave * 3.28084,
                "period": whole(forecast["wave_period_s"]),
                "wave_dir": forecast["wave_dir_deg"],
                "sky": sky,
                "status": forecast["status"],
                "wave_status": forecast["wave_status"],
            }
            if ahead <= selected:
                chosen = row
            rows.append(row)
        days.append(
            {
                "at": rows[0]["at"],
                "rows": rows,
                "wind_range": value_range(row["wind"] for row in rows),
                "wave_range": value_range(row["wave_ft"] for row in rows),
                "sunrise": rows[0]["sky"]["sunrise"],
                "sunset": rows[0]["sky"]["sunset"],
            }
        )
    if chosen:
        chosen["selected"] = True
    now = weather.forecast(spot.id, start)
    wind = {key: now.get(key) for key in ("status", "source", "fetched_at", "backup")}
    waves = {key: now.get("wave_" + key) for key in ("status", "source", "fetched_at", "backup")}
    return {
        "days": days,
        "wind": wind,
        "waves": waves,
        "stale": "stale" in (wind["status"], waves["status"]),
    }


def map_spots(items):
    return [
        {
            "id": item["spot"].id,
            "name": item["spot"].name,
            "lat": item["spot"].lat,
            "lng": item["spot"].lng,
            # The same score the spot card shows, so the two never disagree.
            "score": item["rating"]["surf_score"]
            if item["rating"]["surf_score"] is not None
            else item["rating"]["wind_score"],
            "score_label": "Surf estimate"
            if item["rating"]["surf_score"] is not None
            else "Wind setup",
            "bucket": item["rating"]["bucket"],
            "wind": item["forecast"]["wind_kts"],
            "gust": item["forecast"]["gust_kts"],
            "direction": item["forecast"]["wind_dir_deg"],
            "wave_ft": round(item["forecast"]["wave_height_m"] * 3.28084, 1)
            if item["forecast"]["wave_height_m"] is not None
            else None,
            "period": whole(item["forecast"]["wave_period_s"]),
            "wave_dir": item["forecast"]["wave_dir_deg"],
            "stale": "stale" in (item["forecast"]["status"], item["forecast"]["wave_status"]),
        }
        for item in items
    ]


def home_stations(stations):
    """Offshore buoys, with nearby wind stations standing in while any are out of the water."""
    buoys = [s for s in stations if s["scope"] == "basin" and s.get("home", True)]
    awake = [s for s in buoys if not s["rest"]]
    if len(awake) == len(buoys):
        return awake, []
    shore = [s for s in stations if s["id"] in {"KWNW3", "SGNW3"}]
    return awake + shore, [s for s in buoys if s["rest"] == "winter"]


def accepts_gzip(request):
    encodings = {}
    for entry in request.headers.get("accept-encoding", "").split(","):
        coding, *parameters = entry.strip().lower().split(";")
        quality = 1.0
        for parameter in parameters:
            key, _, value = parameter.strip().partition("=")
            if key == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0
        encodings[coding.strip()] = quality if 0 <= quality <= 1 else 0
    return encodings.get("gzip", encodings.get("*", 0)) > 0


def render(request, template, **context):
    station_data = context.get("stations", [])
    if template != "buoys.html":
        station_data = [{**station, "history": []} for station in station_data]
    response = templates.TemplateResponse(
        request=request,
        name=template,
        context={
            "demo": weather.demo,
            "weather_ready": weather.ready,
            "refreshing": weather.refreshing,
            "now": stamp(utcnow()),
            "active": "spots",
            "wind_legend": WIND_LEGEND,
            "station_data": station_data,
            **context,
        },
    )
    # Preloaded hourly views contain repeated markup. Compress the completed
    # page rather than middleware that could buffer the live camera streams.
    if len(response.body) >= 100_000:
        response.headers["Vary"] = "Accept-Encoding"
        if accepts_gzip(request):
            response.body = gzip.compress(response.body, compresslevel=4, mtime=0)
            response.headers["Content-Encoding"] = "gzip"
            response.headers["Content-Length"] = str(len(response.body))
    return response


# The home page has one slider for every spot, so its wind colors follow this one.
HOME_WIND_SPOT = "north-pier-two-rivers"


@router.get("/", response_class=HTMLResponse)
def home(request: Request):
    h = hours(request)
    start = utcnow().replace(minute=0, second=0, microsecond=0)
    at = start + timedelta(hours=h)
    checkins = counts()
    spots = get_all_spots()
    card_template = templates.env.get_template("home_spot_card.html")
    forecast_timeline = []
    selected_items = []
    for hour in range(49):
        hour_at = start + timedelta(hours=hour)
        items = [present(s, hour_at, checkins.get(s.id, 0)) for s in spots]
        if hour == h:
            selected_items = items
        wind_item = next((item for item in items if item["spot"].id == HOME_WIND_SPOT), None)
        wind_kts = whole(wind_item["forecast"]["wind_kts"]) if wind_item else None
        forecast_timeline.append(
            {
                **forecast_labels(hour_at, hour),
                "wind_color": wind_style(wind_kts)["color"],
                "items": [
                    {
                        "id": item["spot"].id,
                        "wind_score": item["rating"]["wind_score"],
                        "surf_score": item["rating"]["surf_score"],
                        "html": card_template.render(
                            item=item, h=hour, demo=weather.demo, default_order=index
                        ),
                    }
                    for index, item in enumerate(items, 1)
                ],
                "map_spots": map_spots(items),
            }
        )
    stations = weather.stations()
    offshore, wintering = home_stations(stations)
    return render(
        request,
        "index.html",
        items=selected_items,
        map_spots=map_spots(selected_items),
        offshore=offshore,
        wintering=wintering,
        forecast_timeline=forecast_timeline,
        daylight_events=daylight_events(spots[0], start) if spots else [],
        daylight_reference=spots[0].name if spots else "",
        wind_gradient=wind_track([hour["wind_color"] for hour in forecast_timeline]),
        wind_reference=next((s.name for s in spots if s.id == HOME_WIND_SPOT), ""),
        stations=stations,
        h=h,
        at=stamp(at),
    )


@router.get("/spots/{spot_id}", response_class=HTMLResponse)
def detail(request: Request, spot_id: str):
    spot = get_spot(spot_id)
    h = hours(request)
    start = utcnow().replace(minute=0, second=0, microsecond=0)
    at = start + timedelta(hours=h)
    hourly = [
        {
            "time": stamp(start + timedelta(hours=i)),
            **weather.forecast(spot_id, start + timedelta(hours=i)),
            "conditions": conditions_at(weather, spot_id, start + timedelta(hours=i)),
        }
        for i in range(49)
    ]
    conditions_template = templates.env.get_template("forecast_conditions.html")
    forecast_timeline = []
    for hour, row in enumerate(hourly):
        hour_at = start + timedelta(hours=hour)
        item = present(spot, hour_at, forecast=row)
        context = {
            "item": item,
            "fc": row,
            "conditions": row["conditions"],
            "at": row["time"],
            "demo": weather.demo,
        }
        forecast_timeline.append(
            {
                **forecast_labels(hour_at, hour),
                "wind_color": wind_style(whole(row["wind_kts"]))["color"],
                "conditions_html": conditions_template.render(**context),
            }
        )
    return render(
        request,
        "spot.html",
        item=present(spot, at, forecast=hourly[h]),
        conditions=conditions_at(weather, spot_id, at),
        outlook=daily_forecast(spot, start, h),
        forecast_timeline=forecast_timeline,
        daylight_events=daylight_events(spot, start),
        daylight_reference=spot.name,
        wind_gradient=wind_track([hour["wind_color"] for hour in forecast_timeline]),
        wind_legend=WIND_LEGEND,
        h=h,
        at=stamp(at),
    )


@router.get("/buoys", response_class=HTMLResponse)
def buoys(request: Request):
    # Resting buoys go last so live readings come first.
    stations = sorted(weather.stations(), key=lambda station: bool(station["rest"]))
    return render(request, "buoys.html", active="buoys", stations=stations)


@router.get("/about", response_class=HTMLResponse)
def about(request: Request):
    return render(request, "about.html", active="about")


@router.get("/api/status")
def status():
    records = [weather.get(f"wind:{s.id}") for s in get_all_spots()]
    records += [weather.get(f"waves:{s.id}") for s in get_all_spots()]
    records += [weather.get(f"buoy:{s['id']}") for s in weather.stations()]
    return {
        "ready": weather.ready,
        "refreshing": weather.refreshing,
        "revision": max(
            (r.get("attempted_at", r.get("fetched_at", "")) for r in records if r), default=""
        ),
        "demo": weather.demo,
    }


@router.post("/checkins")
def create_checkin(
    user_id: str = Form(..., min_length=1, max_length=60),
    spot_id: str = Form(...),
    arrive_start: str = Form(...),
    arrive_end: str = Form(...),
    note: str = Form("", max_length=280),
):
    get_spot(spot_id)
    try:
        start, end = time.fromisoformat(arrive_start), time.fromisoformat(arrive_end)
        if start.tzinfo or end.tzinfo or end <= start or not user_id.strip():
            raise ValueError
    except ValueError:
        raise HTTPException(
            422, "Enter a name and a same-day time window with departure after arrival."
        )
    token = secrets.token_urlsafe(24)
    with get_session() as db:
        _purge_stale_checkins(db)
        result = db.execute(
            text(
                "INSERT INTO checkins (user_id,spot_id,arrive_start,arrive_end,note,visibility,delete_token) VALUES (:user,:spot,:start,:end,:note,'public',:token)"
            ),
            {
                "user": user_id.strip(),
                "spot": spot_id,
                "start": start.strftime("%H:%M"),
                "end": end.strftime("%H:%M"),
                "note": note,
                "token": token,
            },
        )
        ident = result.lastrowid
        db.commit()
    # Fragment is processed locally and never sent in requests or Referer headers.
    return RedirectResponse(
        "/crew#" + urlencode({"checkin_id": ident, "token": token}), status_code=303
    )


@router.post("/checkins/delete")
def delete_checkin(id: int = Form(...), token: str = Form(..., max_length=200)):
    with get_session() as db:
        db.execute(
            text("DELETE FROM checkins WHERE id=:id AND delete_token=:token"),
            {"id": id, "token": token},
        )
        db.commit()
    return RedirectResponse("/crew", status_code=303)


@router.post("/spot-notes")
def update_spot_notes(
    spot_id: str = Form(...),
    notes: str = Form("", max_length=2000),
    editor_name: str = Form(..., min_length=1, max_length=60),
    password: str = Form(..., max_length=200),
):
    get_spot(spot_id)
    expected = os.getenv("NOTES_ADMIN_PASSWORD", "")
    if not expected or not hmac.compare_digest(password.encode(), expected.encode()):
        return RedirectResponse(f"/spots/{spot_id}?notes_error=1#field-notes", status_code=303)
    if not editor_name.strip():
        raise HTTPException(422, "An editor name is required")
    with get_session() as db:
        db.execute(
            text(
                "UPDATE spots SET notes=:notes,notes_edited_by=:editor,notes_edited_at=:at WHERE id=:id"
            ),
            {"notes": notes, "editor": editor_name.strip(), "at": stamp(utcnow()), "id": spot_id},
        )
        db.commit()
    return RedirectResponse(f"/spots/{spot_id}#field-notes", status_code=303)


@router.get("/crew", response_class=HTMLResponse)
def crew(request: Request):
    start, end = _today_utc_bounds()
    with get_session() as db:
        rows = db.execute(
            text(
                "SELECT c.id,c.user_id,c.spot_id,c.arrive_start,c.arrive_end,c.note,s.name as spot_name FROM checkins c JOIN spots s ON s.id=c.spot_id WHERE c.created_at >= :start AND c.created_at < :end ORDER BY c.arrive_start"
            ),
            {"start": start, "end": end},
        )
        checkins = [dict(r) for r in rows.mappings()]
    return render(request, "crew.html", active="crew", checkins=checkins, spots=get_all_spots())


@router.get("/camera/{camera_id}")
async def camera(camera_id: str):
    if camera_id not in STREAMS:
        raise HTTPException(404, "Camera not found")
    client = httpx.AsyncClient(timeout=httpx.Timeout(15, connect=5), follow_redirects=True)
    try:
        response = await client.send(client.build_request("GET", STREAMS[camera_id]), stream=True)
        response.raise_for_status()
        content_type = response.headers.get("content-type", "")
        if not content_type.startswith(("multipart/", "image/")):
            raise ValueError("Camera returned an unsupported format")
    except (httpx.HTTPError, ValueError):
        await client.aclose()
        raise HTTPException(503, "Camera unavailable. Try the original camera page.")

    async def close():
        await response.aclose()
        await client.aclose()

    async def frames():
        try:
            async for chunk in response.aiter_bytes():
                yield chunk
        except httpx.HTTPError:
            return
        finally:
            await close()

    return StreamingResponse(
        frames(),
        headers={"Content-Type": content_type, "Cache-Control": "no-store"},
        background=BackgroundTask(close),
    )
