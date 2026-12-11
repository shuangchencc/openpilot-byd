"""Song PLUS: the time from the car's clock at boot (system/car_clock.py, timed) and qcomgpsd's use of it,
plus qcomgpsd's logging of refused AT commands."""
import datetime
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from openpilot.system import car_clock as cc
from openpilot.system import timed

S = 1_000_000_000


def frame(dat, address=0x2B6, src=0):
  return NS(address=address, src=src, dat=bytes(dat))


def can_msg(mono_ns, *frames):
  return NS(logMonoTime=mono_ns, can=list(frames))


def clock_bytes(y, mo, d, h, mi, s, tail=(0x34, 0x00)):
  return bytes([y - 2000, mo, d, h, mi, s, *tail])


def utc(*a):
  return datetime.datetime(*a)


class TestDecode(unittest.TestCase):
  def test_example_frame(self):
    # a 0x2B6 payload: 26 05 20 17 42 05, China time -> 09:42:05 UTC
    self.assertEqual(cc.decode_car_clock(clock_bytes(2026, 5, 20, 17, 42, 5)), utc(2026, 5, 20, 9, 42, 5))

  def test_crosses_midnight_into_the_previous_utc_day(self):
    self.assertEqual(cc.decode_car_clock(clock_bytes(2027, 1, 1, 3, 0, 0)), utc(2026, 12, 31, 19, 0, 0))

  def test_not_a_date(self):
    for dat in (b"", b"\x1a\x05\x14\x11\x2a", clock_bytes(2026, 13, 1, 0, 0, 0), clock_bytes(2026, 2, 30, 0, 0, 0),
                clock_bytes(2026, 1, 1, 24, 0, 0), clock_bytes(2026, 1, 1, 0, 60, 0), clock_bytes(2026, 1, 1, 0, 0, 60),
                bytes(8), b"\xff" * 8):
      self.assertIsNone(cc.decode_car_clock(dat), dat.hex())

  def test_plausible_window(self):
    self.assertTrue(cc.plausible(utc(2026, 5, 20)))
    self.assertFalse(cc.plausible(utc(2020, 1, 1)))
    self.assertFalse(cc.plausible(utc(2040, 1, 1)))
    # 0xff year byte decodes (2255) but is never used
    t = cc.decode_car_clock(bytes([0xff, 1, 1, 0, 0, 0]))
    self.assertIsNotNone(t)
    self.assertFalse(cc.plausible(t))


class TestListener(unittest.TestCase):
  def test_two_frames_that_agree_give_the_time_once(self):
    lst = cc.CarClockListener()
    self.assertIsNone(lst.update([can_msg(10 * S, frame(clock_bytes(2026, 5, 20, 17, 42, 5)))], 10 * S))
    self.assertFalse(lst.done)
    t = lst.update([can_msg(int(10.5 * S), frame(clock_bytes(2026, 5, 20, 17, 42, 6)))], int(11.25 * S))
    # the second frame's time, moved on by the 0.75 s since that frame arrived
    self.assertEqual(t, utc(2026, 5, 20, 9, 42, 6, 750000))
    self.assertTrue(lst.done)
    self.assertFalse(lst.gave_up)
    self.assertIsNone(lst.update([can_msg(11 * S, frame(clock_bytes(2026, 5, 20, 17, 42, 6)))], 11 * S))

  def test_same_second_twice_agrees(self):
    lst = cc.CarClockListener()
    t = lst.update([can_msg(10 * S, frame(clock_bytes(2026, 5, 20, 17, 42, 5))),
                    can_msg(int(10.5 * S), frame(clock_bytes(2026, 5, 20, 17, 42, 5)))], int(10.5 * S))
    self.assertEqual(t, utc(2026, 5, 20, 9, 42, 5))

  def test_frames_that_disagree_are_not_used(self):
    lst = cc.CarClockListener()
    msgs = [can_msg(10 * S, frame(clock_bytes(2026, 5, 20, 17, 42, 5))),
            can_msg(int(10.5 * S), frame(clock_bytes(2026, 5, 20, 17, 42, 20)))]   # +15 s in 0.5 s
    self.assertIsNone(lst.update(msgs, int(10.5 * S)))
    # the car clock was reset: the new value counts once it is seen running
    t = lst.update([can_msg(11 * S, frame(clock_bytes(2026, 5, 20, 17, 42, 20)))], 11 * S)
    self.assertEqual(t, utc(2026, 5, 20, 9, 42, 20))

  def test_a_bad_frame_in_between_restarts_the_pair(self):
    lst = cc.CarClockListener()
    msgs = [can_msg(10 * S, frame(clock_bytes(2026, 5, 20, 17, 42, 5))),
            can_msg(int(10.5 * S), frame(bytes(8))),
            can_msg(11 * S, frame(clock_bytes(2026, 5, 20, 17, 42, 6)))]
    self.assertIsNone(lst.update(msgs, 11 * S))
    self.assertIsNotNone(lst.update([can_msg(int(11.5 * S), frame(clock_bytes(2026, 5, 20, 17, 42, 6)))], int(11.5 * S)))

  def test_implausible_dates_are_skipped(self):
    lst = cc.CarClockListener()
    msgs = [can_msg(10 * S, frame(clock_bytes(2020, 1, 1, 0, 0, 0))), can_msg(int(10.5 * S), frame(clock_bytes(2020, 1, 1, 0, 0, 1)))]
    self.assertIsNone(lst.update(msgs, int(10.5 * S)))

  def test_other_buses_and_addresses_are_ignored(self):
    lst = cc.CarClockListener()
    msgs = [can_msg(10 * S, frame(clock_bytes(2026, 5, 20, 17, 42, 5), src=2), frame(clock_bytes(2026, 5, 20, 17, 42, 5), src=130),
                    frame(clock_bytes(2026, 5, 20, 17, 42, 5), address=0x2B7)),
            can_msg(int(10.5 * S), frame(clock_bytes(2026, 5, 20, 17, 42, 5), src=2), frame(clock_bytes(2026, 5, 20, 17, 42, 6), address=0x2B7))]
    self.assertIsNone(lst.update(msgs, int(10.5 * S)))
    self.assertFalse(lst.done)

  def test_gives_up_only_after_enough_can_traffic(self):
    lst = cc.CarClockListener(give_up_s=120)
    self.assertIsNone(lst.update([], 500 * S))     # no CAN at all (car off): keeps waiting, however long
    self.assertFalse(lst.done)
    lst.update([can_msg(600 * S, frame(b"\x00" * 8, address=0x123))], 600 * S)
    lst.update([], 719 * S)
    self.assertFalse(lst.done)
    lst.update([], 721 * S)
    self.assertTrue(lst.done)
    self.assertTrue(lst.gave_up)


class TimeSourceFile(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.patch = mock.patch.object(cc, "TIME_SOURCE_PATH", os.path.join(self.tmp.name, "time-source"))
    self.patch.start()

  def tearDown(self):
    self.patch.stop()
    self.tmp.cleanup()


class TestTimeSource(TimeSourceFile):
  def test_round_trip(self):
    self.assertEqual(cc.time_source(), "")
    cc.set_time_source(cc.TIME_SOURCE_CAR)
    self.assertEqual(cc.time_source(), "car-clock")
    cc.set_time_source(cc.TIME_SOURCE_GPS)
    self.assertEqual(cc.time_source(), "gps")
    self.assertEqual(os.listdir(self.tmp.name), ["time-source"])   # no temp file left behind


class TimedBase(TimeSourceFile):
  def setUp(self):
    super().setUp()
    self.now = utc(2025, 6, 4, 12, 25, 0)   # the stale clock this device boots with
    self.valid = False
    self.date_calls = []
    patches = [
      mock.patch.object(timed, "utc_now", lambda: self.now),
      mock.patch.object(timed, "system_time_valid", lambda: self.valid),
      mock.patch.object(timed.subprocess, "run", self.fake_run),
      mock.patch.object(timed.messaging, "drain_sock", lambda sock: sock.pop(0) if sock else []),
    ]
    for p in patches:
      p.start()
      self.addCleanup(p.stop)

  def fake_run(self, cmd, shell, check):
    self.date_calls.append(cmd)
    return subprocess.CompletedProcess(cmd, 0)

  def listener(self, batches):
    return cc.CarClockListener(sock=list(batches))


class TestTimed(TimedBase):
  def test_car_clock_sets_the_time_and_marks_the_source(self):
    lst = self.listener([[can_msg(10 * S, frame(clock_bytes(2026, 5, 20, 17, 42, 5)))],
                         [can_msg(int(10.5 * S), frame(clock_bytes(2026, 5, 20, 17, 42, 6)))]])
    with mock.patch.object(timed.time, "monotonic_ns", lambda: int(10.5 * S)):
      lst = timed.car_clock_step(lst)
      self.assertIsNotNone(lst)
      self.assertEqual(self.date_calls, [])
      lst = timed.car_clock_step(lst)
    self.assertIsNone(lst)
    self.assertEqual(self.date_calls, ["TZ=UTC date -s '2026-05-20 09:42:06'"])
    self.assertEqual(cc.time_source(), "car-clock")

  def test_not_used_once_the_time_is_valid(self):
    self.valid = True
    lst = self.listener([[can_msg(10 * S, frame(clock_bytes(2026, 5, 20, 17, 42, 5))),
                          can_msg(int(10.5 * S), frame(clock_bytes(2026, 5, 20, 17, 42, 6)))]])
    self.assertIsNone(timed.car_clock_step(lst))
    self.assertEqual(self.date_calls, [])
    self.assertEqual(cc.time_source(), "")

  def test_failed_date_does_not_mark_the_source(self):
    def fail(cmd, shell, check):
      raise subprocess.CalledProcessError(1, cmd)
    lst = self.listener([[can_msg(10 * S, frame(clock_bytes(2026, 5, 20, 17, 42, 5))),
                          can_msg(int(10.5 * S), frame(clock_bytes(2026, 5, 20, 17, 42, 6)))]])
    with mock.patch.object(timed.subprocess, "run", fail), mock.patch.object(timed.time, "monotonic_ns", lambda: int(10.5 * S)):
      self.assertIsNone(timed.car_clock_step(lst))
    self.assertEqual(cc.time_source(), "")

  def test_gps_after_the_car_clock_corrects_small_errors(self):
    cc.set_time_source(cc.TIME_SOURCE_CAR)
    self.now = utc(2026, 5, 20, 9, 42, 0)                       # the car clock ran 12.7 s slow
    timed.gps_step(utc(2026, 5, 20, 9, 42, 12, 500000), age_s=0.2)
    self.assertEqual(self.date_calls, ["TZ=UTC date -s '2026-05-20 09:42:12.700000'"])
    self.assertEqual(cc.time_source(), "gps")

  def test_gps_after_the_car_clock_corrects_errors_under_10_s(self):
    cc.set_time_source(cc.TIME_SOURCE_CAR)
    self.now = utc(2026, 5, 20, 9, 42, 10)                      # 2.3 s slow: upstream's 10 s rule would keep it
    timed.gps_step(utc(2026, 5, 20, 9, 42, 12), age_s=0.3)
    self.assertEqual(self.date_calls, ["TZ=UTC date -s '2026-05-20 09:42:12.300000'"])
    self.assertEqual(cc.time_source(), "gps")

  def test_gps_after_the_car_clock_within_a_second_just_marks_gps(self):
    cc.set_time_source(cc.TIME_SOURCE_CAR)
    self.now = utc(2026, 5, 20, 9, 42, 12)
    timed.gps_step(utc(2026, 5, 20, 9, 42, 12, 300000), age_s=0.1)
    self.assertEqual(self.date_calls, [])
    self.assertEqual(cc.time_source(), "gps")

  def test_gps_otherwise_keeps_the_10_s_rule(self):
    self.now = utc(2026, 5, 20, 9, 42, 0)
    timed.gps_step(utc(2026, 5, 20, 9, 42, 5), age_s=0.2)      # 5 s off, no car clock: left alone, as upstream
    self.assertEqual(self.date_calls, [])
    timed.gps_step(utc(2026, 5, 20, 9, 42, 30), age_s=0.2)     # 30 s off: set, without the age (as upstream)
    self.assertEqual(self.date_calls, ["TZ=UTC date -s '2026-05-20 09:42:30'"])
    self.assertEqual(cc.time_source(), "")


class StopLoop(Exception):
  pass


class FakeSM:
  """SubMaster stand-in: no GPS fix ever; stops main() after `n` updates."""
  def __init__(self, n):
    self.n = n
    self.gps = NS(unixTimestampMillis=0, hasFix=False)
    self.updated = {"gpsLocation": False}
    self.logMonoTime = {"gpsLocation": 0}

  def update(self, timeout):
    self.n -= 1
    if self.n < 0:
      raise StopLoop

  def __getitem__(self, k):
    return self.gps


class TestTimedMain(TimedBase):
  def run_main(self, batches, updates=6):
    subs = []
    def sub_sock(name):
      subs.append(name)
      return list(batches)
    def fake_run(cmd, shell, check):
      self.date_calls.append(cmd)
      self.valid = True
      return subprocess.CompletedProcess(cmd, 0)
    with mock.patch.object(timed, "Params"), mock.patch.object(timed, "get_gps_location_service", lambda p: "gpsLocation"), \
         mock.patch.object(timed.messaging, "PubMaster"), mock.patch.object(timed.messaging, "SubMaster", lambda s: FakeSM(updates)), \
         mock.patch.object(timed.messaging, "sub_sock", sub_sock), mock.patch.object(timed.subprocess, "run", fake_run), \
         mock.patch.object(timed.time, "monotonic_ns", lambda: 12 * S), self.assertRaises(StopLoop):
      timed.main()
    return subs

  def test_boot_without_time_takes_the_car_clock_once(self):
    batches = [[], [can_msg(10 * S, frame(clock_bytes(2026, 5, 20, 17, 42, 5)))],
               [can_msg(11 * S, frame(clock_bytes(2026, 5, 20, 17, 42, 6)))],
               [can_msg(12 * S, frame(clock_bytes(2026, 5, 20, 17, 42, 9)))]]   # never read: the listener is gone
    self.assertEqual(self.run_main(batches), ["can"])
    self.assertEqual(self.date_calls, ["TZ=UTC date -s '2026-05-20 09:42:07'"])
    self.assertEqual(cc.time_source(), "car-clock")

  def test_boot_with_a_valid_time_never_listens(self):
    self.valid = True
    self.assertEqual(self.run_main([[can_msg(10 * S, frame(clock_bytes(2026, 5, 20, 17, 42, 5)))]]), [])
    self.assertEqual(self.date_calls, [])


class FakeSerial:
  def __init__(self, replies):
    self.replies = [r.encode() + b"\r\n" for r in replies]
    self.written = []

  def __call__(self, *a, **kw):
    return self

  def __enter__(self):
    return self

  def __exit__(self, *a):
    return False

  def reset_input_buffer(self):
    pass

  def write(self, b):
    self.written.append(b)

  def readline(self):
    return self.replies.pop(0) if self.replies else b""


class TestQcomgpsd(TimeSourceFile):
  def setUp(self):
    super().setUp()
    from openpilot.system.qcomgpsd import qcomgpsd
    self.q = qcomgpsd
    self.lock = tempfile.NamedTemporaryFile()
    for p in (mock.patch.object(qcomgpsd, "AT_LOCK", self.lock.name), mock.patch.object(qcomgpsd, "at_port", lambda: "/dev/null")):
      p.start()
      self.addCleanup(p.stop)
    self.addCleanup(self.lock.close)

  def at(self, replies, cmd="AT+QGPS=1", **kw):
    ser = FakeSerial(replies)
    with mock.patch.object(self.q, "Serial", ser), mock.patch.object(self.q.cloudlog, "error") as err:
      out = self.q.at_cmd(cmd, **kw)
    return out, [c.args[0] for c in err.call_args_list]

  def test_ok_is_quiet(self):
    self.assertEqual(self.at(["AT+QGPS?", "+QGPS: 1", "", "OK"], "AT+QGPS?"), ("+QGPS: 1", []))

  def test_refusals_are_logged_but_not_raised(self):
    self.assertEqual(self.at(["ERROR"]), ("", ["qcomgpsd: AT command refused: AT+QGPS=1 -> ERROR"]))
    self.assertEqual(self.at(["+CME ERROR: 504"]), ("", ["qcomgpsd: AT command refused: AT+QGPS=1 -> +CME ERROR: 504"]))

  def test_polling_can_stay_quiet(self):
    self.assertEqual(self.at(["+CME ERROR: 3"], "AT+QGPS?", report_errors=False), ("", []))

  def test_timeout_still_raises(self):
    # unchanged: no reply at all raises, at_cmd's @retry tries 5 times, then gives up
    from openpilot.common import utils
    with mock.patch.object(utils.time, "sleep", lambda s: None), self.assertRaisesRegex(Exception, "at_cmd failed after retry"):
      self.at([])

  def xtra_time_cmds(self, valid=True):
    cmds = []
    with mock.patch.object(self.q, "at_cmd", lambda c, **kw: cmds.append(c) or ""), \
         mock.patch.object(self.q, "send_recv", lambda *a: None), mock.patch.object(self.q, "try_setup_logs", lambda *a: None), \
         mock.patch.object(self.q, "gps_enabled", lambda: False), mock.patch.object(self.q, "system_time_valid", lambda: valid):
      self.q.setup_quectel(None)
    return [c for c in cmds if c.startswith("AT+QGPSXTRATIME")], cmds

  def test_time_from_the_car_clock_is_injected_with_a_wide_uncertainty(self):
    cc.set_time_source(cc.TIME_SOURCE_CAR)
    xtra, cmds = self.xtra_time_cmds()
    self.assertEqual(len(xtra), 1)
    self.assertTrue(xtra[0].endswith('",1,1,30000'), xtra[0])
    self.assertEqual(cmds[-1], "AT+QGPS=1")

  def test_other_times_keep_upstreams_uncertainty(self):
    for source in ("", cc.TIME_SOURCE_GPS):
      if source:
        cc.set_time_source(source)
      xtra, _ = self.xtra_time_cmds()
      self.assertTrue(xtra[0].endswith('",1,1,1000'), (source, xtra))

  def test_no_injection_without_a_valid_time(self):
    xtra, cmds = self.xtra_time_cmds(valid=False)
    self.assertEqual(xtra, [])
    self.assertEqual(cmds[-1], "AT+QGPS=1")


if __name__ == "__main__":
  unittest.main()
