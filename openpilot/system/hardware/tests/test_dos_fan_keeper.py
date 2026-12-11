"""Song PLUS dos fan keeper (system/hardware/dos_fan_keeper.py), against fake USB devices: no hardware touched."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import usb1

from openpilot.system.hardware import dos_fan_keeper as K

RED = "RED0000000000000000000001"
DOS = "d05d05d05d05d05d05d05d05"
OTHER = "OTHER00000000000000000002"


class FakeHandle:
  def __init__(self, dev):
    self.dev = dev
    self.closed = False

  def controlRead(self, request_type, request, value, index, length, timeout=0):
    self.dev.log.append(("read", request, value))
    if self.dev.fail_reads:
      raise usb1.USBErrorIO()
    if request == 0xc1:
      return bytes([self.dev.hw])
    if request == 0xd6:
      if self.dev.fail_version:
        raise usb1.USBErrorTimeout()
      return self.dev.version + b"\0\0\0"
    if request == 0xb2:
      return self.dev.rpm_reply if self.dev.rpm_reply is not None else self.dev.rpm.to_bytes(2, "little")
    raise AssertionError(f"unexpected read 0x{request:02x}")

  def controlWrite(self, request_type, request, value, index, data, timeout=0):
    self.dev.log.append(("write", request, value))
    if self.dev.fail_writes:
      raise usb1.USBErrorTimeout()

  def close(self):
    self.closed = True


class FakeDevice:
  def __init__(self, serial, hw, vid=0x3801, pid=0xddcc, bus=1, address=2, rpm=1950):
    self.serial, self.hw, self.vid, self.pid, self.bus, self.address, self.rpm = serial, hw, vid, pid, bus, address, rpm
    self.opens = 0
    self.handles = []
    self.log = []
    self.fail_reads = self.fail_writes = self.fail_version = False
    self.version = b"DEV-719e0dd0-RELEAS"   # what 0xd6 returns on this device (19 bytes: one letter short)
    self.rpm_reply = None

  def getVendorID(self):
    return self.vid

  def getProductID(self):
    return self.pid

  def getBusNumber(self):
    return self.bus

  def getDeviceAddress(self):
    return self.address

  def open(self):
    self.opens += 1
    h = FakeHandle(self)
    self.handles.append(h)
    return h

  def getSerialNumber(self):
    raise AssertionError("serials must come from sysfs: reading the string descriptor opens the device")


class FakeCtx:
  def __init__(self, devices):
    self.devices = devices

  def getDeviceList(self, skip_on_error=False):
    return list(self.devices)


def serial_of(devices):
  table = {(d.bus, d.address): d.serial for d in devices}
  return lambda bus, address: table.get((bus, address))


class FakeSM:
  def __init__(self):
    self.seen = {'deviceState': False}
    self.recv_time = {'deviceState': 0.}
    self.ds = SimpleNamespace(fanSpeedPercentDesired=0, maxTempC=50.)

  def update(self, timeout=0):
    pass

  def __getitem__(self, name):
    assert name == 'deviceState'
    return self.ds


class Clock:
  def __init__(self):
    self.t = 1000.

  def __call__(self):
    return self.t


def standard_bus():
  red = FakeDevice(RED, 7, bus=1, address=3)
  dos = FakeDevice(DOS, 6, bus=1, address=2)
  return red, dos


class TestRequests(unittest.TestCase):
  def test_power_never_below_the_fallback(self):
    self.assertEqual([K.fan_power(d) for d in (0, 10, 29, 30, 31, 55, 99, 100, 130)], [30, 30, 30, 30, 31, 55, 99, 100, 100])

  def test_only_the_five_requests_and_their_values_can_ever_be_sent(self):
    dev = FakeDevice(DOS, 6)
    dos = K.Dos(dev.open(), DOS)
    readable = {r for r in range(256) if not self._refused(lambda: dos._read(r))}
    writable = {(r, v) for r in range(256) for v in range(256) if not self._refused(lambda: dos._write(r, v))}
    self.assertEqual(readable, {0xc1, 0xd6, 0xb2})
    self.assertEqual(writable, {(0xf3, 0)} | {(0xb1, v) for v in range(30, 101)})
    # the refused ones never reached the handle
    self.assertEqual({(k, r, v) for k, r, v in dev.log},
                     {("read", r, 0) for r in readable} | {("write", r, v) for r, v in writable})
    for dangerous in (0xd8, 0xd1, 0xdc, 0xe7, 0xd9, 0xe5, 0xb0, 0xf1, 0xf8):   # reset, bootloader, safety, power save, ...
      self.assertNotIn(dangerous, readable | {r for r, _ in writable})

  def test_the_heartbeat_never_says_engaged(self):
    dev = FakeDevice(DOS, 6)
    dos = K.Dos(dev.open(), DOS)
    with self.assertRaises(ValueError):
      dos._write(0xf3, 1)   # engaged = 1 would arm the dos siren on a later heartbeat loss
    dos.heartbeat()
    self.assertEqual(dev.log, [("write", 0xf3, 0)])

  @staticmethod
  def _refused(fn):
    try:
      fn()
    except ValueError:
      return True
    except AssertionError:   # the fake has no reply for this read: it was not refused
      return False
    return False

  def test_power_outside_30_to_100_is_refused(self):
    dev = FakeDevice(DOS, 6)
    dos = K.Dos(dev.open(), DOS)
    for p in (0, 29, 101, 255):
      with self.assertRaises(ValueError):
        dos.set_power(p)
    self.assertEqual(dev.log, [])

  def test_parsing(self):
    dev = FakeDevice(DOS, 6, rpm=6490)
    dos = K.Dos(dev.open(), DOS)
    self.assertEqual((dos.hw_type(), dos.version(), dos.rpm()), (6, "DEV-719e0dd0-RELEAS", 6490))
    for short in (b"", b"\x9e"):
      dev.rpm_reply = short
      with self.assertRaises(K.ShortReply):
        dos.rpm()


class TestFind(unittest.TestCase):
  def find(self, devices, red=RED, dos=DOS):
    return K.find_dos(FakeCtx(devices), red, dos, serial_of(devices))

  def test_the_red_panda_is_never_opened(self):
    red, dos = standard_bus()
    found, what = self.find([red, dos])
    self.assertEqual(found.serial, DOS)
    self.assertEqual(red.opens, 0)
    self.assertEqual(red.log, [])
    self.assertEqual(dos.log, [("read", 0xc1, 0)])

  def test_without_panda_serial_nothing_is_opened(self):
    red, dos = standard_bus()
    for r in ("", None):
      found, what = self.find([red, dos], red=r or "")
      self.assertIsNone(found)
      self.assertIn("PANDA_SERIAL", what)
    self.assertEqual(red.opens + dos.opens, 0)

  def test_without_dos_serial_nothing_is_opened(self):
    red, dos = standard_bus()
    found, what = self.find([red, dos], dos="")
    self.assertIsNone(found)
    self.assertIn("DOS_SERIAL", what)
    self.assertEqual(red.opens + dos.opens, 0)

  def test_panda_serial_set_to_the_dos_serial_opens_nothing(self):
    red, dos = standard_bus()
    found, what = self.find([red, dos], red=DOS)   # the launcher refuses this too
    self.assertIsNone(found)
    self.assertIn("dos serial", what)
    self.assertEqual(red.opens + dos.opens, 0)

  def test_unknown_serial_bootstub_and_other_devices_are_never_opened(self):
    red, dos = standard_bus()
    nameless = FakeDevice(None, 6, bus=2, address=9)
    bootstub = FakeDevice(DOS, 6, pid=0xddee, bus=1, address=5)   # the dos in its bootloader has the same serial
    stranger = FakeDevice(DOS, 6, vid=0x1234, bus=1, address=6)
    found, _ = self.find([red, nameless, bootstub, stranger, dos])
    self.assertEqual(found.serial, DOS)
    self.assertEqual([d.opens for d in (red, nameless, bootstub, stranger)], [0, 0, 0, 0])

  def test_a_dos_with_another_serial_is_never_opened(self):
    red, dos = standard_bus()
    other_dos = FakeDevice(OTHER, 6, bus=1, address=4)
    found, _ = self.find([red, other_dos, dos])
    self.assertEqual(found.serial, DOS)
    self.assertEqual(other_dos.opens, 0)
    found, what = self.find([red, other_dos])
    self.assertIsNone(found)
    self.assertIn("no dos panda", what)
    self.assertEqual(other_dos.opens + red.opens, 0)

  def test_only_hw_type_6_is_taken_and_others_are_closed(self):
    red, _ = standard_bus()
    h7 = FakeDevice(DOS, 7, bus=1, address=4)   # the dos serial on something that says it is not a dos
    found, what = self.find([red, h7])
    self.assertIsNone(found)
    self.assertIn("hw type 7", what)
    self.assertTrue(all(h.closed for h in h7.handles))
    self.assertEqual(h7.log, [("read", 0xc1, 0)])

  def test_two_pandas_with_the_dos_serial_are_refused(self):
    red, dos = standard_bus()
    dos2 = FakeDevice(DOS, 6, bus=1, address=4)
    found, what = self.find([red, dos, dos2])
    self.assertIsNone(found)
    self.assertIn("2 pandas with the dos serial", what)
    self.assertTrue(all(h.closed for d in (dos, dos2) for h in d.handles))

  def test_no_dos(self):
    red, _ = standard_bus()
    found, what = self.find([red])
    self.assertIsNone(found)
    self.assertIn("no dos panda", what)


class TestKeeper(unittest.TestCase):
  def setUp(self):
    self.red, self.dos = standard_bus()
    self.devices = [self.red, self.dos]
    self.sm = FakeSM()
    self.clock = Clock()
    self.k = K.Keeper(FakeCtx(self.devices), RED, DOS, self.sm, clock=self.clock, serial_of=serial_of(self.devices))

  def fresh(self, desired):
    self.sm.seen['deviceState'] = True
    self.sm.recv_time['deviceState'] = self.clock.t - 0.3
    self.sm.ds.fanSpeedPercentDesired = desired

  def writes(self):
    return [(r, v) for kind, r, v in self.dos.log if kind == "write"]

  def test_heartbeat_then_power_while_device_state_is_fresh(self):
    self.fresh(55)
    self.k.step()
    self.assertEqual(self.dos.log, [("read", 0xc1, 0), ("read", 0xd6, 0), ("write", 0xf3, 0), ("write", 0xb1, 55), ("read", 0xb2, 0)])
    self.assertEqual((self.k.power, self.k.rpm), (55, 1950))
    self.fresh(12)   # offroad demand is 0-30: the fan stays at the fallback's 30 %
    self.clock.t += K.DT
    self.k.step()
    self.assertEqual(self.writes()[-2:], [(0xf3, 0), (0xb1, 30)])
    self.assertEqual(self.red.log, [])

  def test_no_writes_before_device_state_or_once_it_is_stale(self):
    self.k.step()   # never seen
    self.assertEqual(self.writes(), [])
    self.fresh(80)
    self.clock.t += K.DT
    self.k.step()
    self.assertEqual(self.writes(), [(0xf3, 0), (0xb1, 80)])
    self.clock.t += K.DEVICE_STATE_MAX_AGE + 0.1   # hardwared stopped publishing
    self.k.step()
    self.assertEqual(self.writes(), [(0xf3, 0), (0xb1, 80)])   # nothing more: the dos falls back by itself
    self.assertIsNone(self.k.power)
    self.assertEqual(self.dos.log[-1], ("read", 0xb2, 0))     # the rpm is still read

  def test_never_received_device_state_is_not_fresh_even_right_after_boot(self):
    self.clock.t = 0.5   # recv_time starts at 0: only `seen` tells "never received" apart from "just received"
    self.k.step()
    self.assertEqual(self.writes(), [])
    self.assertFalse(self.k.device_state_fresh())

  def test_another_firmware_is_only_read(self):
    self.dos.version = b"DEV-e26a80db-DEBUG"   # an earlier dos firmware: its fallback was 50 %
    self.fresh(80)
    for _ in range(3):
      self.k.step()
      self.clock.t += K.DT
      self.fresh(80)
    self.assertEqual(self.writes(), [])
    self.assertFalse(self.k.writable)
    self.assertIsNone(self.k.power)
    self.assertEqual(self.k.rpm, 1950)
    self.assertEqual({r for kind, r, _ in self.dos.log}, {0xc1, 0xd6, 0xb2})

  def test_unreadable_firmware_version_closes_the_dos_and_retries(self):
    self.dos.fail_version = True
    self.fresh(80)
    self.k.step()
    self.assertIsNone(self.k.dos)
    self.assertEqual(self.writes(), [])
    self.assertTrue(self.dos.handles[0].closed)
    self.dos.fail_version = False
    self.clock.t += K.RESCAN_S + 0.1
    self.fresh(80)
    self.k.step()
    self.assertEqual(self.writes(), [(0xf3, 0), (0xb1, 80)])

  def test_a_short_rpm_reply_counts_as_a_usb_error(self):
    self.fresh(60)
    self.dos.rpm_reply = b"\x9e"
    for i in range(3):
      self.k.step()   # does not raise: main() would pause 10 s and start over
      self.assertEqual(self.k.errors, i + 1)
      self.clock.t += K.DT
      self.fresh(60)
    self.k.step()
    self.assertIsNone(self.k.dos)
    self.assertEqual(self.k.errors, 0)

  def test_usb_errors_close_the_dos_and_it_is_found_again(self):
    self.fresh(60)
    self.k.step()
    self.dos.fail_writes = True
    for _ in range(3):
      self.clock.t += K.DT
      self.fresh(60)
      self.k.step()
      self.assertIsNotNone(self.k.dos)
    self.clock.t += K.DT
    self.fresh(60)
    self.k.step()
    self.assertIsNone(self.k.dos)
    self.assertTrue(self.dos.handles[0].closed)
    self.dos.fail_writes = False
    self.clock.t += K.RESCAN_S - 1   # not yet
    self.fresh(60)
    self.k.step()
    self.assertIsNone(self.k.dos)
    self.clock.t += 1.1
    self.fresh(60)
    self.k.step()
    self.assertIsNotNone(self.k.dos)
    self.assertEqual(self.writes()[-2:], [(0xf3, 0), (0xb1, 60)])
    self.assertEqual(self.red.opens, 0)

  def test_no_dos_is_retried_every_rescan_period(self):
    self.devices.remove(self.dos)
    self.fresh(60)
    scans = []
    with mock.patch.object(K, "find_dos", side_effect=lambda *a: (scans.append(self.clock.t), (None, "no dos panda"))[1]):
      for _ in range(int(25 / K.DT)):
        self.k.step()
        self.clock.t += K.DT
    self.assertEqual(len(scans), 3)   # t = 0, 10, 20 s


class TestMainNeverExits(unittest.TestCase):
  def test_errors_are_logged_and_retried_and_only_sigint_ends_it(self):
    sleeps = []

    def fake_sleep(s):
      sleeps.append(s)
      if len(sleeps) >= 6:
        raise KeyboardInterrupt   # what the manager sends to stop it

    class Boom:
      def __init__(self, *a, **kw):
        pass

      def step(self):
        raise RuntimeError("a bug")

      def close(self, why):
        pass

    with mock.patch.object(K.messaging, "SubMaster"), mock.patch.object(K.usb1, "USBContext"), \
         mock.patch.object(K, "Keeper", Boom), mock.patch.object(K.time, "sleep", fake_sleep), \
         mock.patch.object(K.cloudlog, "exception") as logged:
      with self.assertRaises(KeyboardInterrupt):
        K.main()
    self.assertGreaterEqual(logged.call_count, 3)
    self.assertIn(K.RESCAN_S, sleeps)

  def test_each_usb_context_is_opened_and_closed_after_an_error(self):
    contexts, sleeps = [], []

    def new_context():
      c = mock.MagicMock()
      c.getDeviceList.side_effect = RuntimeError("a bug")
      contexts.append(c)
      return c

    def fake_sleep(s):
      sleeps.append(s)
      if len(sleeps) >= 6:
        raise KeyboardInterrupt

    with mock.patch.object(K.messaging, "SubMaster"), mock.patch.object(K.usb1, "USBContext", side_effect=new_context), \
         mock.patch.object(K.time, "sleep", fake_sleep), mock.patch.dict(os.environ, {"PANDA_SERIAL": RED, "DOS_SERIAL": DOS}), \
         mock.patch.object(K.cloudlog, "exception"):
      with self.assertRaises(KeyboardInterrupt):
        K.main()
    self.assertGreaterEqual(len(contexts), 3)
    for c in contexts:
      c.open.assert_called_once()
      c.close.assert_called_once()


def write(path, text):
  with open(path, "w") as f:
    f.write(text)


class TestSysfsSerial(unittest.TestCase):
  def test_lookup(self):
    with tempfile.TemporaryDirectory() as root:
      for name, bus, dev, serial in (("1-1", 1, 2, DOS), ("1-1.2", 1, 3, RED), ("usb1", 1, 1, None)):
        d = os.path.join(root, name)
        os.makedirs(d)
        write(os.path.join(d, "busnum"), f"{bus}\n")
        write(os.path.join(d, "devnum"), f"{dev}\n")
        if serial:
          write(os.path.join(d, "serial"), f"{serial}\n")
      os.makedirs(os.path.join(root, "1-0:1.0"))   # interfaces have no busnum
      self.assertEqual(K.sysfs_serial(1, 2, root), DOS)
      self.assertEqual(K.sysfs_serial(1, 3, root), RED)
      self.assertIsNone(K.sysfs_serial(1, 1, root))
      self.assertIsNone(K.sysfs_serial(2, 2, root))
    self.assertIsNone(K.sysfs_serial(1, 2, "/nonexistent-sysfs"))


if __name__ == "__main__":
  unittest.main()
