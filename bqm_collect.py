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
from urllib.error import HTTPError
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
LATENCY_COLUMNS = ("Min Latency (ns)", "Ave Latency (ns)", "Max Latency (ns)")
REQUIRED_COLUMNS = {"Timestamp", "Sent Polls", "Lost Polls", *LATENCY_COLUMNS}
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
    value = (value or "").strip()
    if optional and not value:
        return None
    if not re.fullmatch(r"[0-9]+", value):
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
                if None in row or None in row.values():
                    raise DataError("wrong number of columns")
                stamp = row["Timestamp"].strip()
                if not re.match(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}", stamp):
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
                latency = [number(row[col], MAX_BIGINT, optional=True) for col in LATENCY_COLUMNS]
                groups[source_date].append(Reading(stamp, (sent, lost, rejected, *latency)))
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
    return sorted(candidates)


def follows(earlier, later):
    return later > earlier and (later - earlier) % INTERVAL == timedelta(0)


def resolve_day(readings, zone):
    """Keep reachable UTC times, then trace the unique sequence backwards."""
    candidates = []
    for reading in readings:
        options = utc_candidates(reading.timestamp, zone)
        if not options:
            raise DataError("timestamp falls in a skipped local hour")
        if candidates:
            options = [t for t in options if any(follows(prev, t) for prev in candidates[-1])]
            if not options:
                raise DataError("timestamps are out of order or off the 100-second cadence")
        candidates.append(options)

    samples = []
    following = None
    for reading, options in zip(reversed(readings), reversed(candidates)):
        if len(options) > 1 and following is not None:
            options = [t for t in options if follows(t, following)]
        if len(options) != 1:
            raise DataError("clock-change timestamps cannot be resolved uniquely in file order")
        following = options[0]
        samples.append((following.replace(tzinfo=None), *reading.values))
    samples.reverse()
    return samples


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
    except OSError as exc:
        raise DataError(f"thinkbroadband download failed ({type(exc).__name__})") from None


@dataclass
class Archive:
    client: object
    bucket: str

    def daily_prefix(self, monitor):
        return f"{monitor.id}/daily/"

    def daily_key(self, monitor, day):
        return f"{self.daily_prefix(monitor)}{day}.csv"

    def daily_keys(self, monitor):
        pages = self.client.get_paginator("list_objects_v2")
        for page in pages.paginate(Bucket=self.bucket, Prefix=self.daily_prefix(monitor)):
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
            "SELECT source_date, sample_count, expected_count, archive_key FROM bqm_import_days "
            "WHERE bqm_id = %s AND source_date BETWEEN %s AND %s",
            (monitor.id, monitor.collect_from, latest),
        )
        return cursor.fetchall()


def reading_changes(monitor_id, day, existing, samples):
    """Validate the combined day before writing new rows or filling missing poll counts."""
    # Disjoint exports must also agree on the start of each interval.
    first = samples[0][0]
    if any((stamp - first) % INTERVAL for stamp in existing):
        raise DataError(f"readings for {day} do not match the stored 100-second cadence")

    inserts = []
    enrichments = []
    for stamp, *values in samples:
        prior = existing.get(stamp)
        if prior is None:
            inserts.append((monitor_id, stamp, day, *values))
            continue

        # Only the rejected count may be absent from either export.
        old, new = prior[2], values[2]
        conflict = old is not None and new is not None and old != new
        if conflict or prior[:2] != values[:2] or prior[3:] != values[3:]:
            raise DataError(f"conflicting readings at {stamp.isoformat()} UTC")
        if old is None and new is not None:
            enrichments.append((new, monitor_id, stamp))
    return inserts, enrichments


def import_day(connection, monitor, day, readings, archive_key) -> bool:
    """Merge one day atomically and return whether coverage is complete."""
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
            inserts, enrichments = reading_changes(monitor.id, day, existing, samples)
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
    return count == expected


def daily_readings(raw, monitor, day):
    groups = parse_csv(raw, monitor.zone)
    if set(groups) != {day}:
        raise DataError(f"share CSV must contain only the requested date {day}")
    return groups[day]


def collect_day(connection, archive, spool_dir, monitor, day, *, archived, fetch) -> Optional[bool]:
    """Return day completeness, or None when no daily file is available."""
    key = archive.daily_key(monitor, day)
    staged = spool_dir / monitor.id / f"{day}.csv"
    has_staged = staged.is_file()
    if archived:
        LOG.debug("BQM %s %s: reading archived CSV from S3", monitor.id, day)
        raw = archive.read(key, DAILY_LIMIT)
        if has_staged and read_file(staged, DAILY_LIMIT) != raw:
            raise DataError(f"staged CSV differs from S3 archive at {key}")
    elif has_staged:
        LOG.debug("BQM %s %s: reusing the staged CSV", monitor.id, day)
        raw = read_file(staged, DAILY_LIMIT)
    elif fetch:
        LOG.debug("BQM %s %s: downloading the thinkbroadband CSV", monitor.id, day)
        raw = download(monitor.csv_url)
    else:
        return None

    readings = daily_readings(raw, monitor, day)
    if not archived:
        if not has_staged:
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
        return True

    pending = {latest - i * DAY for i in range((latest - monitor.collect_from).days + 1)}
    staged = {path.stem for path in (spool_dir / monitor.id).glob("*.csv")}
    partial = set()
    for day, count, expected, key in imported_days(connection, monitor, latest):
        if count != expected:
            partial.add(day)
            if key != archive.daily_key(monitor, day):
                continue  # A daily file can supplement a partial backfill.
        if day.isoformat() not in staged:
            pending.discard(day)

    missing = []
    failed = False
    try:
        keys = set(archive.daily_keys(monitor)) if pending else set()
    except Exception as exc:
        # Still capture yesterday to the local spool if S3 is unavailable.
        LOG.error("BQM %s could not list its S3 archives: %s", monitor.id, exc)
        keys = None
    for day in sorted(pending, reverse=True):  # Capture yesterday before the URL rolls over.
        try:
            complete = collect_day(
                connection, archive, spool_dir, monitor, day,
                archived=keys is not None and archive.daily_key(monitor, day) in keys,
                fetch=published and day == yesterday,
            )
            if complete is None:
                if keys is not None and day not in partial:
                    missing.append(day)
            elif complete:
                partial.discard(day)
            else:
                partial.add(day)
        except Exception as exc:
            LOG.error("BQM %s %s: %s", monitor.id, day, exc)
            failed = True
    if missing:
        LOG.warning("BQM %s needs backfill for unarchived dates: %s",
                    monitor.id, date_ranges(missing))
    if partial:
        LOG.warning("BQM %s has %s partial dates (latest %s); see bqm_import_days",
                    monitor.id, len(partial), max(partial))
    return keys is not None and not (failed or missing or partial)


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
            if not import_day(connection, monitor, day, readings, key):
                complete = False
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


def configured_database():
    import mysql.connector

    LOG.debug("Connecting to MySQL")
    return mysql.connector.connect(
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
    )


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
    parser.set_defaults(bqm_id=None)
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
        spool_dir = Path(os.environ["BQM_SPOOL_DIR"])
        if not spool_dir.is_absolute():
            raise DataError("BQM_SPOOL_DIR must be an absolute path")
        with run_lock(spool_dir), closing(configured_database()) as connection:
            selected = monitors(connection, args.bqm_id)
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
