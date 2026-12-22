"""SQLite power samples and integrated hourly energy for the Hoymiles webapp.

Raw power readings are stored once per three-minute bucket. The actual sample
time is retained for integration. Hourly energy uses fixed UTC hour boundaries
and trapezoidal integration (W * seconds / 3600), avoiding DST ambiguity.
Daily plots use Europe/Berlin calendar days. Missing samples are never zero.
"""

import math
import re
import sqlite3
import threading
import time
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULT_TIMEZONE = "Europe/Berlin"
DEFAULT_DATABASE = Path(__file__).resolve().parent / "data" / "hoymiles.db"
BUCKET_SECONDS = 180
MAX_GAP_SECONDS = 360
RAW_RETENTION_SECONDS = 48 * 3600


def _local_day_bounds(epoch, tz):
    day = datetime.fromtimestamp(epoch, tz).date()
    start = datetime.combine(day, dt_time.min, tzinfo=tz)
    end = datetime.combine(day + timedelta(days=1), dt_time.min, tzinfo=tz)
    return start.timestamp(), end.timestamp()


def _local_iso(epoch, tz):
    return datetime.fromtimestamp(epoch, tz).isoformat()


def _hour_start(epoch):
    return int(math.floor(epoch / 3600) * 3600)


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_iso_date(value, name):
    """Parse a strict ISO 'YYYY-MM-DD' string, raising ValueError otherwise."""
    if not isinstance(value, str) or not _ISO_DATE_RE.match(value):
        raise ValueError("%s must be an ISO date in YYYY-MM-DD format" % name)
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(
            "%s must be a valid ISO date in YYYY-MM-DD format: %r" % (name, value)
        ) from None


def _local_midnight_epoch(day, tz):
    return datetime.combine(day, dt_time.min, tzinfo=tz).timestamp()


class ProductionStore:
    """Thread-safe SQLite store; one connection shared by web and sampler."""

    def __init__(self, database_path=None, *, raw_retention_seconds=RAW_RETENTION_SECONDS,
                 clock=time.time):
        self.database_path = Path(database_path or DEFAULT_DATABASE)
        self.raw_retention_seconds = raw_retention_seconds
        self.clock = clock
        self._lock = threading.RLock()
        self._closed = False
        if self.database_path != Path(":memory:"):
            self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.database_path), check_same_thread=False, isolation_level=None
        )
        with self._lock:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS production_samples (
                    timestamp_utc REAL PRIMARY KEY,
                    power_w REAL NOT NULL,
                    daily_energy_wh INTEGER,
                    sampled_at_utc REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS production_hourly (
                    hour_start_utc INTEGER PRIMARY KEY,
                    energy_wh REAL NOT NULL,
                    coverage_seconds INTEGER NOT NULL,
                    sample_count INTEGER NOT NULL,
                    updated_at_utc REAL NOT NULL,
                    raw_retained INTEGER NOT NULL DEFAULT 1
                );
            """)
            columns = {row[1] for row in self._conn.execute(
                "PRAGMA table_info(production_hourly)")}
            if "raw_retained" not in columns:
                self._conn.execute(
                    "ALTER TABLE production_hourly"
                    " ADD COLUMN raw_retained INTEGER NOT NULL DEFAULT 1"
                )

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def record(self, power_w, daily_energy_wh=None, epoch=None, *, sampled_at_utc=None):
        """Insert the first successful reading in a three-minute bucket."""
        if power_w is None or isinstance(power_w, bool):
            raise ValueError("power_w must be a finite number")
        try:
            power_w = float(power_w)
        except (TypeError, ValueError):
            raise ValueError("power_w must be a finite number") from None
        if not math.isfinite(power_w):
            raise ValueError("power_w must be a finite number")
        epoch = float(self.clock() if epoch is None else epoch)
        sampled = float(epoch if sampled_at_utc is None else sampled_at_utc)
        bucket = float(math.floor(epoch / BUCKET_SECONDS) * BUCKET_SECONDS)
        daily = None if daily_energy_wh is None else int(daily_energy_wh)
        with self._lock:
            self._conn.execute(
                "INSERT INTO production_samples"
                " (timestamp_utc, power_w, daily_energy_wh, sampled_at_utc)"
                " VALUES (?, ?, ?, ?) ON CONFLICT(timestamp_utc) DO NOTHING",
                (bucket, power_w, daily, sampled),
            )
        return int(bucket)

    def record_reading(self, power_w_or_reading, *args, daily_energy_wh=None,
                       epoch=None, timestamp_epoch=None, sampled_at_utc=None):
        """Accept record_reading(reading, epoch) or (power, daily, epoch)."""
        if isinstance(power_w_or_reading, dict):
            reading = power_w_or_reading
            if args:
                epoch = args[0]
            return self.record(
                reading["power_w"], reading.get("daily_energy_wh"),
                epoch if epoch is not None else timestamp_epoch,
                sampled_at_utc=sampled_at_utc,
            )
        if args:
            daily_energy_wh = args[0]
        if len(args) >= 2:
            epoch = args[1]
        return self.record(
            power_w_or_reading, daily_energy_wh,
            epoch if epoch is not None else timestamp_epoch,
            sampled_at_utc=sampled_at_utc,
        )

    def day_series(self, epoch=None, tz="Europe/Berlin"):
        """Return raw three-minute buckets in the containing Berlin day."""
        tzinfo = ZoneInfo(tz)
        epoch = float(self.clock() if epoch is None else epoch)
        start, end = _local_day_bounds(epoch, tzinfo)
        with self._lock:
            rows = self._conn.execute(
                "SELECT timestamp_utc, power_w, daily_energy_wh, sampled_at_utc"
                " FROM production_samples WHERE timestamp_utc >= ? AND timestamp_utc < ?"
                " ORDER BY timestamp_utc", (start, end),
            ).fetchall()
        return [{
            "timestamp": bucket, "timestamp_utc": bucket,
            "bucket_start": bucket, "bucket_start_utc": bucket,
            "timestamp_iso": _local_iso(bucket, tzinfo),
            "local_timestamp": _local_iso(bucket, tzinfo),
            "bucket_start_iso": _local_iso(bucket, tzinfo),
            "power_w": power, "daily_energy_wh": daily,
            "sampled_at_utc": sampled,
        } for bucket, power, daily, sampled in rows]

    def hourly_history(self, *, tz="Europe/Berlin", limit=None,
                       start_date=None, end_date=None):
        """Return saved hourly energy, optionally limited to the newest hours.

        ``start_date``/``end_date`` are inclusive ISO 'YYYY-MM-DD' calendar
        dates in ``tz``. A row is included when its fixed UTC hour start
        falls in [local start_date midnight, local end_date+1day midnight),
        so DST days correctly contain 23 or 25 UTC hours. Either bound may
        be given alone. Malformed dates and start_date > end_date raise
        ValueError. ``limit`` selects the newest hours within any date range.
        """
        tzinfo = ZoneInfo(tz)
        start = _parse_iso_date(start_date, "start_date") if start_date is not None else None
        end = _parse_iso_date(end_date, "end_date") if end_date is not None else None
        if start is not None and end is not None and start > end:
            raise ValueError("start_date must not be after end_date")
        conditions = []
        params = []
        if start is not None:
            conditions.append("hour_start_utc >= ?")
            params.append(_local_midnight_epoch(start, tzinfo))
        if end is not None:
            conditions.append("hour_start_utc < ?")
            params.append(_local_midnight_epoch(end + timedelta(days=1), tzinfo))
        base = ("SELECT hour_start_utc, energy_wh, coverage_seconds,"
                " sample_count, updated_at_utc FROM production_hourly")
        if conditions:
            base += " WHERE " + " AND ".join(conditions)
        if limit is None:
            query = base + " ORDER BY hour_start_utc"
            query_params = tuple(params)
        else:
            limit = int(limit)
            if limit < 0:
                raise ValueError("limit must not be negative")
            query = ("SELECT * FROM (%s ORDER BY hour_start_utc DESC LIMIT ?)"
                     " ORDER BY hour_start_utc" % base)
            query_params = tuple(params) + (limit,)
        with self._lock:
            rows = self._conn.execute(query, query_params).fetchall()
        return [{
            "hour_start": row[0], "hour_start_utc": row[0],
            "hour_start_iso": _local_iso(row[0], tzinfo),
            "energy_wh": row[1], "coverage_seconds": row[2],
            "sample_count": row[3], "updated_at_utc": row[4],
        } for row in rows]

    def history_bounds(self, tz="Europe/Berlin"):
        """Return (earliest, latest) local ISO dates in production_hourly.

        Dates are derived from the earliest/latest fixed UTC hour starts
        converted to local calendar dates in ``tz``. Returns (None, None)
        when the hourly history is empty.
        """
        tzinfo = ZoneInfo(tz)
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(hour_start_utc), MAX(hour_start_utc)"
                " FROM production_hourly"
            ).fetchone()
        if row is None or row[0] is None or row[1] is None:
            return (None, None)
        return (
            datetime.fromtimestamp(row[0], tzinfo).date().isoformat(),
            datetime.fromtimestamp(row[1], tzinfo).date().isoformat(),
        )

    def rollup_closed_hours(self, now=None, *, epoch=None, tz="Europe/Berlin"):
        """Atomically integrate closed UTC hours from available raw samples.

        Rows are provisional until their raw samples are pruned. A late closing
        sample can therefore correct an hour; after pruning, history is final.
        The store lock covers reading, integration, and writing so concurrent
        HTTP/sampler calls cannot miss a sample or duplicate integration.
        """
        if now is None:
            now = epoch
        now = float(self.clock() if now is None else now)
        with self._lock:
            rows = self._conn.execute(
                "SELECT sampled_at_utc, power_w FROM production_samples"
                " WHERE sampled_at_utc <= ? ORDER BY sampled_at_utc", (now,),
            ).fetchall()
            if not rows:
                return []
            finalized = {r[0] for r in self._conn.execute(
                "SELECT hour_start_utc FROM production_hourly WHERE raw_retained=0")}
            candidates = {_hour_start(ts) for ts, _ in rows
                          if _hour_start(ts) + 3600 <= now
                          and _hour_start(ts) not in finalized}
            if not candidates:
                return []
            counts = {hour: 0 for hour in candidates}
            for ts, _ in rows:
                hour = _hour_start(ts)
                if hour in counts:
                    counts[hour] += 1
            energy = {hour: 0.0 for hour in candidates}
            coverage = {hour: 0 for hour in candidates}

            for (t0, p0), (t1, p1) in zip(rows, rows[1:]):
                duration = t1 - t0
                if duration <= 0 or duration > MAX_GAP_SECONDS:
                    continue
                cursor, power = t0, p0
                while cursor < t1:
                    hour = _hour_start(cursor)
                    end = min(t1, hour + 3600)
                    end_power = p0 + (p1 - p0) * ((end - t0) / duration)
                    if hour in candidates:
                        energy[hour] += (power + end_power) / 2 * (end - cursor) / 3600
                        coverage[hour] += round(end - cursor)
                    cursor, power = end, end_power

            writes = [(hour, energy[hour], coverage[hour], counts[hour], now, 1)
                      for hour in sorted(candidates) if coverage[hour] > 0]
            if not writes:
                return []
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.executemany(
                    "INSERT INTO production_hourly VALUES (?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(hour_start_utc) DO UPDATE SET"
                    " energy_wh=excluded.energy_wh,"
                    " coverage_seconds=excluded.coverage_seconds,"
                    " sample_count=excluded.sample_count,"
                    " updated_at_utc=excluded.updated_at_utc,"
                    " raw_retained=excluded.raw_retained"
                    " WHERE production_hourly.raw_retained=1", writes,
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            return [row[0] for row in writes]

    def prune_raw_samples(self, now=None, *, retention_seconds=None, tz="Europe/Berlin"):
        """Roll up, then atomically prune old raw rows and finalize their hours.

        Isolated samples with no integrable interval are discarded after the
        retention window without inventing a zero-energy hourly row. Once raw
        rows are removed, the corresponding hourly history becomes immutable.
        """
        now = float(self.clock() if now is None else now)
        retention = self.raw_retention_seconds if retention_seconds is None else retention_seconds
        cutoff = now - float(retention)
        with self._lock:
            self.rollup_closed_hours(now, tz=tz)
            rows = self._conn.execute(
                "SELECT timestamp_utc, sampled_at_utc FROM production_samples"
                " WHERE timestamp_utc < ?", (cutoff,),
            ).fetchall()
            # Backfilled old-epoch records after pruning are not supported.
            stale = [bucket for bucket, sampled in rows
                     if _hour_start(sampled) + 3600 <= now]
            if not stale:
                return 0
            hours = {_hour_start(sampled) for _, sampled in rows
                     if _hour_start(sampled) + 3600 <= now}
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.executemany(
                    "DELETE FROM production_samples WHERE timestamp_utc = ?",
                    [(bucket,) for bucket in stale],
                )
                self._conn.executemany(
                    "UPDATE production_hourly SET raw_retained=0"
                    " WHERE hour_start_utc=? AND raw_retained=1",
                    [(hour,) for hour in hours],
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            return len(stale)
