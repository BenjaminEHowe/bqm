#!/usr/bin/env python3
"""Archive thinkbroadband BQM exports to S3 and import them into MySQL."""

import argparse
import base64
import csv
import fcntl
import hashlib
import io
import logging
import os
import re
import secrets
import tempfile
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from time import time_ns
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

UTC = timezone.utc
DAY = timedelta(days=1)
INTERVAL = timedelta(seconds=100)
DAILY_LIMIT = 2 * 1024 * 1024
HISTORY_LIMIT = 64 * 1024 * 1024
MAX_INT = 2**32 - 1
MAX_BIGINT = 2**64 - 1
ULID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
ULID_PATTERN = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}", re.ASCII | re.IGNORECASE)
REQUIRED_COLUMNS = {
    "Timestamp", "Sent Polls", "Lost Polls", "Min Latency (ns)",
    "Ave Latency (ns)", "Max Latency (ns)",
}
SAMPLE_COLUMNS = (
    "sent_polls, lost_polls, rejected_polls, min_latency_ns, "
    "avg_latency_ns, max_latency_ns"
)
LOG = logging.getLogger("bqm")


class DataError(ValueError):
    pass


class CollectorBusy(Exception):
    pass


@dataclass(frozen=True)
class Monitor:
    id: str
    name: str
    csv_url: str
    source_timezone: str
    collect_from: date

    @property
    def zone(self):
        return ZoneInfo(self.source_timezone)


@dataclass(frozen=True)
class Reading:
    timestamp: datetime
    values: tuple[Optional[int], ...]


def new_ulid():
    timestamp_ms = time_ns() // 1_000_000
    value = (timestamp_ms << 80) | secrets.randbits(80)
    return "".join(ULID_ALPHABET[(value >> shift) & 31] for shift in range(125, -1, -5))


def ulid_argument(value):
    if ULID_PATTERN.fullmatch(value) is None:
        raise argparse.ArgumentTypeError("expected a 26-character ULID")
    return value.upper()


def number(value, maximum, *, optional=False):
    if optional and (value is None or not value.strip()):
        return None
    if not value or not re.fullmatch(r"[0-9]+", value.strip()):
        raise DataError("expected a nonnegative integer")
    result = int(value)
    if result > maximum:
        raise DataError("number exceeds the database column range")
    return result


def parse_csv(raw, zone):
    """Group rows by export date while retaining the original row order."""
    groups = defaultdict(list)
    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        headers = reader.fieldnames or []
        if len(headers) != len(set(headers)) or not REQUIRED_COLUMNS.issubset(headers):
            raise DataError("unexpected CSV headers")
        for row in reader:
            try:
                if None in row or any(value is None for value in row.values()):
                    raise DataError("wrong number of columns")
                stamp = row["Timestamp"].strip()
                if len(stamp) < 19 or stamp[10] not in " T":
                    raise DataError("expected an ISO timestamp with seconds")
                if stamp.endswith("Z"):
                    stamp = stamp[:-1] + "+00:00"
                stamp = datetime.fromisoformat(stamp)
                source_date = (stamp.astimezone(zone) if stamp.tzinfo else stamp).date()

                sent = number(row["Sent Polls"], MAX_INT)
                lost = number(row["Lost Polls"], MAX_INT)
                rejected = number(row.get("Rejected Polls"), MAX_INT, optional=True)
                if lost > sent:
                    raise DataError("lost polls exceed sent polls")
                minimum, average, maximum = (
                    number(row[column], MAX_BIGINT, optional=True)
                    for column in ("Min Latency (ns)", "Ave Latency (ns)", "Max Latency (ns)")
                )
                groups[source_date].append(
                    Reading(stamp, (sent, lost, rejected, minimum, average, maximum))
                )
            except ValueError as exc:
                raise DataError(f"CSV line {reader.line_num}: {exc}") from exc
    except (UnicodeDecodeError, csv.Error) as exc:
        raise DataError(f"invalid CSV: {exc}") from exc
    if not groups:
        raise DataError("CSV has no readings")
    return groups


def utc_candidates(stamp, zone):
    if stamp.tzinfo:
        return (stamp.astimezone(UTC),)
    candidates = set()
    for fold in (0, 1):
        aware = stamp.replace(tzinfo=zone, fold=fold)
        instant = aware.astimezone(UTC)
        if instant.astimezone(zone).replace(tzinfo=None) == stamp:
            candidates.add(instant)
    return tuple(sorted(candidates))


def resolve_day(readings, zone):
    """Find the unique chronological sequence through any repeated local hour."""
    candidates = [utc_candidates(reading.timestamp, zone) for reading in readings]
    if any(not options for options in candidates):
        raise DataError("timestamp falls in a skipped local hour")
    if all(len(options) == 1 for options in candidates):
        times = [options[0] for options in candidates]
        if any(right <= left or (right - left) % INTERVAL for left, right in zip(times, times[1:])):
            raise DataError("timestamps are out of order or off the 100-second cadence")
    else:
        # Each layer records the number of paths (capped at two) to an instant
        # and the predecessor to follow when that path is unique.
        layers = [{instant: (1, None) for instant in candidates[0]}]
        for options in candidates[1:]:
            layer = {}
            for instant in options:
                parents = [
                    previous for previous in layers[-1]
                    if instant > previous and (instant - previous) % INTERVAL == timedelta(0)
                ]
                if parents:
                    count = min(2, sum(layers[-1][parent][0] for parent in parents))
                    layer[instant] = (count, parents[0] if count == 1 else None)
            layers.append(layer)
        if sum(count for count, _ in layers[-1].values()) != 1:
            raise DataError("clock-change timestamps cannot be resolved uniquely in file order")
        instant = next(iter(layers[-1]))
        times = []
        for layer in reversed(layers):
            times.append(instant)
            _, instant = layer[instant]
        times.reverse()
    return [(instant.replace(tzinfo=None), *reading.values)
            for instant, reading in zip(times, readings)]


def expected_samples(day, zone):
    start = datetime.combine(day, time.min, zone).astimezone(UTC)
    end = datetime.combine(day + DAY, time.min, zone).astimezone(UTC)
    return (end - start) // INTERVAL


def checked_read(stream, limit):
    raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise DataError(f"file exceeds the {limit // (1024 * 1024)} MiB limit")
    return raw


def read_file(path, limit):
    with path.open("rb") as stream:
        return checked_read(stream, limit)


def stage_file(path, raw):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def download(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in {
        "www.thinkbroadband.com", "thinkbroadband.com",
    }:
        raise DataError("configure an HTTPS thinkbroadband CSV share URL")
    request = Request(url, headers={"User-Agent": "BQM archive collector"})
    try:
        with urlopen(request, timeout=30) as response:
            return checked_read(response, DAILY_LIMIT)
    except HTTPError as exc:
        raise DataError(f"thinkbroadband returned HTTP {exc.code}") from None
    except (URLError, TimeoutError, OSError) as exc:
        raise DataError(f"thinkbroadband download failed ({type(exc).__name__})") from None


class Archive:
    def __init__(self, client, bucket):
        self.client = client
        self.bucket = bucket

    def daily_directory(self, monitor):
        return f"{monitor.id}/daily/"

    def daily_key(self, monitor, day):
        return f"{self.daily_directory(monitor)}{day.isoformat()}.csv"

    def daily_keys(self, monitor):
        pages = self.client.get_paginator("list_objects_v2")
        for page in pages.paginate(Bucket=self.bucket, Prefix=self.daily_directory(monitor)):
            for item in page.get("Contents", []):
                yield item["Key"]

    def read(self, key, limit):
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        with closing(response["Body"]) as stream:
            return checked_read(stream, limit)

    def put_once(self, key, raw, limit):
        from botocore.exceptions import ClientError

        checksum = base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii")
        try:
            self.client.put_object(
                Bucket=self.bucket, Key=key, Body=raw, ContentType="text/csv",
                IfNoneMatch="*", ChecksumSHA256=checksum,
            )
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
            if self.read(key, limit) != raw:
                raise DataError(f"S3 already contains different bytes at {key}") from None


def monitors(connection, monitor_id=None):
    with closing(connection.cursor()) as cursor:
        sql = "SELECT id, name, csv_url, source_timezone, collect_from FROM bqms"
        if monitor_id is None:
            cursor.execute(sql + " WHERE enabled = TRUE ORDER BY id")
        else:
            cursor.execute(sql + " WHERE id = %s", (monitor_id,))
        rows = cursor.fetchall()
        for id_, *_ in rows:
            if not isinstance(id_, str) or ULID_PATTERN.fullmatch(id_) is None or id_ != id_.upper():
                raise DataError("configured BQM IDs must be uppercase ULIDs; use new-id to generate one")
        return [Monitor(*row) for row in rows]


def imported_days(connection, monitor, latest):
    with closing(connection.cursor()) as cursor:
        cursor.execute(
            "SELECT source_date, sample_count, expected_count FROM bqm_import_days "
            "WHERE bqm_id = %s AND source_date BETWEEN %s AND %s",
            (monitor.id, monitor.collect_from, latest),
        )
        return {day: (count, expected) for day, count, expected in cursor.fetchall()}


def import_day(connection, monitor, day, readings, archive_key):
    samples = resolve_day(readings, monitor.zone)
    expected = expected_samples(day, monitor.zone)
    LOG.debug("BQM %s %s: importing readings into MySQL", monitor.id, day)
    connection.start_transaction()
    try:
        with closing(connection.cursor()) as cursor:
            # Serialize imports for this BQM, including imports on another host.
            cursor.execute("SELECT id FROM bqms WHERE id = %s FOR UPDATE", (monitor.id,))
            cursor.fetchall()
            cursor.execute(
                f"SELECT sampled_at_utc, {SAMPLE_COLUMNS} FROM bqm_readings "
                "WHERE bqm_id = %s AND source_date = %s",
                (monitor.id, day),
            )
            existing = {stamp: values for stamp, *values in cursor.fetchall()}
            inserts = []
            enrichments = []
            for stamp, *values in samples:
                if stamp not in existing:
                    inserts.append((monitor.id, stamp, day, *values))
                    continue
                prior = existing[stamp]
                if (prior[:2] != values[:2] or prior[3:] != values[3:]
                        or (prior[2] is not None and values[2] is not None
                            and prior[2] != values[2])):
                    raise DataError(f"conflicting readings at {stamp.isoformat()} UTC")
                if prior[2] is None and values[2] is not None:
                    enrichments.append((values[2], monitor.id, stamp))
            count = len(existing) + len(inserts)
            if count > expected:
                raise DataError(f"{count} distinct readings exceed {expected} expected for {day}")
            if inserts:
                cursor.executemany(
                    f"INSERT INTO bqm_readings (bqm_id, sampled_at_utc, source_date, {SAMPLE_COLUMNS}) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    inserts,
                )
            if enrichments:
                cursor.executemany(
                    "UPDATE bqm_readings SET rejected_polls = %s "
                    "WHERE bqm_id = %s AND sampled_at_utc = %s",
                    enrichments,
                )
            cursor.execute(
                "INSERT INTO bqm_import_days "
                "(bqm_id, source_date, sample_count, expected_count, archive_key, imported_at_utc) "
                "VALUES (%s, %s, %s, %s, %s, UTC_TIMESTAMP()) "
                "ON DUPLICATE KEY UPDATE sample_count = %s, expected_count = %s, "
                "archive_key = %s, imported_at_utc = UTC_TIMESTAMP()",
                (monitor.id, day, count, expected, archive_key, count, expected, archive_key),
            )
        connection.commit()
    except BaseException:
        try:
            connection.rollback()
        except Exception as exc:
            LOG.warning("BQM %s %s: MySQL rollback failed: %s", monitor.id, day, exc)
        raise
    LOG.info("BQM %s %s imported %s/%s readings", monitor.id, day, count, expected)
    return count, expected


def daily_readings(raw, monitor, day):
    groups = parse_csv(raw, monitor.zone)
    if set(groups) != {day}:
        raise DataError(f"share CSV must contain only the requested date {day}")
    return groups[day]


def collect_day(connection, archive, spool_dir, monitor, day, *, archived, fetch):
    key = archive.daily_key(monitor, day)
    staged = spool_dir / monitor.id / f"{day.isoformat()}.csv"
    if archived:
        LOG.debug("BQM %s %s: reading archived CSV from S3", monitor.id, day)
        raw = archive.read(key, DAILY_LIMIT)
        if staged.is_file() and read_file(staged, DAILY_LIMIT) != raw:
            raise DataError(f"staged CSV differs from S3 archive at {key}")
        readings = daily_readings(raw, monitor, day)
    else:
        if staged.is_file():
            LOG.debug("BQM %s %s: reusing the staged CSV", monitor.id, day)
            raw = read_file(staged, DAILY_LIMIT)
        elif fetch:
            LOG.debug("BQM %s %s: downloading the thinkbroadband CSV", monitor.id, day)
            raw = download(monitor.csv_url)
        else:
            return None
        readings = daily_readings(raw, monitor, day)
        if not staged.is_file():
            stage_file(staged, raw)
        LOG.debug("BQM %s %s: uploading the original CSV to S3", monitor.id, day)
        archive.put_once(key, raw, DAILY_LIMIT)
    staged.unlink(missing_ok=True)
    return import_day(connection, monitor, day, readings, key)


def collect_monitor(connection, archive, spool_dir, monitor, now):
    # The rolling share URL and publication schedule are UK-local.
    uk_now = now.astimezone(ZoneInfo("Europe/London"))
    yesterday = uk_now.date() - DAY
    published = uk_now.time() >= time(0, 30)
    latest = yesterday if published else yesterday - DAY
    if latest < monitor.collect_from:
        LOG.debug("BQM %s: collection starts on %s", monitor.id, monitor.collect_from)
        return True
    LOG.debug("BQM %s: checking MySQL for imports through %s", monitor.id, latest)
    known = imported_days(connection, monitor, latest)
    # Handle yesterday first while the rolling URL still points at it.
    days = [latest - offset * DAY for offset in range((latest - monitor.collect_from).days + 1)]
    pending = [day for day in days if day not in known]
    missing = []
    failed = False
    try:
        if pending:
            LOG.debug("BQM %s: listing S3 archives for %s pending dates", monitor.id, len(pending))
        keys = set(archive.daily_keys(monitor)) if pending else set()
        listed = True
    except Exception as exc:
        # Still capture yesterday to the local spool if S3 is unavailable.
        LOG.error("BQM %s could not list its S3 archives: %s", monitor.id, exc)
        keys = set()
        listed = False
        failed = True
    for day in pending:
        try:
            result = collect_day(
                connection, archive, spool_dir, monitor, day,
                archived=archive.daily_key(monitor, day) in keys,
                fetch=published and day == yesterday,
            )
            if result is None and listed:
                missing.append(day)
            elif result is not None:
                known[day] = result
        except Exception as exc:
            LOG.error("BQM %s %s: %s", monitor.id, day, exc)
            failed = True
    if missing:
        LOG.warning("BQM %s needs backfill for unarchived dates: %s",
                    monitor.id, date_ranges(missing))
    partial = [day for day, (count, expected) in known.items() if count < expected]
    if partial:
        LOG.warning("BQM %s has %s partial dates (latest %s); see bqm_import_days",
                    monitor.id, len(partial), max(partial))
    return not (failed or missing or partial)


def date_ranges(days):
    ranges = []
    for day in sorted(days):
        if ranges and ranges[-1][1] + DAY == day:
            ranges[-1] = (ranges[-1][0], day)
        else:
            ranges.append((day, day))
    return ", ".join(str(start) if start == end else f"{start} through {end}"
                     for start, end in ranges)


def backfill(connection, archive, monitor, path):
    raw = read_file(path, HISTORY_LIMIT)
    groups = parse_csv(raw, monitor.zone)
    digest = hashlib.sha256(raw).hexdigest()
    key = f"{monitor.id}/backfill/{digest}.csv"
    LOG.debug("BQM %s: uploading the original history CSV to S3", monitor.id)
    archive.put_once(key, raw, HISTORY_LIMIT)
    LOG.info("BQM %s history archived at %s", monitor.id, key)
    complete = True
    for day, readings in sorted(groups.items()):
        try:
            count, expected = import_day(connection, monitor, day, readings, key)
            complete &= count == expected
        except Exception as exc:
            LOG.error("BQM %s backfill for %s: %s", monitor.id, day, exc)
            complete = False
    return complete


@contextmanager
def run_lock(spool_dir):
    spool_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (spool_dir / "collector.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CollectorBusy from exc
        yield


def configured_archive():
    import boto3
    from botocore.config import Config

    addressing_style = os.environ.get("BQM_S3_ADDRESSING_STYLE", "auto")
    if addressing_style not in {"auto", "path", "virtual"}:
        raise DataError("BQM_S3_ADDRESSING_STYLE must be auto, path, or virtual")
    return Archive(
        boto3.client(
            "s3",
            endpoint_url=os.environ.get("BQM_S3_ENDPOINT_URL") or None,
            config=Config(
                s3={"addressing_style": addressing_style},
                retries={"mode": "standard", "total_max_attempts": 4},
                connect_timeout=10,
                read_timeout=30,
            ),
        ),
        os.environ["BQM_S3_BUCKET"],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verbose", action="store_true", help="show step-by-step collector logs")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("collect", help="collect yesterday and replay pending daily archives")
    commands.add_parser("new-id", help="print a new monitor ULID")
    history = commands.add_parser("backfill", help="archive and import a downloaded history CSV")
    history.add_argument("bqm_id", type=ulid_argument)
    history.add_argument("csv", type=Path)
    args = parser.parse_args()
    if args.command == "new-id":
        print(new_ulid())
        return 0
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    LOG.setLevel(logging.DEBUG if args.verbose else logging.INFO)

    try:
        LOG.debug("Starting BQM %s", args.command)
        import mysql.connector

        spool_dir = Path(os.environ["BQM_SPOOL_DIR"])
        if not spool_dir.is_absolute():
            raise DataError("BQM_SPOOL_DIR must be an absolute path")
        with run_lock(spool_dir):
            LOG.debug("Connecting to MySQL")
            with closing(mysql.connector.connect(
                host=os.environ.get("BQM_DB_HOST", "localhost"),
                port=int(os.environ.get("BQM_DB_PORT", "3306")),
                unix_socket=os.environ.get("BQM_DB_SOCKET"),
                user=os.environ["BQM_DB_USER"],
                password=os.environ["BQM_DB_PASSWORD"],
                database=os.environ["BQM_DB_NAME"],
                autocommit=True,
                connection_timeout=10,
                read_timeout=30,
                write_timeout=30,
            )) as connection:
                LOG.debug("Reading BQM settings from MySQL")
                selected = monitors(connection, args.bqm_id if args.command == "backfill" else None)
                if not selected:
                    if args.command == "backfill":
                        raise DataError(f"unknown BQM id {args.bqm_id}")
                    LOG.info("No enabled BQMs")
                    return 0
                LOG.debug("Initializing the S3 client")
                archive = configured_archive()
                if args.command == "backfill":
                    return 0 if backfill(connection, archive, selected[0], args.csv) else 1
                success = True
                now = datetime.now(UTC)
                for monitor in selected:
                    try:
                        success &= collect_monitor(connection, archive, spool_dir, monitor, now)
                    except Exception as exc:
                        LOG.error("BQM %s: %s", monitor.id, exc)
                        success = False
                LOG.debug("Collection finished for %s BQMs, exit status %s", len(selected), 0 if success else 1)
                return 0 if success else 1
    except CollectorBusy:
        if args.command == "collect":
            LOG.info("collector already running")
            return 0
        LOG.error("collector already running; retry when it finishes")
        return 1
    except Exception as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
