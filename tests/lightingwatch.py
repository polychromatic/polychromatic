"""
Tests for putting lighting back after sleep or replugging.
"""
import importlib.util
import os
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
spec = importlib.util.spec_from_file_location("lightingwatch", os.path.join(ROOT, "polychromatic", "lightingwatch.py"))
lightingwatch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lightingwatch)


class Clock(object):
    """
    Two clocks as on a computer: the boot clock counts sleep, the other does not.
    """
    def __init__(self):
        self.monotonic = 1000.0
        self.boot = 5000.0
        self.slept = []

    def run(self, seconds):
        self.monotonic += seconds
        self.boot += seconds

    def suspend(self, seconds):
        self.boot += seconds

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.run(seconds)


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.mice = (("SERIAL1", "/dev/hidraw5"),)
        self.results = []          # What each restore does: an exception, or a count
        self.restores = 0
        self.log = []

    def restore(self):
        self.restores += 1
        result = self.results.pop(0) if self.results else 1
        if isinstance(result, Exception):
            raise result
        return result

    def watcher(self):
        return lightingwatch.LightingWatcher(
            self.restore, lambda: self.mice, self.log.append,
            boottime=lambda: self.clock.boot, monotonic=lambda: self.clock.monotonic, sleep=self.clock.sleep)

    def test_restores_at_start(self):
        watcher = self.watcher()
        self.assertEqual(watcher.check(), "start")
        self.assertEqual(self.restores, 1)

    def test_nothing_happens_while_nothing_changes(self):
        watcher = self.watcher()
        watcher.check()
        for _ in range(5):
            self.clock.run(lightingwatch.INTERVAL)
            self.assertIsNone(watcher.check())
        self.assertEqual(self.restores, 1)

    def test_restores_after_sleep(self):
        watcher = self.watcher()
        watcher.check()
        self.clock.run(lightingwatch.INTERVAL)
        self.clock.suspend(3 * 3600)
        self.clock.run(0.1)
        self.assertEqual(watcher.check(), "wake")
        self.assertEqual(self.restores, 2)

    def test_waits_for_the_mouse_to_settle_after_waking(self):
        watcher = self.watcher()
        watcher.check()
        self.clock.slept.clear()
        self.clock.suspend(600)
        watcher.check()
        self.assertEqual(self.clock.slept[0], lightingwatch.SETTLE)

    def test_a_short_pause_is_not_a_sleep(self):
        watcher = self.watcher()
        watcher.check()
        self.clock.run(lightingwatch.INTERVAL)
        self.clock.suspend(0.5)
        self.assertIsNone(watcher.check())

    def test_sleeping_twice_restores_twice(self):
        watcher = self.watcher()
        watcher.check()
        for _ in range(2):
            self.clock.run(lightingwatch.INTERVAL)
            self.clock.suspend(900)
            self.assertEqual(watcher.check(), "wake")
        self.assertEqual(self.restores, 3)

    def test_restores_when_the_mouse_is_plugged_in_again(self):
        watcher = self.watcher()
        watcher.check()
        self.mice = ()
        self.clock.run(lightingwatch.INTERVAL)
        self.assertIsNone(watcher.check())
        self.assertEqual(self.restores, 1)
        self.mice = (("SERIAL1", "/dev/hidraw7"),)
        self.clock.run(lightingwatch.INTERVAL)
        self.assertEqual(watcher.check(), "replugged")
        self.assertEqual(self.restores, 2)

    def test_mouse_plugged_in_after_start(self):
        self.mice = ()
        watcher = self.watcher()
        self.assertEqual(watcher.check(), "start")
        self.assertEqual(self.restores, 0)
        self.mice = (("SERIAL1", "/dev/hidraw5"),)
        self.assertEqual(watcher.check(), "replugged")
        self.assertEqual(self.restores, 1)

    def test_retries_until_the_mouse_answers(self):
        self.results = [TimeoutError("no reply"), OSError("not ready"), 1]
        watcher = self.watcher()
        watcher.check()
        self.assertEqual(self.restores, 3)

    def test_gives_up_after_the_attempts_and_keeps_watching(self):
        self.results = [OSError("gone")] * 50
        watcher = self.watcher()
        self.assertEqual(watcher.check(), "start")
        self.assertEqual(self.restores, lightingwatch.ATTEMPTS)
        # The next sleep still triggers another try
        self.results = []
        self.clock.suspend(600)
        self.assertEqual(watcher.check(), "wake")
        self.assertEqual(self.restores, lightingwatch.ATTEMPTS + 1)

    def test_time_spent_restoring_is_not_a_sleep(self):
        self.results = [OSError("not ready")] * 3
        watcher = self.watcher()
        watcher.check()
        before = self.restores
        self.clock.run(lightingwatch.INTERVAL)
        self.assertIsNone(watcher.check())
        self.assertEqual(self.restores, before)
