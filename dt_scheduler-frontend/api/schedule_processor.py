import re
import pandas as pd
import pytz
from datetime import datetime, date, timedelta

EDMONTON_TZ = pytz.timezone("America/Edmonton")

LOCATIONS = {
    "H": "Heritage Square",
    "S": "Whyte Avenue",
    "N": "North Location",
    "DT": "Downtown",
}

MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

MONTH_NAME_PATTERN = "|".join(sorted(MONTH_MAP.keys(), key=len, reverse=True))
WEEKDAY_WORDS = {
    "mon", "monday", "tue", "tues", "tuesday", "wed", "weds", "wednesday",
    "thu", "thur", "thurs", "thursday", "fri", "friday", "sat", "saturday",
    "sun", "sunday",
}


# --- Helper Functions ---
def get_lower_bound_period(lower_bound, upper_bound):
    try:
        if type(lower_bound) != int:
            lower_bound = int(str(lower_bound).split(":")[0])
        if type(upper_bound) != int:
            upper_bound = int(str(upper_bound).split(":")[0])
        lower_bound, upper_bound = int(lower_bound), int(upper_bound)
        if 9 <= lower_bound < 12:
            return "am"
        else:
            return "pm"
    except ValueError:
        print("DEBUG [Helper]: int conversion error in get_lower_bound_period")
        return "pm"


def extract_year_from_filename(file_name):
    """Extracts a 4-digit year (20xx) from anywhere in the filename."""
    if not file_name:
        return None
    matches = re.findall(r"(?<!\d)(20\d{2})(?!\d)", str(file_name))
    if matches:
        return int(matches[-1])
    return None


def extract_month_from_filename(file_name):
    """Extracts a month number (1-12) from the filename if present."""
    if not file_name:
        return None
    matches = re.findall(
        rf"(?<![A-Za-z])({MONTH_NAME_PATTERN})(?![A-Za-z])",
        str(file_name),
        flags=re.IGNORECASE,
    )
    if matches:
        return MONTH_MAP.get(matches[0].lower())
    return None


def _to_reference_date(ref_dt):
    """Converts a datetime or date to an Edmonton local date."""
    if ref_dt is None:
        return None
    if isinstance(ref_dt, datetime):
        if ref_dt.tzinfo is not None:
            return ref_dt.astimezone(EDMONTON_TZ).date()
        return ref_dt.date()
    if isinstance(ref_dt, date):
        return ref_dt
    return None


def infer_closest_year(month, day, ref_date):
    """
    Picks the year in {ref_date.year - 1, ref_date.year, ref_date.year + 1}
    that places (year, month, day) closest in calendar days to ref_date.
    Properly handles Dec -> Jan year rollovers (e.g. Dec 28, 2026 -> Jan 2027).
    """
    best_year = ref_date.year
    best_diff = None
    for candidate_year in (ref_date.year - 1, ref_date.year, ref_date.year + 1):
        try:
            candidate_date = date(candidate_year, month, day)
        except ValueError:
            # e.g. Feb 29 on a non-leap year
            continue
        diff = abs((candidate_date - ref_date).days)
        if best_diff is None or diff < best_diff:
            best_diff = diff
            best_year = candidate_year
    return best_year


def resolve_shift_year(month, day, filename_year=None, cell_year=None, email_date=None):
    """
    Resolves the accurate calendar year for a shift date.
    - Trusts an explicit filename year (e.g. 2027), unless email_date proves it is
      off by >180 days (e.g. a late-December filename typo still saying 2026 for Jan 2027).
    - When filename has no year, infers the year closest to email_date (or today),
      preventing Dec 2026 -> Jan 2027 from defaulting to 2026 or trusting Excel's
      auto-filled current-year Timestamp.
    """
    ref_date = _to_reference_date(email_date)

    if ref_date is not None:
        inferred_year = infer_closest_year(month, day, ref_date)

        if filename_year is not None:
            try:
                fn_date = date(filename_year, month, day)
                if abs((fn_date - ref_date).days) <= 180:
                    return filename_year
                print(
                    f"DEBUG: Filename year {filename_year} is >180 days from email date {ref_date} "
                    f"for {month:02d}-{day:02d}. Using {inferred_year} instead."
                )
            except ValueError:
                pass
            return inferred_year

        if cell_year is not None:
            try:
                c_date = date(cell_year, month, day)
                if abs((c_date - ref_date).days) <= 180:
                    return cell_year
            except ValueError:
                pass

        return inferred_year

    # No email_date provided (e.g. offline/historical file processing)
    if filename_year is not None:
        return filename_year
    if cell_year is not None:
        return cell_year
    return infer_closest_year(month, day, datetime.now(EDMONTON_TZ).date())


def parse_date_cell(cell):
    """
    Parses a schedule date cell (Excel datetime/Timestamp or string) into (month, day, cell_year).
    Returns None if the cell does not represent a single calendar date.
    """
    if cell is None:
        return None
    try:
        if pd.isna(cell):
            return None
    except (TypeError, ValueError):
        pass

    if isinstance(cell, (pd.Timestamp, datetime, date)):
        return (int(cell.month), int(cell.day), int(cell.year))

    if not isinstance(cell, str):
        return None

    raw = cell.strip()
    if not raw or len(raw) > 40:
        return None

    # ISO format: YYYY-MM-DD or YYYY/MM/DD
    iso_match = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:\b|T|\s|$)", raw)
    if iso_match:
        y, m, d = int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3))
        try:
            date(y, m, d)
            return (m, d, y)
        except ValueError:
            return None

    # Reject range strings like "Jan 1-15 2027" or title headers
    if re.search(r"\d+\s*[-–—]\s*\d+", raw):
        return None

    # Numeric MM/DD/YYYY (or DD/MM/YYYY if first > 12)
    slash_match = re.match(r"^(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?$", raw)
    if slash_match:
        a, b = int(slash_match.group(1)), int(slash_match.group(2))
        y_str = slash_match.group(3)
        y = int(y_str) + 2000 if (y_str and len(y_str) == 2) else (int(y_str) if y_str else None)
        month, day = (b, a) if a > 12 else (a, b)
        try:
            date(y or 2024, month, day)
            return (month, day, y)
        except ValueError:
            return None

    # Strip parenthetical notes like "(Thu)" and punctuation separators
    cleaned = re.sub(r"\([^)]*\)", " ", raw)
    cleaned = re.sub(r"[,./\-–—]+", " ", cleaned).strip()
    tokens = [t for t in cleaned.split() if t.lower() not in WEEKDAY_WORDS]

    if not tokens or len(tokens) > 3:
        return None

    month = None
    day = None
    cell_year = None

    for tok in tokens:
        low = tok.lower()
        if month is None and low in MONTH_MAP:
            month = MONTH_MAP[low]
            continue

        year_match = re.fullmatch(r"20\d{2}", tok)
        if cell_year is None and year_match:
            cell_year = int(tok)
            continue

        day_match = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?", low)
        if day is None and day_match:
            day = int(day_match.group(1))
            continue

        # Unknown token (e.g. title words like "Schedule" or "Location") -> not a date cell
        return None

    if month is None or day is None:
        return None

    try:
        date(cell_year or 2024, month, day)
    except ValueError:
        return None

    return (month, day, cell_year)


def process_month_day(date_str):
    """Backwards-compatible helper returning '<day> <Mon>' from a date cell."""
    parsed = parse_date_cell(date_str)
    if parsed:
        month, day, _ = parsed
        return date(2024, month, day).strftime("%d %b").lstrip("0")

    parts = str(date_str).strip().split()
    try:
        int(parts[0])
        return f"{parts[0]} {parts[1][:3]}"
    except ValueError:
        return f"{parts[1]} {parts[0][:3]}"


def _normalize_period(period_str):
    if not period_str:
        return None
    low = period_str.lower()
    if low.startswith("a"):
        return "am"
    if low.startswith("p"):
        return "pm"
    return None


def parse_shift_entries(cell):
    """
    Parses a single Excel shift cell into a list of
    (location_code, start_hm, start_period_override, end_hm, end_period_override).
    Supports standard formats ("H12-5", "DT10:30-5:30"), spaces, Unicode dashes,
    explicit am/pm, lowercase location codes, and split shifts separated by newline/slash/comma.
    Never raises on holiday dashes ("-") or non-shift text.
    """
    if cell is None:
        return []
    try:
        if pd.isna(cell):
            return []
    except (TypeError, ValueError):
        pass

    raw = str(cell).strip()
    if not raw:
        return []

    # Normalize Unicode dashes to ASCII hyphen
    normalized = re.sub(r"[–—−]", "-", raw)
    if "-" not in normalized:
        return []

    # Split multi-shift cells on newline, slash, comma, semicolon, or ampersand
    segments = [seg.strip() for seg in re.split(r"[\n/,;&]+", normalized) if seg.strip()]
    entries = []

    shift_regex = re.compile(
        r"^[*!\s]*"
        r"(?:(?P<loc1>[A-Za-z]{1,4})\s*)?"
        r"(?P<start>\d{1,2}(?::\d{2})?)\s*(?P<sp>am|pm|a|p)?"
        r"\s*-\s*"
        r"(?:(?P<loc2>[A-Za-z]{1,4})\s*)?"
        r"(?P<end>\d{1,2}(?::\d{2})?)\s*(?P<ep>am|pm|a|p)?"
        r"(?:\s*(?P<loc3>[A-Za-z]{1,4}))?"
        r"(?:\s*\([^)]*\))?[*!\s]*$",
        flags=re.IGNORECASE,
    )

    for seg in segments:
        if "-" not in seg:
            continue
        match = shift_regex.match(seg)
        if not match:
            continue

        loc = (match.group("loc1") or match.group("loc2") or match.group("loc3") or "").upper()
        # Avoid treating trailing "AM"/"PM" as a location code
        if loc in ("AM", "PM", "A", "P"):
            loc = ""

        start_hm = match.group("start")
        end_hm = match.group("end")
        if ":" not in start_hm:
            start_hm = f"{start_hm}:00"
        if ":" not in end_hm:
            end_hm = f"{end_hm}:00"

        entries.append((
            loc,
            start_hm,
            _normalize_period(match.group("sp")),
            end_hm,
            _normalize_period(match.group("ep")),
        ))

    return entries


def process_time_cell(cell):
    """Backwards-compatible helper for single shift cells."""
    entries = parse_shift_entries(cell)
    if entries:
        loc, start_hm, _, end_hm, _ = entries[0]
        return loc, [start_hm, end_hm]

    cell_str = re.sub(r"[–—−]", "-", str(cell).strip())
    cell_times = [t.strip() for t in cell_str.split("-")]
    location = ""
    for i, cell_time in enumerate(cell_times):
        location_holder = [ch for ch in cell_time if ch.isalpha()]
        if location_holder:
            location = "".join(location_holder).upper()
            cell_times[i] = cell_time[len(location):].strip()
    return location, cell_times


def _build_shift_event(location, start_hm, start_period_override, end_hm, end_period_override, shift_year, month, day):
    start_parts = start_hm.split(":")
    start_hr = int(start_parts[0])
    if start_hr == 0:
        start_hm = f"12:{start_parts[1]}"
        start_period_override = "am"
    elif 13 <= start_hr <= 23:
        start_hm = f"{start_hr - 12}:{start_parts[1]}"
        start_period_override = "pm"

    end_parts = end_hm.split(":")
    end_hr = int(end_parts[0])
    if end_hr == 0:
        end_hm = f"12:{end_parts[1]}"
        end_period_override = "am"
    elif 13 <= end_hr <= 23:
        end_hm = f"{end_hr - 12}:{end_parts[1]}"
        end_period_override = "pm"

    start_period = start_period_override or get_lower_bound_period(start_hm, end_hm)
    end_period = end_period_override or "pm"

    date_part = date(shift_year, month, day).strftime("%d %b %Y")
    start_dt = datetime.strptime(f"{start_hm}{start_period} {date_part}", "%I:%M%p %d %b %Y")
    end_dt = datetime.strptime(f"{end_hm}{end_period} {date_part}", "%I:%M%p %d %b %Y")

    # Handle late-night closing shifts ending at midnight or past midnight (e.g. 5-12, 5-1)
    if end_dt <= start_dt and end_period_override is None:
        end_dt += timedelta(hours=12)

    return {
        "summary": f"Work at {LOCATIONS.get(location, 'Unknown Location')}",
        "description": "Dream Tea Shift. This was added automatically by my schedule script.",
        "start": {
            "dateTime": start_dt.strftime("%Y-%m-%dT%H:%M:%S"),
            "timeZone": "America/Edmonton",
        },
        "end": {
            "dateTime": end_dt.strftime("%Y-%m-%dT%H:%M:%S"),
            "timeZone": "America/Edmonton",
        },
        "colorId": "11",
    }


def _find_date_rows_and_header(df):
    """
    Scans a headerless DataFrame to locate:
    - date_rows: list of (row_index, (month, day, cell_year))
    - employees: dict of {col_index: normalized_employee_name}
    """
    if df is None or df.empty or df.shape[1] < 2:
        return [], {}

    date_rows = []
    for r in range(len(df)):
        parsed = parse_date_cell(df.iloc[r, 0])
        if parsed is not None:
            date_rows.append((r, parsed))

    if not date_rows:
        return [], {}

    first_date_row = date_rows[0][0]
    if first_date_row == 0:
        return date_rows, {}

    # Scan rows above the first date row to locate employee names.
    # Prefer the closest row with employee names, while avoiding single-cell title/note rows
    # when a row above has significantly more employee headers.
    employees = {}
    for r in range(first_date_row - 1, -1, -1):
        row_candidates = {}
        for c in range(1, df.shape[1]):
            val = df.iloc[r, c]
            if pd.notna(val) and isinstance(val, str):
                cleaned = val.strip()
                if cleaned and cleaned.lower() != "new":
                    row_candidates[c] = cleaned.lower()
        if len(row_candidates) > len(employees):
            employees = row_candidates
            # If the row immediately above dates already has multiple employee names, use it
            if r == first_date_row - 1 and len(employees) >= 2:
                break

    return date_rows, employees


def _parse_sheet_dataframe(df, filename_year=None, email_date=None):
    """Parses a single headerless sheet DataFrame into (master_schedule_dict, start_date, end_date, total_shifts, max_shift_dt)."""
    date_rows, employees = _find_date_rows_and_header(df)
    if not date_rows or not employees:
        return {}, "", "", 0, None

    print(f"DEBUG: Detected {len(date_rows)} date rows (first={date_rows[0][0]}, last={date_rows[-1][0]}) and {len(employees)} employees.")

    master_schedule_dict = {}
    total_shifts = 0
    max_shift_dt = None

    # Resolve calendar year per row once
    resolved_rows = []
    for row_idx, (month, day, cell_year) in date_rows:
        shift_year = resolve_shift_year(
            month,
            day,
            filename_year=filename_year,
            cell_year=cell_year,
            email_date=email_date,
        )
        resolved_rows.append((row_idx, shift_year, month, day))

    for col_idx, emp_name in employees.items():
        shifts = []
        for row_idx, shift_year, month, day in resolved_rows:
            cell = df.iloc[row_idx, col_idx]
            entries = parse_shift_entries(cell)
            for location, start_hm, start_p, end_hm, end_p in entries:
                try:
                    event = _build_shift_event(
                        location, start_hm, start_p, end_hm, end_p, shift_year, month, day
                    )
                    shifts.append(event)
                    total_shifts += 1
                    dt_str = event["start"]["dateTime"]
                    if max_shift_dt is None or dt_str > max_shift_dt:
                        max_shift_dt = dt_str
                except Exception as oops:
                    print(f"DEBUG: Skipping unparseable shift '{cell}' at row {row_idx}, col {col_idx}: {oops}")
                    continue

        master_schedule_dict[emp_name] = shifts

    _, first_y, first_m, first_d = resolved_rows[0]
    _, last_y, last_m, last_d = resolved_rows[-1]
    start_date = date(first_y, first_m, first_d).strftime("%d %b %Y").lstrip("0")
    end_date = date(last_y, last_m, last_d).strftime("%d %b %Y").lstrip("0")

    return master_schedule_dict, start_date, end_date, total_shifts, max_shift_dt


# --- Main Processing Functions ---
def process_schedule_file(file_stream, file_name, name="jako", email_date=None):
    print("\n" + "=" * 50)
    print(f"DEBUG: Starting schedule processing for: '{name}'")
    print(f"DEBUG: Filename received from email: '{file_name}'")

    target_name = str(name).lower().strip()
    master_dict, start_date, end_date = process_full_schedule(
        file_stream, file_name=file_name, email_date=email_date
    )
    if not master_dict:
        return [], "", ""
    if target_name not in master_dict:
        return f"Could not find {target_name} in the schedule", "", ""
    shifts = master_dict[target_name]
    if not shifts:
        return [], "", ""
    return shifts, start_date, end_date


def process_full_schedule(file_stream, file_name, email_date=None):
    """
    Parses the entire Excel schedule at once, returning a master dictionary
    containing every employee and all of their shifts.
    """
    print("\n" + "=" * 50)
    print("DEBUG: Starting FULL schedule processing for EVERYONE")
    print(f"DEBUG: Filename received from email: '{file_name}'")

    filename_year = extract_year_from_filename(file_name)
    filename_month = extract_month_from_filename(file_name)
    print(f"DEBUG: Extracted filename_year={filename_year}, filename_month={filename_month}, email_date={email_date}")

    try:
        if hasattr(file_stream, "seek"):
            file_stream.seek(0)

        print("DEBUG: Loading Excel file into pandas...")
        excel_file = pd.ExcelFile(file_stream)
        sheet_names = excel_file.sheet_names
        print(f"DEBUG: Excel workbook loaded with {len(sheet_names)} sheet(s): {sheet_names}")

        candidates = []
        for sheet_name in sheet_names:
            df = excel_file.parse(sheet_name=sheet_name, header=None)
            print(f"DEBUG: Inspecting sheet '{sheet_name}' with shape {df.shape}")
            master_dict, start_date, end_date, total_shifts, max_shift_dt = _parse_sheet_dataframe(
                df, filename_year=filename_year, email_date=email_date
            )
            if total_shifts > 0:
                candidates.append({
                    "sheet_name": sheet_name,
                    "master_dict": master_dict,
                    "start_date": start_date,
                    "end_date": end_date,
                    "total_shifts": total_shifts,
                    "max_shift_dt": max_shift_dt,
                })

        if not candidates:
            print("DEBUG: Zero shifts were parsed from any sheet in the workbook.")
            return {}, "", ""

        selected = candidates[0]
        if len(candidates) > 1:
            # Prefer a sheet whose parsed month matches the filename month, else pick the most recent schedule
            matching_month = [
                c for c in candidates
                if filename_month is not None
                and c["max_shift_dt"]
                and int(c["max_shift_dt"].split("-")[1]) == filename_month
            ]
            pool = matching_month if matching_month else candidates
            selected = max(pool, key=lambda c: c["max_shift_dt"] or "")

        print(
            f"\nDEBUG: Processing complete using sheet '{selected['sheet_name']}'. "
            f"Built master schedule for {len(selected['master_dict'])} employees "
            f"({selected['total_shifts']} total shifts, {selected['start_date']} to {selected['end_date']})."
        )
        print("=" * 50 + "\n")

        return selected["master_dict"], selected["start_date"], selected["end_date"]

    except Exception as e:
        print(f"DEBUG: [FATAL ERROR] An unexpected error crashed the master processor: {e}")
        return {}, "", ""
