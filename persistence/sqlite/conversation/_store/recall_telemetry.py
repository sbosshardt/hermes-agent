"""Prepare and apply a bounded direct-store auto-recall counter update."""
from typing import NamedTuple


class RecallDelta(NamedTuple):
    attempts: int
    failures: int
    latency: int | None


def _nonnegative_int(value) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def recall_delta(attempts, failures, latency_ms) -> RecallDelta | None:
    if isinstance(attempts, (int, float)) and attempts < 0:
        return None
    count = _nonnegative_int(attempts)
    failed = _nonnegative_int(failures)
    if not count:
        count = max(failed, int(latency_ms is not None))
    if not count:
        return None
    latency = None if latency_ms is None else _nonnegative_int(latency_ms)
    return RecallDelta(count, min(count, failed), latency)


def write_recall_delta(conn, session_id: str, delta: RecallDelta) -> int:
    """Update an existing row. The caller owns the transaction and settlement."""
    count, failed, latency = delta
    return conn.execute(
        """UPDATE sessions SET
           auto_recall_attempt_count = auto_recall_attempt_count + ?,
           auto_recall_success_count = auto_recall_success_count + ?,
           auto_recall_failure_count = auto_recall_failure_count + ?,
           auto_recall_total_latency_ms = auto_recall_total_latency_ms + COALESCE(?, 0),
           auto_recall_min_latency_ms = CASE WHEN ? IS NULL THEN auto_recall_min_latency_ms
               WHEN auto_recall_min_latency_ms IS NULL THEN ?
               ELSE MIN(auto_recall_min_latency_ms, ?) END,
           auto_recall_max_latency_ms = CASE WHEN ? IS NULL THEN auto_recall_max_latency_ms
               WHEN auto_recall_max_latency_ms IS NULL THEN ?
               ELSE MAX(auto_recall_max_latency_ms, ?) END
           WHERE id = ?""",
        (count, count - failed, failed, latency, latency, latency, latency,
         latency, latency, latency, session_id),
    ).rowcount
