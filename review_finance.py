"""Read the private daily snapshot without any legacy DB connection."""
from math import isfinite


def fields(row: list) -> dict:
    if len(row) > 30 and isinstance(row[30], dict):
        return row[30].get("fields") or {}
    return {}


def progress_note(row: list, day: str) -> str:
    if len(row) <= 30 or not isinstance(row[30], dict):
        return ""
    record = row[30].get("progress")
    if not isinstance(record, list) or len(record) != 4:
        return ""
    q, rate, end, fy = record
    if (q not in (1, 2, 3) or not isinstance(rate, (int, float)) or not isfinite(rate)
            or not isinstance(end, str) or not isinstance(fy, str) or not end <= day < fy):
        return ""
    return f" 営業利益進捗Q{q} {rate:.1f}%（均等按分比{rate-25*q:+.1f}pt）"


def same_close(observed, published) -> bool:
    # TiDB DECIMAL(18,4). SQLite JSON serialization can lose the last binary digits.
    return all(isinstance(v, (float, int)) and isfinite(v) and v > 0
               for v in (observed, published)) and round(observed, 4) == round(published, 4)
