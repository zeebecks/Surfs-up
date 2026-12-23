"""NOAA's Great Lakes wave model (GLWU), read at the water nearest each spot.

NOMADS cuts a small box out of each run, so one download of about 1 MB covers every
spot for six days. The files use plain GRIB2 packing on a Lambert grid; only that
layout is supported, and anything else is rejected rather than guessed at.
"""

import math
import struct
from datetime import datetime, timedelta, timezone

URL = "https://nomads.ncep.noaa.gov/cgi-bin/filter_glwu.pl"
SOURCE_URL = "https://polar.ncep.noaa.gov/waves/"
CYCLES = (1, 7, 13, 19)  # UTC runs reaching 149 hours; the hourly runs stop at 48.
PUBLISH_DELAY = timedelta(minutes=40)
MIN_HOURS = 120
MAX_BYTES = 8_000_000
MAX_CELL_KM = 5
FIELDS = {3: "wave_height_m", 11: "wave_period_s", 10: "wave_dir_deg"}


def recent_runs(now, count=2):
    """Newest long-range runs that should already be published, newest first."""
    ready = now - PUBLISH_DELAY
    midnight = ready.replace(hour=0, minute=0, second=0, microsecond=0)
    runs = [
        midnight - timedelta(days=days) + timedelta(hours=hour)
        for days in (0, 1)
        for hour in reversed(CYCLES)
    ]
    return [run for run in runs if run <= ready][:count]


def request_params(run, points):
    lats = [lat for lat, _ in points.values()]
    lngs = [lng for _, lng in points.values()]
    return {
        "dir": f"/glwu.{run:%Y%m%d}",
        "file": f"glwu.grlc_2p5km.t{run:%H}z.grib2",
        "var_HTSGW": "on",
        "var_PERPW": "on",
        "var_DIRPW": "on",
        "all_lev": "on",
        "subregion": "",
        "toplat": f"{max(lats) + 0.15:.2f}",
        "bottomlat": f"{min(lats) - 0.1:.2f}",
        "leftlon": f"{min(lngs) - 0.13:.2f}",
        "rightlon": f"{max(lngs) + 0.2:.2f}",
    }


def unpack(layout, section, octet):
    """Read a big-endian value at a 1-based octet, as numbered in the GRIB2 manual."""
    return struct.unpack_from(">" + layout, section, octet - 1)[0]


def signed(section, octet):
    """GRIB2 stores negative scale factors as sign and magnitude."""
    raw = unpack("H", section, octet)
    return -(raw & 0x7FFF) if raw & 0x8000 else raw


def messages(raw):
    offset = 0
    while offset < len(raw):
        if raw[offset : offset + 4] != b"GRIB" or raw[offset + 7] != 2:
            raise ValueError("Not a GRIB2 file")
        end = offset + struct.unpack_from(">Q", raw, offset + 8)[0]
        if end > len(raw) or raw[end - 4 : end] != b"7777":
            raise ValueError("Truncated GRIB2 file")
        sections, position = {}, offset + 16
        while position < end - 4:
            size = struct.unpack_from(">I", raw, position)[0]
            if size < 5 or position + size > end - 4:
                raise ValueError("Malformed GRIB2 section")
            sections[raw[position + 4]] = raw[position : position + size]
            position += size
        yield raw[offset + 6], sections
        offset = end


class Grid:
    """A Lambert conformal grid on NOAA's spherical earth."""

    RADIUS = 6371229

    def __init__(self, section):
        if unpack("H", section, 13) != 30 or section[14] != 6 or section[64] != 0x40:
            raise ValueError("Unexpected wave model grid")
        self.nx, self.ny = unpack("I", section, 31), unpack("I", section, 35)
        self.dx, self.dy = unpack("I", section, 56) / 1000, unpack("I", section, 60) / 1000
        self.center = unpack("I", section, 52) / 1e6
        first, second = (math.radians(unpack("I", section, octet) / 1e6) for octet in (66, 70))
        self.cone = (
            math.sin(first)
            if abs(first - second) < 1e-9
            else math.log(math.cos(first) / math.cos(second))
            / math.log(math.tan(math.pi / 4 + second / 2) / math.tan(math.pi / 4 + first / 2))
        )
        self.scale = (
            self.RADIUS
            * math.cos(first)
            * math.tan(math.pi / 4 + first / 2) ** self.cone
            / self.cone
        )
        self.origin = self.project(unpack("I", section, 39) / 1e6, unpack("I", section, 43) / 1e6)

    def project(self, lat, lng):
        rho = self.scale / math.tan(math.pi / 4 + math.radians(lat) / 2) ** self.cone
        theta = self.cone * math.radians((lng - self.center + 180) % 360 - 180)
        return rho * math.sin(theta), -rho * math.cos(theta)

    def nearest(self, lat, lng, present):
        """Index of the closest cell holding water, or None when it is too far away."""
        x, y = self.project(lat, lng)
        x, y = x - self.origin[0], y - self.origin[1]
        distance, index = min(
            (
                (math.hypot(i * self.dx - x, j * self.dy - y), j * self.nx + i)
                for j in range(self.ny)
                for i in range(self.nx)
                if present(j * self.nx + i)
            ),
            default=(math.inf, None),
        )
        return index if distance <= MAX_CELL_KM * 1000 else None


class Values:
    """One simply packed field; land and ice are absent from its bitmap."""

    def __init__(self, sections):
        packing, bitmap = sections[5], sections[6]
        if unpack("H", packing, 10) != 0 or bitmap[5] not in (0, 255):
            raise ValueError("Unexpected wave model packing")
        self.reference = unpack("f", packing, 12)
        self.factor = 2.0 ** signed(packing, 16)
        self.divisor = 10.0 ** signed(packing, 18)
        self.bits = packing[19]
        self.data = int.from_bytes(sections[7][5:])
        self.size = 8 * (len(sections[7]) - 5)
        self.mask = int.from_bytes(bitmap[6:]) if bitmap[5] == 0 else None
        self.mask_size = 8 * (len(bitmap) - 6)

    def present(self, index):
        return self.mask is None or bool(self.mask >> (self.mask_size - 1 - index) & 1)

    def at(self, index):
        if not self.present(index):
            return None
        # Only present cells are stored, so count how many come first.
        rank = index if self.mask is None else (self.mask >> (self.mask_size - index)).bit_count()
        shift = self.size - (rank + 1) * self.bits
        if shift < 0:
            raise ValueError("Truncated wave model field")
        packed = self.data >> shift & ((1 << self.bits) - 1)
        return (self.reference + packed * self.factor) / self.divisor


def decode(raw, points):
    """Return the run time and hourly rows for each point that has water nearby."""
    if len(raw) > MAX_BYTES:
        raise ValueError("Wave model file is unexpectedly large")
    cells, run, hours = None, None, {}
    try:
        for discipline, sections in messages(raw):
            product = sections[4]
            target = FIELDS.get(product[10])
            if discipline != 10 or product[9] != 0 or target is None:
                continue
            if unpack("H", product, 8) != 0 or product[17] != 1:
                raise ValueError("Unexpected wave model time unit")
            values = Values(sections)
            if cells is None:
                run = datetime(*struct.unpack_from(">H5B", sections[1], 12), tzinfo=timezone.utc)
                grid = Grid(sections[3])
                cells = {
                    key: grid.nearest(lat, lng, values.present)
                    for key, (lat, lng) in points.items()
                }
            at = run + timedelta(hours=unpack("I", product, 19))
            for key, index in cells.items():
                if index is not None:
                    value = values.at(index)
                    if value is not None:
                        value = round(value % 360 if target == "wave_dir_deg" else value, 3)
                    hours.setdefault(key, {}).setdefault(at, {})[target] = value
    except (struct.error, IndexError, KeyError) as error:
        raise ValueError("Malformed wave model file") from error
    if not hours or min(len(rows) for rows in hours.values()) < MIN_HOURS:
        raise ValueError("Incomplete wave model run")
    return run, {
        key: [
            {
                "time": at.isoformat(),
                "end": (at + timedelta(hours=1)).isoformat(),
                **{field: rows[at].get(field) for field in FIELDS.values()},
            }
            for at in sorted(rows)
        ]
        for key, rows in hours.items()
    }
