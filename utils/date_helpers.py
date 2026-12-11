from datetime import datetime

import jdatetime


def shamsi_to_gregorian(shamsi_str):
    """Converts a Shamsi date string (YYYY/MM/DD) to standard Gregorian (YYYY-MM-DD)."""
    if not shamsi_str or str(shamsi_str).strip() == '':
        return None
    try:
        parts = str(shamsi_str).split('/')
        if len(parts) == 3:
            y = int(parts[0])
            m = int(parts[1])
            d = int(parts[2])
            
            # Fix legacy system dates where month or day is '00'
            if m == 0: m = 1
            if d == 0: d = 1
            
            jdate = jdatetime.date(y, m, d)
            return jdate.togregorian().strftime('%Y-%m-%d')
    except Exception:
        # If it still fails (e.g. 1388/02/32), silently return NULL instead of spamming the console
        pass
        
    return None


def _shamsi_day_exists(year, month, day):
    try:
        jdatetime.date(year, month, day)
        return True
    except Exception:
        return False


def repair_shamsi_end_date(shamsi_str):
    """Return a real Shamsi YYYY/MM/DD, clamping days that do not exist.

    Months 7–11 never have day 31, so 31 becomes 30. Esfand 30/31 becomes
    30 in a leap year and 29 otherwise. Anything still not a real date
    returns None. Year 1499 is left as-is when the day itself is real.
    """
    if shamsi_str is None:
        return None
    text = str(shamsi_str).strip()
    if not text:
        return None
    text = text.split()[0]
    parts = text.split('/')
    if len(parts) != 3:
        return None
    try:
        year, month, day = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None
    if not (1300 <= year <= 1499 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    if 7 <= month <= 11 and day == 31:
        day = 30
    elif month == 12 and day in (30, 31):
        day = 30 if _shamsi_day_exists(year, 12, 30) else 29
    if not _shamsi_day_exists(year, month, day):
        return None
    return f"{year:04d}/{month:02d}/{day:02d}"


def shamsi_end_to_gregorian(shamsi_str):
    """Gregorian YYYY-MM-DD for a training/relative end date, or None."""
    repaired = repair_shamsi_end_date(shamsi_str)
    if repaired is None:
        return None
    return shamsi_to_gregorian(repaired)


def gregorian_to_shamsi_year_month(value):
    """Gregorian date (datetime, date, or YYYY-MM-DD) to Shamsi YYYYMM. None if empty."""
    if value is None:
        return None
    if isinstance(value, float) and value != value:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            value = datetime.strptime(text[:10], '%Y-%m-%d').date()
        except ValueError:
            return None
    elif isinstance(value, datetime):
        value = value.date()
    elif hasattr(value, 'to_pydatetime'):
        value = value.to_pydatetime().date()
    try:
        shamsi = jdatetime.date.fromgregorian(date=value)
    except (TypeError, ValueError):
        return None
    return shamsi.year * 100 + shamsi.month


def months_between(start_date_str, end_date_str):
    """Whole months between two Gregorian YYYY-MM-DD strings. Returns None if either is invalid."""
    if not start_date_str or not end_date_str:
        return None
    try:
        start = datetime.strptime(str(start_date_str), '%Y-%m-%d').date()
        end = datetime.strptime(str(end_date_str), '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None

    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day < start.day:
        months -= 1
    return max(months, 0)


def days_between(start_date_str, end_date_str):
    """Whole days between two Gregorian YYYY-MM-DD strings. Returns None if either is invalid."""
    if not start_date_str or not end_date_str:
        return None
    try:
        start = datetime.strptime(str(start_date_str), '%Y-%m-%d').date()
        end = datetime.strptime(str(end_date_str), '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None
    return max((end - start).days, 0)