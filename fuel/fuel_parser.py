"""Fuelio CSV parsing + economy math for the fuel cog.

Fuelio exports are multi-section CSVs marked with '## Section' lines
(Vehicle, Log, CostCategories, Costs, FavStations, Pictures, Category).
Column names shift between app versions ('Date' vs 'Data') and the unit
settings live in the header names themselves ('Odo (mi)' vs 'Odo (km)',
'Fuel (gal)' vs 'Fuel (litres)'), so header matching is lenient.

EV support: Fuelio EV exports carry a 'kWh' column instead of 'Fuel (gal)'.
When detected, fuel_unit is set to 'kWh', economy is reported as mi/kWh,
and the leaderboard converts to MPGe (EPA 33.7 kWh ≡ 1 gal) for fair
cross-powertrain comparison.

The per-tank economy rule was verified against real exports
(cx5.csv + mazda3.csv, Dec 2026): 143/143 tanks match Fuelio's own
'mpg' column exactly. The rule:

  * rows are ordered by (date, odometer) — exports are NOT date-sorted
  * an eligible fill-up is Full=1 and Missed=0
  * its tank economy = (odo - prev_eligible_odo) / (this fuel + partials)
  * a Missed row breaks the chain (prev resets)
  * a partial (Full=0) row joins the next full tank's segment
  * latitude/longitude are dropped on the floor (a year of fill-up
    coordinates is a map of someone's life)
"""

import csv
import io
import re
from datetime import datetime

KM_PER_MILE = 1.609344
L_PER_GAL = 3.785411784
# L/100km = 235.215 / MPG(US)
MPG_TO_L100K = 235.2146
# EPA gallon-equivalent for MPGe: 33.7 kWh ≡ 1 gallon of gasoline
MPGE_KWH = 33.7

_SECTION_RE = re.compile(r'^"?\s*##\s*([A-Za-z]+)"?\s*$')
_UNIT_PAREN_RE = re.compile(r"\(([^)]*)\)\s*$")

# normalized header name -> canonical field
_COLUMN_ALIASES = {
    "date": "date",
    "data": "date",
    "odo": "odometer",
    "odometer": "odometer",
    "fuel": "fuel",
    "kwh": "fuel",  # EV exports: kWh column maps to the same volume field
    "full": "full",
    "price": "price",
    "mpg": "mpg",
    "city": "city",
    "notes": "notes",
    "missed": "missed",
    "fueltype": "fuel_type",
    "volumeprice": "price_per_unit",
    "uniqueid": "uid",
}

_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%d.%m.%Y",
    "%m/%d/%Y",
    "%d-%m-%Y",
)


class FuelioParseError(Exception):
    """Raised when a file is not a usable Fuelio export."""


# --- section splitting ---------------------------------------------------


def _rows_from(lines):
    return list(csv.reader(io.StringIO("\n".join(lines))))


def split_sections(text):
    """Split a Fuelio CSV into {section_name: [[cell, ...], ...]}."""
    sections = {}
    current = None
    buf = []
    for line in text.splitlines():
        m = _SECTION_RE.match(line.strip())
        if m:
            if current is not None and buf:
                sections[current.lower()] = _rows_from(buf)
            current = m.group(1)
            buf = []
        elif current is not None and line.strip():
            buf.append(line)
    if current is not None and buf:
        sections[current.lower()] = _rows_from(buf)
    return sections


# --- lenient field parsing -------------------------------------------------


def _base_header(h):
    """'Odo (mi)' -> 'odo'; unit paren stripped, whitespace normalized."""
    return _UNIT_PAREN_RE.sub("", h.strip()).strip().lower()


def _detect_units(header_row):
    """Units from header names: 'Odo (mi)', 'Fuel (litres)', bare 'kWh' etc."""
    dist_unit = fuel_unit = None
    for h in header_row:
        base = _base_header(h)
        # EV detection: a 'kWh' column (with or without parenthetical) marks electric
        if base.startswith("kwh"):
            fuel_unit = "kWh"
            continue
        m = _UNIT_PAREN_RE.search(h)
        if not m:
            continue
        unit = m.group(1).strip().lower()
        if base.startswith("odo"):
            if unit.startswith("mi"):
                dist_unit = "mi"
            elif unit.startswith("km"):
                dist_unit = "km"
        elif base.startswith("fuel"):
            if "gal" in unit:
                fuel_unit = "gal"
            elif "lit" in unit or unit == "l":
                fuel_unit = "L"
    return dist_unit, fuel_unit


def _java_date_to_strptime(fmt):
    """Translate Fuelio's Java-style date format ('yyyy-MM-dd') to strptime."""
    if not fmt:
        return None
    out = fmt
    for src, dst in (
        ("yyyy", "%Y"), ("yy", "%y"),
        ("MM", "%m"), ("dd", "%d"),
        ("HH", "%H"), ("mm", "%M"), ("ss", "%S"),
    ):
        out = out.replace(src, dst)
    # guard against formats strptime can't eat
    if "%" not in out:
        return None
    return out


def _parse_date(value, date_format=None):
    value = (value or "").strip()
    if not value:
        return None
    formats = []
    converted = _java_date_to_strptime(date_format)
    if converted:
        formats.append(converted)
    formats.extend(_DATE_FORMATS)
    for fmt in formats:
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def _num(value):
    value = (value or "").strip()
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        try:
            return float(value.replace(",", "."))
        except ValueError:
            return None


def _flag(value):
    return str(value).strip() == "1"


# --- top-level parse -------------------------------------------------------


def parse_fuelio_csv(text):
    """Parse a Fuelio CSV export.

    Returns {"vehicle": {...}, "logs": [...], "skipped_rows": int}.
    Raises FuelioParseError when there is no readable Log section.
    """
    sections = split_sections(text)
    if "log" not in sections:
        raise FuelioParseError(
            "no '## Log' section found — is this a Fuelio CSV export?"
        )

    log_rows = sections["log"]
    if len(log_rows) < 2:
        raise FuelioParseError("the '## Log' section is empty")

    header, data = log_rows[0], log_rows[1:]
    colmap = {}
    for i, h in enumerate(header):
        field = _COLUMN_ALIASES.get(_base_header(h))
        if field:
            colmap[field] = i

    for required in ("date", "fuel"):
        if required not in colmap:
            raise FuelioParseError(
                f"the Log section has no '{required}' column — "
                f"unsupported Fuelio version?"
            )

    header_dist, header_fuel = _detect_units(header)

    # Vehicle section (optional but gives units + identity)
    vehicle = {
        "name": "", "nickname": "", "make": "", "model": "", "year": None,
        "vin": "", "plate": "", "dist_unit": header_dist, "fuel_unit": header_fuel,
        "date_format": None,
    }
    if "vehicle" in sections and len(sections["vehicle"]) >= 2:
        vheader, vrow = sections["vehicle"][0], sections["vehicle"][1]
        vmap = {_base_header(h): i for i, h in enumerate(vheader)}

        def vget(key):
            i = vmap.get(key)
            return vrow[i].strip() if i is not None and i < len(vrow) else ""

        vehicle["nickname"] = vget("name")
        vehicle["make"] = vget("make")
        vehicle["model"] = vget("model")
        year = _num(vget("year"))
        vehicle["year"] = int(year) if year else None
        vehicle["vin"] = vget("vin")
        vehicle["plate"] = vget("plate")
        vehicle["date_format"] = vget("importcsvdateformat") or None
        # Vehicle-section unit codes as fallback when headers don't say:
        # DistUnit 0=km 1=mi; FuelUnit 0=L 1=gal (confirmed on real exports)
        if not vehicle["dist_unit"]:
            du = _num(vget("distunit"))
            vehicle["dist_unit"] = {0: "km", 1: "mi"}.get(int(du) if du is not None else None)
        if not vehicle["fuel_unit"]:
            fu = _num(vget("fuelunit"))
            vehicle["fuel_unit"] = {0: "L", 1: "gal"}.get(int(fu) if fu is not None else None)

    if not vehicle["dist_unit"]:
        vehicle["dist_unit"] = "mi"
    if not vehicle["fuel_unit"]:
        vehicle["fuel_unit"] = "gal"

    logs = []
    skipped = 0
    for row in data:
        if not any(cell.strip() for cell in row):
            continue

        def cell(field):
            i = colmap.get(field)
            return row[i].strip() if i is not None and i < len(row) else ""

        log_date = _parse_date(cell("date"), vehicle["date_format"])
        fuel = _num(cell("fuel"))
        if log_date is None or fuel is None or fuel <= 0:
            skipped += 1
            continue

        odo = _num(cell("odometer"))
        logs.append({
            "date": log_date,
            "odometer": round(odo, 1) if odo is not None else None,
            "fuel": round(fuel, 3),
            "is_full": _flag(cell("full")) if "full" in colmap else True,
            "is_missed": _flag(cell("missed")),
            "total_price": _num(cell("price")),
            "price_per_unit": _num(cell("price_per_unit")),
            "station": cell("city") or None,
            "notes": cell("notes") or None,
            "fuel_type": None,
            "uid": cell("uid") or None,
        })
        ft = _num(cell("fuel_type"))
        if ft is not None:
            logs[-1]["fuel_type"] = int(ft)

    if not logs:
        raise FuelioParseError("no usable rows in the Log section")

    logs.sort(key=lambda l: (l["date"], l["odometer"] or 0))
    return {"vehicle": vehicle, "logs": logs, "skipped_rows": skipped}


def vehicle_display_name(vehicle):
    """Canonical DB name: 'Mazda CX-5 2019' (falls back to the nickname)."""
    make = (vehicle.get("make") or "").strip()
    model = (vehicle.get("model") or "").strip()
    # Avoid "Mazda Mazda3" — skip the make when the model already starts with it.
    if make and model and model.lower().startswith(make.lower()):
        parts = [model]
    else:
        parts = [p for p in (make, model) if p]
    name = " ".join(parts).strip()
    if not name:
        name = vehicle.get("nickname", "").strip() or "Unknown vehicle"
    if vehicle.get("year"):
        name = f"{name} {vehicle['year']}"
    return name


# --- units + economy -------------------------------------------------------


def to_mi_gal(dist, fuel, dist_unit, fuel_unit):
    """Normalize distance to miles; fuel stays in the vehicle's unit.

    For gas vehicles this yields miles + US gallons (converting from L if
    needed). For EVs (fuel_unit='kWh') the energy stays in kWh — the
    economy figure is then mi/kWh rather than MPG.
    """
    if dist_unit == "km":
        dist /= KM_PER_MILE
    if fuel_unit == "L":
        fuel /= L_PER_GAL
    # fuel_unit == "kWh": no conversion, energy is already in kWh
    return dist, fuel


def compute_tanks(logs, dist_unit, fuel_unit):
    """Per-tank economy for date-ordered logs.

    Returns a list parallel to `logs`: each entry is None (no computable
    window) or {"dist_mi": float, "fuel_gal": float, "mpg": float}.

    For gas vehicles, mpg = miles per US gallon. For EVs (fuel_unit='kWh'),
    fuel_gal holds kWh and mpg = mi/kWh. The field names are legacy — the
    values are always in the vehicle's native energy unit.
    Implements the rule verified against Fuelio's own mpg column.
    """
    results = []
    prev_odo = None
    pending_fuel = 0.0  # partial fills join the next full tank's segment
    for log in logs:
        tank = None
        if log["is_missed"]:
            prev_odo = None
            pending_fuel = 0.0
        elif not log["is_full"]:
            pending_fuel += log["fuel"] or 0.0
        else:
            fuel_used = (log["fuel"] or 0.0) + pending_fuel
            pending_fuel = 0.0
            odo = log["odometer"]
            if (
                prev_odo is not None
                and odo is not None
                and odo > prev_odo
                and fuel_used > 0
            ):
                dist, fuel = to_mi_gal(odo - prev_odo, fuel_used,
                                       dist_unit, fuel_unit)
                if fuel > 0:
                    tank = {"dist_mi": dist, "fuel_gal": fuel,
                            "mpg": dist / fuel}
            if odo is not None:
                prev_odo = odo
        results.append(tank)
    return results


def summarize(logs, tanks, dist_unit, fuel_unit):
    """Aggregate stats for one vehicle's log set."""
    tank_list = [t for t in tanks if t]
    mpGs = [t["mpg"] for t in tank_list]
    total_dist = sum(t["dist_mi"] for t in tank_list)
    total_fuel = sum(t["fuel_gal"] for t in tank_list)

    odos = [l["odometer"] for l in logs if l["odometer"] is not None]
    dates = [l["date"] for l in logs]
    return {
        "fillups": len(logs),
        "tanks": len(tank_list),
        "avg_mpg": (total_dist / total_fuel) if total_fuel > 0 else None,
        "best_mpg": max(mpGs) if mpGs else None,
        "worst_mpg": min(mpGs) if mpGs else None,
        "total_dist_mi": total_dist,
        "total_fuel_gal": total_fuel,
        "total_spend": sum(l["total_price"] or 0.0 for l in logs),
        "first_date": min(dates) if dates else None,
        "last_date": max(dates) if dates else None,
        "first_odo": min(odos) if odos else None,
        "last_odo": max(odos) if odos else None,
    }


def economy_display(mpg, fuel_unit):
    """Format a tank figure in the vehicle's native units."""
    if mpg is None:
        return "—"
    if fuel_unit == "L":
        return f"{MPG_TO_L100K / mpg:.1f} L/100km"
    if fuel_unit == "kWh":
        return f"{mpg:.1f} mi/kWh"
    return f"{mpg:.1f} MPG"