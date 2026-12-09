"""Exact UTC keys for SQLite telemetry, including older ISO 8601 offset timestamps."""
from datetime import datetime, timezone


def microseconds(value):
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    utc = timezone.utc
    delta = (stamp if stamp.tzinfo else stamp.replace(tzinfo=utc)) - datetime(1970, 1, 1, tzinfo=utc)
    return (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds


def key_sql(column):
    """Only internal column names are passed. SQLite rounds fractions in julianday/strftime."""
    trimmed = f"trim({column})"
    offset = f"CASE WHEN substr({trimmed},-6,1) IN ('+','-') THEN substr({trimmed},-6) ELSE '' END"
    suffix = f"CASE WHEN substr({trimmed},-1) IN ('Z','z') THEN 1 ELSE length({offset}) END"
    digits = f"substr({trimmed},21,length({trimmed})-20-({suffix}))"
    whole = f"CASE WHEN substr({trimmed},20,1)='.' THEN substr({trimmed},1,19)||({offset}) ELSE {trimmed} END"
    fraction = f"CASE WHEN substr({trimmed},20,1)='.' THEN CAST(substr(({digits})||'000000',1,6) AS INTEGER) ELSE 0 END"
    return f"(CAST(strftime('%s',{whole}) AS INTEGER)*1000000+({fraction}))"


TELEMETRY_TIME = key_sql("timestamp_utc")
