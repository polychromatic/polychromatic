# Polychromatic is licensed under the GPLv3.
"""
Puts a mouse's lighting back after the computer wakes from sleep or the mouse
is plugged in again. Some mice lose their lighting when they lose power, and
the mouse cannot say what it was showing, so the last lighting this
application sent is sent again.

The checks avoid needing a service of the system:
- A sleep is noticed because the boot clock keeps counting through it and the
  monotonic clock does not.
- A mouse being replugged is noticed by its USB serial number or device node
  changing.
"""
import time

# How often to check, in seconds
INTERVAL = 3.0

# After waking, the mouse takes a moment to be ready again
SETTLE = 2.0
RETRY_DELAY = 1.5
ATTEMPTS = 6

# While the lighting is still missing, wait longer between tries, up to this
MAX_RETRY_WAIT = 30.0

# A gap this much longer than the check interval, on the boot clock only, is a sleep
SLEEP_THRESHOLD = 1.5


class LightingWatcher(object):
    def __init__(self, restore, signature, log=lambda message: None,
                 boottime=None, monotonic=None, sleep=time.sleep):
        """
        restore     Function that sends the saved lighting. It raises an
                    exception if a mouse could not be reached.
        signature   Function returning something that changes when mice are
                    added, removed or reconnected.
        """
        self.restore = restore
        self.signature = signature
        self.log = log
        self.sleep = sleep
        self._boottime = boottime or (lambda: time.clock_gettime(time.CLOCK_BOOTTIME))
        self._monotonic = monotonic or time.monotonic
        self._asleep_total = self._boottime() - self._monotonic()
        self._signature = None
        # Set while the lighting is known to be missing, so that checks go on
        # trying until the mouse answers instead of giving up
        self._pending = False
        self._failures = 0
        self._retry_at = 0.0

    def _done(self, restored):
        self._pending = not restored
        self._failures = 0 if restored else self._failures + 1
        self._retry_at = self._monotonic() + min(MAX_RETRY_WAIT, INTERVAL * 2 ** self._failures)

    def _sleep_time(self):
        """
        Seconds spent asleep since the last time this was called.
        """
        total = self._boottime() - self._monotonic()
        slept = total - self._asleep_total
        self._asleep_total = total
        return slept

    def restore_with_retries(self, settle=True, attempts=ATTEMPTS):
        """
        Returns True once the lighting is back, or there was nothing to restore.
        """
        if settle:
            self.sleep(SETTLE)
        for attempt in range(attempts):
            try:
                count = self.restore()
                self.log(f"Restored the lighting of {count} mouse/mice.")
                return True
            except Exception as e:
                self.log(f"Could not restore the lighting (try {attempt + 1}): {e}")
                if attempt + 1 < attempts:
                    self.sleep(RETRY_DELAY)
        return False

    def check(self):
        """
        Look for a reason to restore the lighting, and do so. Returns the
        reason ("start", "wake", "replugged", "retry") or None.
        """
        reason = None
        signature = self.signature()
        slept = self._sleep_time()

        if self._signature is None:
            reason = "start"
        elif slept > SLEEP_THRESHOLD:
            reason = "wake"
        elif signature != self._signature and signature:
            # A mouse that has gone has nothing to restore until it is back
            reason = "replugged"
        elif self._pending and signature and self._monotonic() >= self._retry_at:
            reason = "retry"

        self._signature = signature
        if reason and signature:
            if reason == "retry":
                self._done(self.restore_with_retries(settle=False, attempts=1))
            else:
                self.log(f"Restoring the lighting ({reason}).")
                self._failures = 0
                self._done(self.restore_with_retries())
            # Mice may have reconnected while restoring
            self._signature = self.signature()
            self._sleep_time()
        return reason

    def run(self):
        """
        Never stops, whatever goes wrong with a single check.
        """
        while True:
            try:
                self.check()
            except Exception as e:
                self.log(f"Check failed, will try again: {e}")
            self.sleep(INTERVAL)
