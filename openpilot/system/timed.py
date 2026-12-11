#!/usr/bin/env python3
import datetime
import subprocess
import time
from typing import NoReturn

import openpilot.cereal.messaging as messaging
from openpilot.common.time_helpers import min_date, MAX_DATE, system_time_valid
from openpilot.common.swaglog import cloudlog
from openpilot.common.params import Params
from openpilot.common.gps import get_gps_location_service
from openpilot.system.car_clock import CarClockListener, TIME_SOURCE_CAR, TIME_SOURCE_GPS, set_time_source, time_source

# Song PLUS: once the time came from the car's clock, the next GPS fix corrects it if they differ by more than this
GPS_AFTER_CAR_MIN_DIFF = datetime.timedelta(seconds=1)


def utc_now() -> datetime.datetime:
  return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def set_time(new_time, min_diff=datetime.timedelta(seconds=10)) -> bool:
  """Set the system clock to new_time (naive UTC) unless it is already within min_diff of it.
  True if the clock now agrees with new_time to within min_diff, False if setting it failed."""
  diff = utc_now() - new_time
  if abs(diff) < min_diff:
    cloudlog.debug(f"Time diff too small: {diff}")
    return True

  cloudlog.debug(f"Setting time to {new_time}")
  try:
    subprocess.run(f"TZ=UTC date -s '{new_time}'", shell=True, check=True)
  except subprocess.CalledProcessError:
    cloudlog.exception("timed.failed_setting_time")
    return False
  return True


def write_time_source(source: str) -> None:
  try:
    set_time_source(source)
  except OSError:
    cloudlog.exception("timed.time_source_write_failed")


def car_clock_step(listener: CarClockListener) -> CarClockListener | None:
  """Song PLUS (system/car_clock.py): one step of taking the time from the car's clock while the system
  time is not valid. Returns the listener while it should go on listening, None when it is finished."""
  if system_time_valid():
    cloudlog.warning("timed: the system time became valid before the car clock was read; not using the car clock")
    return None
  t = listener.update(messaging.drain_sock(listener.sock), time.monotonic_ns())
  if t is not None:
    cloudlog.warning(f"timed: setting the time from the car clock (0x2B6): {t} UTC")
    if set_time(t):
      write_time_source(TIME_SOURCE_CAR)
  elif listener.gave_up:
    cloudlog.error(f"timed: no usable car clock (0x2B6) in {listener.give_up_s:.0f} s of CAN; waiting for GPS or NTP")
  return None if listener.done else listener


def gps_step(gps_time: datetime.datetime, age_s: float) -> None:
  """Set the time from a GPS fix. `age_s`: how long ago the fix was published."""
  if time_source() == TIME_SOURCE_CAR:
    # Song PLUS: the time came from the car's clock, which runs up to ~14 s slow (car_clock.py).
    # Correct it with this fix even by less than 10 s, adding back the time the fix spent queued.
    fixed = gps_time + datetime.timedelta(seconds=max(0., age_s))
    off_s = (utc_now() - fixed).total_seconds()
    cloudlog.warning(f"timed: first GPS fix after the car clock: the system clock was off by {off_s:+.1f} s")
    if set_time(fixed, GPS_AFTER_CAR_MIN_DIFF):
      write_time_source(TIME_SOURCE_GPS)
    return
  set_time(gps_time)


def main() -> NoReturn:
  """
    timed has two responsibilities:
    - getting the current time from GPS
    - publishing the time in the logs

    AGNOS will also use NTP to update the time.
    Song PLUS: and at boot, before either of them, the car's own clock (system/car_clock.py).
  """

  params = Params()
  gps_location_service = get_gps_location_service(params)

  pm = messaging.PubMaster(['clocks'])
  sm = messaging.SubMaster([gps_location_service])
  car_clock = CarClockListener(messaging.sub_sock('can')) if not system_time_valid() else None
  while True:
    sm.update(1000)

    msg = messaging.new_message('clocks')
    msg.valid = system_time_valid()
    msg.clocks.wallTimeNanos = time.time_ns()
    pm.send('clocks', msg)

    if car_clock is not None:
      car_clock = car_clock_step(car_clock)

    gps = sm[gps_location_service]
    gps_time = datetime.datetime.fromtimestamp(gps.unixTimestampMillis / 1000., datetime.UTC).replace(tzinfo=None)
    age_s = time.monotonic() - sm.logMonoTime[gps_location_service] / 1e9
    if not sm.updated[gps_location_service] or age_s > 2.0:
      continue
    if not gps.hasFix:
      continue
    if gps_time < min_date() or gps_time > MAX_DATE:
      continue

    gps_step(gps_time, age_s)
    time.sleep(10)

if __name__ == "__main__":
  main()
