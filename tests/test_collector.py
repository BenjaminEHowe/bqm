import unittest
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import bqm_collect as bqm


LONDON = ZoneInfo("Europe/London")
DAY = date(2026, 12, 15)
MONITOR = bqm.Monitor(
    "01ARZ3NDEKTSV4RRFFQ69G5FAV", "Test", "https://example.invalid", "Europe/London", DAY
)
HEADER = b"Timestamp,Sent Polls,Lost Polls,Min Latency (ns),Ave Latency (ns),Max Latency (ns)\n"
DAILY = HEADER + b"2026-12-15 00:00:00,100,0,1,2,3\n"


class ExportTests(unittest.TestCase):
    def test_daily_csv(self):
        reading, = bqm.daily_readings(DAILY, MONITOR, DAY)
        self.assertEqual(reading.values, (100, 0, None, 1, 2, 3))
        with self.assertRaisesRegex(bqm.DataError, "requested date"):
            bqm.daily_readings(DAILY, MONITOR, DAY + bqm.DAY)

    def test_invalid_rows_have_line_numbers(self):
        for row in (
            b"2026-12-15 00:00:00,1,2,1,2,3",
            b"2026-12-15 00:00:00,1,0,1,2",
            b"2026-12-15 00:00+00:00,1,0,1,2,3",
        ):
            with self.subTest(row=row), self.assertRaisesRegex(bqm.DataError, "CSV line 2"):
                bqm.parse_csv(HEADER + row, LONDON)

    def test_explicit_offset_sets_source_day(self):
        raw = HEADER + b"2026-07-01T23:00:00Z,100,100,,,\n"
        groups = bqm.parse_csv(raw, LONDON)
        readings = groups[date(2026, 7, 2)]
        self.assertEqual(bqm.resolve_day(readings, LONDON)[0][0], datetime(2026, 7, 1, 23))

    def test_clock_change_round_trip(self):
        for day, count in [(date(2026, 3, 29), 828), (DAY, 864), (date(2026, 10, 25), 900)]:
            with self.subTest(day=day):
                self.assertEqual(bqm.expected_samples(day, LONDON), count)
                start = datetime.combine(day, datetime.min.time(), LONDON).astimezone(bqm.UTC)
                times = [start + i * bqm.INTERVAL for i in range(count)]
                local = [bqm.Reading(t.astimezone(LONDON).replace(tzinfo=None, fold=0), ()) for t in times]
                resolved = bqm.resolve_day(local, LONDON)
                self.assertEqual([row[0] for row in resolved], [t.replace(tzinfo=None) for t in times])

    def test_invalid_local_times(self):
        for stamp in (datetime(2026, 3, 29, 1), datetime(2026, 10, 25, 1)):
            with self.subTest(stamp=stamp), self.assertRaises(bqm.DataError):
                bqm.resolve_day([bqm.Reading(stamp, ())], LONDON)


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.stamp = datetime(2026, 12, 15)
        self.db = Mock()
        self.cursor = self.db.cursor.return_value
        self.cursor.fetchall.side_effect = [[(MONITOR.id,)], [(self.stamp, 100, 0, None, 1, 2, 3)]]

    def test_overlap_enrichment_and_insert(self):
        values = (100, 0, 2, 1, 2, 3)
        later = self.stamp + bqm.INTERVAL
        rows = [bqm.Reading(self.stamp, values), bqm.Reading(later, values)]
        result = bqm.import_day(self.db, MONITOR, DAY, rows, "history")
        self.assertFalse(result)
        insert, update = self.cursor.executemany.call_args_list
        self.assertEqual(insert.args[1], [(MONITOR.id, later, DAY, *values)])
        self.assertEqual(update.args[1], [(2, MONITOR.id, self.stamp)])
        self.db.commit.assert_called_once()

    def test_conflicting_readings_roll_back(self):
        row = bqm.Reading(self.stamp, (100, 1, None, 1, 2, 3))
        with self.assertRaisesRegex(bqm.DataError, "conflicting"):
            bqm.import_day(self.db, MONITOR, DAY, [row], "history")
        self.db.rollback.assert_called_once()
        self.cursor.executemany.assert_not_called()

    def test_disjoint_cadence_mismatch(self):
        row = bqm.Reading(self.stamp.replace(second=1), (100, 0, None, 1, 2, 3))
        with self.assertRaisesRegex(bqm.DataError, "cadence"):
            bqm.import_day(self.db, MONITOR, DAY, [row], "history")
        self.db.rollback.assert_called_once()


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.spool = Path(directory.name)
        self.staged = self.spool / MONITOR.id / f"{DAY}.csv"
        self.archive = Mock(wraps=bqm.Archive(None, "test"))
        self.archive.daily_keys.return_value = []
        self.key = self.archive.daily_key(MONITOR, DAY)
        self.archive.put_once.return_value = None
        self.download = Mock(return_value=DAILY)

    def collect(self, now=datetime(2026, 12, 16, 0, 30, tzinfo=bqm.UTC), imports=()):
        db = Mock()
        db.cursor.return_value.fetchall.return_value = imports
        with patch.multiple(bqm, download=self.download, import_day=Mock(return_value=True)):
            return bqm.collect_monitor(db, self.archive, self.spool, MONITOR, now)

    def test_no_download_before_publication(self):
        self.assertTrue(self.collect(datetime(2026, 12, 16, 0, 29, tzinfo=bqm.UTC)))
        self.download.assert_not_called()

    def test_download_after_partial_backfill(self):
        self.assertTrue(self.collect(imports=[(DAY, 863, 864, "history")]))
        self.download.assert_called_once_with(MONITOR.csv_url)
        self.archive.put_once.assert_called_once_with(self.key, DAILY, bqm.DAILY_LIMIT)

    def test_partial_daily_is_reported_once_per_run(self):
        with self.assertLogs("bqm", "WARNING") as logs:
            self.assertFalse(self.collect(imports=[(DAY, 1, 864, self.key)]))
        self.assertIn("partial", logs.output[0])
        self.archive.daily_keys.assert_not_called()
        self.download.assert_not_called()

    def test_replay_after_partial_backfill(self):
        self.archive.daily_keys.return_value = [self.key]
        self.archive.read.return_value = DAILY
        self.assertTrue(self.collect(imports=[(DAY, 863, 864, "history")]))
        self.archive.read.assert_called_once_with(self.key, bqm.DAILY_LIMIT)
        self.download.assert_not_called()
        self.archive.put_once.assert_not_called()

    def test_retry_after_rollover_and_backfill(self):
        self.archive.put_once.side_effect = OSError("offline")
        with self.assertLogs("bqm", "ERROR"):
            self.assertFalse(self.collect())
        self.assertEqual(self.staged.read_bytes(), DAILY)

        self.archive.put_once.reset_mock(side_effect=True)
        later = datetime(2026, 12, 17, 0, 15, tzinfo=bqm.UTC)
        self.assertTrue(self.collect(later, [(DAY, 864, 864, "history")]))
        self.archive.put_once.assert_called_once_with(self.key, DAILY, bqm.DAILY_LIMIT)
        self.assertFalse(self.staged.exists())
        self.download.assert_called_once()

    def test_conflicting_archive_leaves_spool_intact(self):
        bqm.stage_file(self.staged, DAILY)
        self.archive.daily_keys.return_value = [self.key]
        self.archive.read.return_value = DAILY + b"\n"
        with self.assertLogs("bqm", "ERROR"):
            self.assertFalse(self.collect())
        self.assertEqual(self.staged.read_bytes(), DAILY)
        self.archive.put_once.assert_not_called()
        self.download.assert_not_called()
