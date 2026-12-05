from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from memory_mcp.schedule import Busy, Policy, Scheduler, lock, slot
from memory_mcp.store import MemoryStore


def utc(hour, minute=0, day=5):
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name) / 'store'
        self.store = MemoryStore(self.root, ('fixture-main-token-abcdefgh0123456789',))
        self.schedule = Scheduler(self.store)

    def set_time(self, **values):
        return self.schedule.set(**({'time': '03:00', 'timezone': 'Asia/Shanghai', 'confirmed': True,
                                     'now': utc(17)} | values))

    def test_schedule_read_write_and_no_change(self):
        self.assertEqual(self.schedule.get(now=utc(16))['source'], 'default')
        self.assertFalse((self.root / '.review').exists())
        self.assertEqual(self.set_time(confirmed=False), {'status': 'confirmation_required'})
        self.assertFalse((self.root / '.review').exists())
        saved = self.set_time()
        self.assertEqual((saved['status'], saved['next_run_at']), ('saved', '2026-12-06T03:00:00+08:00'))
        path = self.root / '.review' / 'schedule.json'
        before = path.stat().st_mtime_ns
        self.assertEqual(self.set_time(now=utc(18))['status'], 'unchanged')
        self.assertEqual(path.stat().st_mtime_ns, before)
        self.assertEqual(Scheduler(self.store).get(now=utc(18))['schedule']['timezone'], 'Asia/Shanghai')

    def test_policy_blocks_outside_window_including_delay_and_wrong_zone(self):
        self.schedule = Scheduler(self.store, Policy('Asia/Shanghai', '02:00-05:00'))
        for override in ({'time': '01:59'}, {'time': '04:59', 'random_delay_minutes': 2}, {'timezone': 'UTC'}):
            self.assertEqual(self.set_time(**override), {'status': 'outside_window'})
        for override in ({'time': '3:00'}, {'timezone': '../etc/passwd'}, {'timezone': 'Fake/Zone'},
                         {'random_delay_minutes': True}, {'random_delay_minutes': 241}, {'confirmed': 'true'}):
            self.assertEqual(self.set_time(**override), {'status': 'invalid_input'})
        self.assertEqual(self.set_time(time='04:59', random_delay_minutes=1)['status'], 'saved')

    def test_tick_catches_up_once_and_does_not_modify_archive_or_index(self):
        saved = self.store.record(request_id='r1', confirmed=True, title='样本', topic='整理', markdown='资料。')
        archive = self.store.archive_path(saved['id'], 1)
        original = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (archive, self.store.index)}
        self.set_time()
        self.assertEqual(self.schedule.tick(now=utc(18)), 'waiting')
        self.assertEqual(self.schedule.tick(now=utc(22)), 'updated')
        self.assertEqual(self.schedule.tick(now=utc(23)), 'waiting')
        self.assertEqual(self.schedule.tick(now=utc(20, day=6)), 'unchanged')
        self.assertEqual(original, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in original})

    def test_failed_run_is_retried_and_busy_does_not_write(self):
        self.set_time()
        with patch('memory_mcp.schedule.refresh_review', side_effect=OSError('fixture write failed')):
            with self.assertRaises(OSError):
                self.schedule.tick(now=utc(20))
        self.assertIsNone(self.schedule.get(now=utc(20))['last_run_at'])
        with lock(self.store):
            self.assertEqual(self.schedule.tick(now=utc(21)), 'busy')
            self.assertEqual(self.set_time(time='04:00'), {'status': 'busy'})
            with self.assertRaises(Busy):
                self.schedule.refresh()
        self.assertEqual(self.schedule.tick(now=utc(21)), 'updated')

    def test_catch_up_waits_for_next_owner_window(self):
        self.schedule = Scheduler(self.store, Policy('Asia/Shanghai', '02:00-05:00'))
        self.set_time()
        self.assertEqual(self.schedule.tick(now=utc(22)), 'waiting')
        self.assertEqual(self.schedule.get(now=utc(22))['next_run_at'], '2026-12-07T02:00:00+08:00')
        self.assertEqual(self.schedule.tick(now=utc(18, day=6)), 'updated')
        self.assertEqual(self.schedule.tick(now=utc(19, day=6)), 'waiting')

    def test_deterministic_delay_dst_and_midnight_boundaries(self):
        plan = {'time': '03:00', 'timezone': 'Asia/Shanghai', 'random_delay_minutes': 30}
        nominal = slot(plan | {'random_delay_minutes': 0}, date(2026, 12, 5), b'fixture')
        due = slot(plan, date(2026, 12, 5), b'fixture')
        self.assertEqual(slot(plan, date(2026, 12, 5), b'fixture'), due)
        self.assertIn(due - nominal, [timedelta(minutes=i) for i in range(31)])
        ny = plan | {'time': '02:30', 'timezone': 'America/New_York', 'random_delay_minutes': 0}
        self.assertEqual(slot(ny, date(2026, 3, 8), b'fixture').hour, 7)
        ny['time'] = '01:30'
        self.assertEqual(slot(ny, date(2026, 11, 1), b'fixture').hour, 5)
        self.assertEqual(self.set_time(time='23:59', random_delay_minutes=1), {'status': 'invalid_input'})
