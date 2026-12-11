"""Song PLUS: four following distances, chosen with the steering wheel's distance keys.

openpilot's three personalities become four levels, tuned for:
  1 city, close following: fairly aggressive, but never to the point of a collision
  2 city at higher speed, still fairly close
  3 comfortable following at higher speed
  4 higher speed, far: a safe long distance, especially for long trips

The stock ACC has four settings too. The distance keys (0x3B0 bit 15 nearer, bit 16 farther) move
ACC_HUD_ADAS.SET_DISTANCE one step per press while the stock ACC is on: 1 (nearest) .. 4, no wrap-around, 0 while
the ACC is off. The car keeps the setting across ACC off/on and ignition cycles (measured: 79 of 79 ACC starts). So
one press moves the stock ACC and openpilot together, and LEVEL_FILE keeps the level the way the car keeps its setting:

  card (DistanceLink)       writes {"level": n} when the stock setting changes to another 1..4, never for 0
  longitudinal planner      reads it at most every PERIOD_S (FollowLevel) and gives the MPC that level's t_follow
                            and jerk factor in place of the personality's
  screen (ar_long_switch)   reads it to show the level

No file, or one that does not hold a level 1..4: the planner uses the personality as upstream does
(LongitudinalPersonality). Only openpilot's own following changes: the stop distance stays STOP_DISTANCE (6 m),
which is compiled into the MPC.

While the panda only lets openpilot lower the stock ACC's request (LEVEL 2, RAISE False), the car follows at the
larger of the two gaps, the stock ACC's at its setting and openpilot's at the same level. The stock gaps measured in
steady following, raw gap over speed (22 routes): level 1 about 1.2 s (16 m at 40-60 km/h, 26 m at
60-80, 31 m at 80-100, 34 m at 100-130), level 2 about 1.6 s (33 / 42 / 58 m from 60 km/h up); none yet for 3 and 4.
"""
import json
import numbers
import os
import threading
import time
from typing import NamedTuple

from openpilot.common.swaglog import cloudlog

DEFAULT_LEVEL_FILE = "/data/songplus-follow.json"
LEVEL_FILE_ENV = "SONGPLUS_FOLLOW_FILE"
PERIOD_S = 0.5
SONG_PLUS = "BYD_SONG_PLUS_DMI_23"


class FollowProfile(NamedTuple):
  t_follow: float      # s: the gap the MPC keeps is STOP_DISTANCE + t_follow * v in steady following
  jerk_factor: float   # scales the MPC's cost on changing the acceleration: lower reacts sooner and harder


# The four, from the nearest. Level 1 was proposed at 0.90 s, but in the closed-loop simulation it hit a lead braking
# at -3 m/s^2 from 115 km/h, and with the current -2.0 floor a stopped car seen 200 m ahead at 90 km/h, where upstream's
# aggressive (1.25 s) stops with 2.5 m to spare. Level 1 is meant to be close but never to collide: first 1.20 s (1.7 m
# there) with jerk factor 0.5 (0.75 reacts too late at the short gap), then the chosen 1.10 s: there that case ends
# 0.1 m short (counted as a collision under 0.4 m), while with a -3.5 floor 1.10 s still stops for a lead braking at -5
# from 50 km/h (1.2 m) and at -3 from 115 km/h (2.1 m), where 1.00 s does not. On the car the stock ACC's own braking
# always passes.
# The tests pin these numbers on purpose.
LEVELS: dict[int, FollowProfile] = {
  1: FollowProfile(1.10, 0.50),   # 近: city, close, quickest; 1-7 m farther than the stock level 1 (21-41 m)
  2: FollowProfile(1.45, 0.75),   # 较近: city at higher speed; about the stock level 2 (upstream standard's gap)
  3: FollowProfile(1.75, 1.00),   # 舒适: comfortable at speed (upstream relaxed)
  4: FollowProfile(2.20, 1.00),   # 远: far, for long trips
}


def level_file() -> str:
  return os.environ.get(LEVEL_FILE_ENV, DEFAULT_LEVEL_FILE)


def is_level(x) -> bool:
  return isinstance(x, numbers.Integral) and not isinstance(x, bool) and int(x) in LEVELS


def parse_level(raw: bytes | str) -> int | None:
  """The level in a file's content; None when the content is not {"level": 1..4}."""
  try:
    d = json.loads(raw)
  except (ValueError, TypeError):
    return None
  if not isinstance(d, dict) or not is_level(d.get("level")):
    return None
  return int(d["level"])


def read_level(path: str | None = None) -> int | None:
  """The level the file holds; None without a file, or one that cannot be read or holds no level."""
  try:
    with open(path or level_file(), "rb") as f:
      raw = f.read(4096)
  except OSError:
    return None
  return parse_level(raw)


def write_level(level: int, path: str | None = None) -> None:
  """Atomically, and so that it survives the power being cut (the car cuts the device's power at ignition-off):
  temporary file, fsync, rename, fsync of the directory. Raises on anything but a level 1..4."""
  if not is_level(level):
    raise ValueError(f"not a following level: {level!r}")
  path = path or level_file()
  tmp = f"{path}.tmp{os.getpid()}"
  with open(tmp, "w") as f:
    f.write(json.dumps({"level": int(level)}) + "\n")
    f.flush()
    os.fsync(f.fileno())
  os.replace(tmp, path)
  dfd = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY)
  try:
    os.fsync(dfd)
  finally:
    os.close(dfd)


def profile(level: int | None) -> FollowProfile | None:
  return LEVELS.get(level) if is_level(level) else None


class FollowLevel:
  """The planner's (and the screen's) view of the file: re-reads it when its mtime, size or inode changes, looking at
  most every `period` s. `level` is None while there is no valid level."""
  def __init__(self, path: str | None = None, period: float = PERIOD_S):
    self.path = path or level_file()
    self.period = period
    self.level = read_level(self.path)
    self._stamp = self._file_stamp()
    self._next_check = 0.0

  def _file_stamp(self):
    try:
      st = os.stat(self.path)
      return (st.st_mtime_ns, st.st_size, st.st_ino)
    except FileNotFoundError:
      return None
    except OSError:
      return "error"

  def update(self, now: float) -> int | None:
    if now >= self._next_check:
      self._next_check = now + self.period
      stamp = self._file_stamp()
      if stamp != self._stamp:
        self._stamp = stamp
        self.level = read_level(self.path)
    return self.level

  def profile(self) -> FollowProfile | None:
    return profile(self.level)


class _Writer:
  """Writes the newest level asked for, off card's 100 Hz loop: write_level fsyncs, which can take tens of ms on the
  device, and card must not stall the CAN frames for it. One thread at a time; a level asked for while it writes is
  written right after (the newest wins). `failed` is set after a failed write, and nothing more is written."""
  def __init__(self, path: str):
    self.path = path
    self.lock = threading.Lock()
    self.pending: int | None = None
    self.busy = False
    self.failed = False

  def submit(self, level: int) -> None:
    with self.lock:
      if self.failed:
        return
      self.pending = level
      if self.busy:
        return
      self.busy = True
    threading.Thread(target=self._run, name="songplus-follow-write", daemon=True).start()

  def _run(self) -> None:
    while True:
      with self.lock:
        level, self.pending = self.pending, None
        if level is None:
          self.busy = False
          return
      try:
        write_level(level, self.path)
        p = LEVELS[level]
        cloudlog.event("songplus follow level", level=level, t_follow=p.t_follow, jerk_factor=p.jerk_factor)
      except Exception:
        cloudlog.exception("songplus follow level: writing the level failed, the link is off for this drive")
        with self.lock:
          self.failed = True
          self.pending = None
          self.busy = False
        return

  def wait(self, timeout: float = 5.0) -> bool:
    """For tests and on-device checks: True once nothing is being written."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
      with self.lock:
        if not self.busy:
          return True
      time.sleep(0.005)
    return False


class DistanceLink:
  """card's side: follows the stock ACC's distance setting into the level file. Never raises, never blocks card's
  loop: the file is written by _Writer's thread. Only on the Song PLUS with openpilot longitudinal, and not in a
  replay (card.py's REPLAY), which must not change the car's level."""
  def __init__(self, CP, path: str | None = None):
    self.enabled = (CP.brand == "byd" and CP.carFingerprint == SONG_PLUS and bool(CP.openpilotLongitudinalControl)
                    and "REPLAY" not in os.environ)
    self.written: int | None = None   # the level the file holds, as far as this drive knows
    self.ignored_logged = False
    self.writer: _Writer | None = None
    if self.enabled:
      try:
        path = path or level_file()
        self.writer = _Writer(path)
        self.written = read_level(path)   # a file that already holds the car's setting is not written again
      except Exception:
        cloudlog.exception("songplus follow level: the link could not start, it is off for this drive")
        self.enabled = False

  def update(self, set_distance) -> None:
    if not self.enabled:
      return
    try:
      if self.writer.failed:
        self.enabled = False
        return
      if set_distance == 0:    # the stock ACC is off: the car keeps its setting, and so does the file
        return
      if not is_level(set_distance):
        if not self.ignored_logged:
          self.ignored_logged = True
          cloudlog.warning(f"songplus follow level: stock distance setting {set_distance!r} is not 1-4, not followed")
        return
      level = int(set_distance)
      if level == self.written:
        return
      self.writer.submit(level)
      self.written = level
    except Exception:
      cloudlog.exception("songplus follow level: the link failed, it is off for this drive")
      self.enabled = False
