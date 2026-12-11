"""Song PLUS: the car's own clock (CAN 0x2B6) as the time source at boot.

This device powers up with the car and comes up on a stale clock that stays until a
GPS fix or NTP sets it. A drive that starts in a garage is logged with that date all the way through,
and qcomgpsd gives the GNSS module no time (it injects one only when system_time_valid()), so every
first fix is a cold start (measured 2.5-4 min).

The car sends its clock on bus 0 every 0.5 s: 0x2B6 bytes 0-5 = YY MM DD hh mm ss as plain numbers, in
China time (UTC+8). It is good to a quarter of a minute, not to the second:
  - against GPS it was 12.6-12.8 s slow all day (two drives, 7 h apart);
  - against the device clock, wherever that was already right: 0.2-13.6 s slow. The car resets it now
    and then (seen once mid-drive, a ~+11 s step in a few seconds).
So timed takes it once, only while the system time is not valid, and lets the next GPS fix correct it
even by less than its usual 10 s. qcomgpsd passes CAR_CLOCK_UNCERTAINTY_MS with it.
"""
import datetime
import os

from openpilot.common.time_helpers import min_date, MAX_DATE

CAR_CLOCK_ADDR = 0x2B6
CAR_CLOCK_BUS = 0
CAR_CLOCK_UTC_OFFSET = datetime.timedelta(hours=8)
# Two frames in a row must agree before the time is used. Frames come every 0.5 s, so they agree to
# within the 1 s resolution of the clock; anything further apart than this is not one clock running.
AGREE_TOLERANCE_S = 1.5
# Stop listening after this much CAN traffic without a usable car clock. The clock was in the first
# logged frames of every drive (~0.5 s after CAN starts).
GIVE_UP_S = 120.
# For qcomgpsd's AT+QGPSXTRATIME: about twice the largest error seen. (Quectel's GNSS application
# note: default 3500 ms, anything lower counts as 3500 ms; no upper limit is given.)
CAR_CLOCK_UNCERTAINTY_MS = 30000

# Where the system time came from in this boot. tmpfs, so a reboot clears it with the time it describes.
TIME_SOURCE_PATH = "/dev/shm/songplus-time-source"
TIME_SOURCE_CAR = "car-clock"
TIME_SOURCE_GPS = "gps"


def decode_car_clock(dat: bytes) -> datetime.datetime | None:
  """The car clock in a 0x2B6 payload as naive UTC (what timed.set_time takes), or None if the bytes
  are not a real date and time."""
  if len(dat) < 6:
    return None
  yy, mo, dd, hh, mi, ss = dat[:6]
  try:
    local = datetime.datetime(2000 + yy, mo, dd, hh, mi, ss)
  except ValueError:
    return None
  return local - CAR_CLOCK_UTC_OFFSET


def plausible(t: datetime.datetime) -> bool:
  """Same window timed uses for GPS time."""
  return min_date() < t < MAX_DATE


class CarClockListener:
  """Reads 'can' messages until the car clock has been seen in two frames in a row that agree, returns
  that time once, and is done. Also done after GIVE_UP_S of CAN traffic without one."""

  def __init__(self, sock=None, give_up_s: float = GIVE_UP_S):
    self.sock = sock
    self.give_up_s = give_up_s
    self.first_can_ns: int | None = None
    self.prev: tuple[int, datetime.datetime] | None = None   # (logMonoTime, car time) of the last good frame
    self.done = False
    self.gave_up = False

  def update(self, msgs, now_ns: int) -> datetime.datetime | None:
    """`msgs`: 'can' events, oldest first. `now_ns`: time.monotonic_ns(), the clock logMonoTime is on.
    Returns the car time, moved on by the time since its frame was received, the first time there is one."""
    if self.done:
      return None
    for m in msgs:
      if self.first_can_ns is None:
        self.first_can_ns = m.logMonoTime
      for f in m.can:
        if f.address != CAR_CLOCK_ADDR or f.src != CAR_CLOCK_BUS:
          continue
        t = decode_car_clock(bytes(f.dat))
        if t is None or not plausible(t):
          self.prev = None
          continue
        if self.prev is not None:
          car_step = (t - self.prev[1]).total_seconds()
          mono_step = (m.logMonoTime - self.prev[0]) / 1e9
          if abs(car_step - mono_step) <= AGREE_TOLERANCE_S:
            self.done = True
            return t + datetime.timedelta(seconds=max(0, now_ns - m.logMonoTime) / 1e9)
        self.prev = (m.logMonoTime, t)
    if self.first_can_ns is not None and (now_ns - self.first_can_ns) / 1e9 > self.give_up_s:
      self.done = True
      self.gave_up = True
    return None


def set_time_source(source: str) -> None:
  """Raises OSError; timed logs it."""
  tmp = TIME_SOURCE_PATH + ".tmp"
  with open(tmp, "w") as f:
    f.write(source + "\n")
  os.replace(tmp, TIME_SOURCE_PATH)


def time_source() -> str:
  """TIME_SOURCE_CAR, TIME_SOURCE_GPS, or "" when timed has not set the time in this boot."""
  try:
    with open(TIME_SOURCE_PATH) as f:
      return f.read().strip()
  except OSError:
    return ""
