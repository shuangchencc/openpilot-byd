"""Song PLUS lane position: hold the car where the driver chose inside its lane (centred, or N cm left/right).

The driving model outputs a curvature, not a lane position. On this car it keeps the car parallel to the lane and pulls
it back to its own preferred spot only weakly (a ~10 s time constant at highway speed), and in the leftmost lane it
sits up to ~10-20 cm left of centre next to the barrier. So a small, slow, bounded curvature trim on top of the model
is enough to move the car's resting spot:

  measured position  p  = the car's centre relative to the centre of the lane the model sees (near lane lines, x = 0)
  target             t  = driver's offset (UI) + optional automatic step away from a close road edge (graded by how
                          close it is) + co-drive offset (below), clipped so the body keeps MIN_CLEARANCE_M from both
                          lines
  trim (lat. accel)  a  = K_FF * t + KP_A * e + I,  I' = KI_A * e,  e = low-passed (t - p),  |a| <= A_MAX,
                          |da/dt| <= A_RATE. K_FF * t is the push a target t (m from the lane centre) needs against the
                          model's own pull back to the centre, so a new target needs no integrator wind-up; I carries
                          only the model's own bias (e.g. its spot ~10 cm left in the leftmost lane)
  curvature trim     a / v^2, added to the model's desiredCurvature before clip_curvature (limits unchanged)

Co-drive ("人车共驾"; CoDrive below): leaning on the wheel moves the target. The low-passed driver
torque (carState.steeringTorque, + = wheel pushed left) at CODRIVE_T_ON or more one way starts a push; it lasts while the
torque stays at CODRIVE_T_KEEP or more that way and ends after CODRIVE_RELEASE_S below it. After CODRIVE_PUSH_S of
pushing (counted only while the trim is active and the curve allows it) the target moves toward the push at
CODRIVE_GAIN per unit of torque over CODRIVE_T_KEEP (at most CODRIVE_RATE_MAX), never more than CODRIVE_LEAD_M ahead of
the car, for at most CODRIVE_FOLLOW_MAX_S per push; on letting go (or at that limit) it stops where the car is. Then it
holds CODRIVE_HOLD_S and walks back to the setting at
CODRIVE_RETURN_RATE. A lane change clears it at once, CODRIVE_IDLE_CLEAR_S without openpilot steering clears it, and
so does a new offset setting (slider or the screen's 设为默认, which writes setting + co-drive as the new default).
Light pushes (below the 24 Nm of steeringPressed) do not move the wheel on this car: the EPS holds its angle, so the car
goes where the trim takes it. Firm steering (steeringPressed) is handled as before (the trim steps aside) and only
pauses a push.

The trim's status (state, target, setting, automatic step, co-drive offset, hold time left) goes to the onroad UI as
JSON on the registered, otherwise unused raw-data service STATUS_SERVICE (no cereal schema change, and it is logged).

It only acts while openpilot steers above V_MIN with both near lane lines confidently seen. During lane changes,
blinkers and driver steering (and SETTLE_S after them) the trim fades to zero within about a second; a lane change also
clears the integrator. Lines lost: the trim is held 1 s, then fades out. Lines (re)acquired or jumping: it holds still
for SETTLE_S before it trusts the new measurement. Car centre more than FAR_POS_M from the lane centre: treated like
lost lines. Every (re)start begins at the car's current position and walks the target over at TARGET_RATE.
In curves (the model's own plan turning harder than CURVE_A) the integrator holds: the model cuts the inside of curves
by its own choice, the proportional part leans against that, and an integrator learning it would carry it out of the
curve and push the car past the target afterwards (seen in simulation).

Sign convention: positions/offsets in metres, POSITIVE = RIGHT (the model's y axis); curvature positive = right turn
(openpilot's desiredCurvature on this car: corr 0.98 with the model's planned y at 30 m).

Settings come from a small JSON file the onroad UI writes (no new Params key, so no native rebuild):
  {"on": true, "offset_cm": 10, "auto": true, "mount_cm": 0}
  on         false (or no file) = model's own position, trim off
  offset_cm  driver's choice, + = right, clipped to +-MAX_OFFSET_CM
  auto       keep away from a road edge / barrier close beyond a lane line: AUTO_SHIFT_M when it is AUTO_EDGE_NEAR_M or
             closer, nothing from AUTO_EDGE_FAR_M on, in between in proportion (keep clear of a close barrier,
             centred when it is far; it used to be AUTO_SHIFT_M whenever the edge was within 1.3 m)
  mount_cm   the device camera's lateral position relative to the car's centre line, + = right of it (measured once)
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass

from openpilot.cereal import log

DEFAULT_SETTINGS_PATH = "/data/songplus-lane-offset.json"
SETTINGS_ENV = "SONGPLUS_LANE_OFFSET_FILE"

DT = 0.05                 # s, one modelV2 frame
MAX_OFFSET_CM = 30
MAX_MOUNT_CM = 15         # a device further off centre than this is a mounting problem, not a setting
OFFSET_STEP_CM = 5
CAR_WIDTH_M = 1.89        # Song PLUS DM-i body width
MIN_CLEARANCE_M = 0.30    # body to lane line, never aim closer than this
AUTO_SHIFT_M = 0.10       # the most the automatic step keeps away from a road edge
# The automatic step, graded. When driven in the leftmost lane (>= 43 km/h), the car sat about 10 cm farther right than
# in the inner lanes next to a barrier less than 0.6 m beyond the lane line, about 4 cm at 0.6-0.9 m and no farther right
# beyond that; the old rule (AUTO_SHIFT_M whenever the edge was within 1.3 m) sat 9-15 cm right of that at 0.6-1.2 m,
# most of the leftmost lane, and the driver pushed left against it 2-7 times as much as with the step off. Replayed on
# those drives this rule puts the target at +7.7 / +2.2 / 0 cm (p50) for edges < 0.6 / 0.6-0.9 / 0.9-1.2 m.
AUTO_EDGE_NEAR_M = 0.5    # road edge this close beyond the lane line (or closer): the full AUTO_SHIFT_M
AUTO_EDGE_FAR_M = 0.9     # this far or farther: no step; in between in proportion
AUTO_EDGE_MAX_M = 3.0     # only edge distances in (0, this) are measurements (the model's edge std < 0.5 as before)
AUTO_EDGE_TAU = 5.0       # s, low-pass on the edge distance: frame to frame it moves 4 cm (p50) to 24 cm (p99)
AUTO_EDGE_LOST_S = 3.0    # no measurement for this long = no edge (the step then walks back at TARGET_RATE)

V_MIN = 12.0              # m/s (43 km/h): below it the trim fades out
LINE_PROB_MIN = 0.6
LINE_STD_MAX = 0.3
WIDTH_MIN, WIDTH_MAX = 2.5, 4.8
JUMP_M = 0.25             # measured position moving more than this in one frame = lines swapped / re-detected
REACQ_GAP_S = 0.5         # lines back after a gap longer than this = treat like a jump (shorter dips are routine)
SETTLE_S = 2.0            # after a lane change, blinker, driver steering or a jump, wait before trimming again
LOST_HOLD_S = 1.0         # lines lost: hold the trim this long, then fade it out

KP_A = 0.25               # m/s^2 per m of error   (the best of a tuning sweep;
KI_A = 0.015              # m/s^2 per m per s       was 0.15 / 0.015 / 0.5 s before it)
# A_MAX was 0.08: on a highway drive (106 km/h, slider -30 cm) the trim sat at that limit 61-67 % of the time and the
# car moved only ~15 cm. Closed-loop stand-in calibrated there (worst case of model stiffness 0.35-0.7, damping 0.5/0.8,
# delay 0.25/0.5 s): 0.08 stops at -16 cm pinned; 0.20 with CURV_MAX = A_MAX / V_MIN^2 is never pinned; adding K_FF 0.3
# reaches 3 cm of a 30 cm step in 47 s (95 s without), overshoot <= 3.6 cm (K_FF 0.4: 12 s but 9.3 cm). At slider 0
# none of it changes the noise or |a|.
A_MAX = 0.20              # m/s^2, never more than this much sideways push from the trim
A_RATE = 0.04             # m/s^2 per s
K_FF = 0.3                # m/s^2 per m of target (from the lane centre): feedforward, see the top of the file
ERR_TAU = 0.3             # s, low-pass on the error (lane-line noise, wander)
FAR_POS_M = 0.5           # car centre this far from the lane centre = not a trimming situation: treat like lost lines
TARGET_RATE = 0.05        # m/s, how fast a new target is approached
FADE_TAU = 0.5            # s, trim fading out when stepping aside
LOST_TAU = 2.0            # s, trim fading out when lines are lost
CURV_MAX = A_MAX / V_MIN ** 2   # 1/m, absolute cap on the curvature trim (A_MAX at V_MIN; was 3e-4 before)
CURVE_A = 0.25            # m/s^2: the model's own plan turns harder than this = a curve, the integrator holds still

# Co-drive (see the top of the file): the target follows a push only after 3 s of pushing, and holds 30 s after letting go
CODRIVE_TORQUE_TAU = 0.5  # s, low-pass on carState.steeringTorque (Nm, + = wheel pushed left)
CODRIVE_T_ON = 12.0       # a push starts at this much torque one way
CODRIVE_T_KEEP = 8.0      # and lasts while it stays at or above this that way
CODRIVE_RELEASE_S = 0.5   # below CODRIVE_T_KEEP this long = let go
CODRIVE_PUSH_S = 3.0      # s of pushing (while following is allowed) before the target starts to move
CODRIVE_GAIN = 0.01       # m/s of target movement per Nm over CODRIVE_T_KEEP
CODRIVE_RATE_MAX = 0.06   # m/s
CODRIVE_LEAD_M = 0.15     # the target never gets more than this ahead of the car in the push's direction
CODRIVE_GLIDE_S = 1.5     # after letting go the target still follows the car this long if it goes on the push's way
CODRIVE_FOLLOW_MAX_S = 10.0  # one push moves the target at most this long (counted like CODRIVE_PUSH_S), then it stops
                          # where the car is until the hand lets go: 3 + 10 s stays clear of the car controller's 15 s
                          # sustained-push yield (opendbc byd SUSTAINED_PUSH_FRAMES), whose swing must not move it
CODRIVE_MAX_M = MAX_OFFSET_CM / 100.0   # setting + automatic step + co-drive together (unless the setting alone is more)
CODRIVE_CURVE_OUT_A = 1.0  # m/s^2: curves between CURVE_A and this follow only pushes toward the outside; harder: pause
CODRIVE_BLINKER_S = 3.0   # no pushes within this long after a blinker
CODRIVE_HOLD_S = 30.0     # after letting go: hold this long,
CODRIVE_RETURN_RATE = 0.01  # m/s, then back to the setting at this rate
CODRIVE_IDLE_CLEAR_S = 10.0  # openpilot not steering this long clears it
CODRIVE_SWAP_M = 0.8      # measured position jumping this much between two good frames = another lane (a lane change)
CODRIVE_SWAP_GAP_S = 10.0  # ... if those frames are at most this far apart

STATUS_SERVICE = "customReservedRawData0"   # registered in cereal/services.py, logged, unused by anything else
STATUS_PERIOD = 0.2       # s, controlsd publishes the status this often
STATUS_STALE_S = 1.0      # s, the UI hides what the status drives once it is this old


@dataclass(frozen=True)
class Settings:
  on: bool = False
  offset: float = 0.0     # m, + = right
  auto: bool = False
  mount: float = 0.0      # m, camera right of the car's centre line


def clamp(x: float, lo: float, hi: float) -> float:
  return lo if x < lo else hi if x > hi else x


def parse_settings(raw: bytes | str | None) -> Settings:
  """Tolerant parse: anything unreadable means off."""
  if not raw:
    return Settings()
  try:
    d = json.loads(raw)
    if not isinstance(d, dict):
      return Settings()
    off_cm = float(d.get("offset_cm", 0))
    mount_cm = float(d.get("mount_cm", 0))
    if not (math.isfinite(off_cm) and math.isfinite(mount_cm)):
      return Settings()
    return Settings(on=d.get("on") is True,
                    offset=clamp(round(off_cm), -MAX_OFFSET_CM, MAX_OFFSET_CM) / 100.0,
                    auto=d.get("auto") is True,
                    mount=clamp(mount_cm, -MAX_MOUNT_CM, MAX_MOUNT_CM) / 100.0)
  except (ValueError, TypeError, AttributeError):
    return Settings()


def settings_to_json(s: Settings) -> str:
  return json.dumps({"on": s.on, "offset_cm": int(round(s.offset * 100)), "auto": s.auto,
                     "mount_cm": int(round(s.mount * 100))})


def settings_path() -> str:
  return os.environ.get(SETTINGS_ENV, DEFAULT_SETTINGS_PATH)


def read_settings(path: str | None = None) -> Settings:
  try:
    with open(path or settings_path(), "rb") as f:
      return parse_settings(f.read())
  except OSError:
    return Settings()


def write_settings(s: Settings, path: str | None = None) -> None:
  """Atomic replace, so the reader never sees half a file."""
  path = path or settings_path()
  tmp = f"{path}.tmp{os.getpid()}"
  with open(tmp, "w") as f:
    f.write(settings_to_json(s))
  os.replace(tmp, path)


class SettingsReader:
  """Re-reads the settings file when its mtime changes, checking at most every `period` seconds."""

  def __init__(self, path: str | None = None, period: float = 0.5):
    self.path = path or settings_path()
    self.period = period
    self._next = -1e9
    self._mtime: float | None = None
    self.settings = Settings()

  def get(self, now: float) -> Settings:
    if now >= self._next:
      self._next = now + self.period
      try:
        mtime = os.stat(self.path).st_mtime
      except OSError:
        mtime = None
        self.settings = Settings()
      if mtime is not None and mtime != self._mtime:
        self.settings = read_settings(self.path)
      self._mtime = mtime
    return self.settings


def default_from_codrive(s: Settings, codrive: float) -> Settings | None:
  """设为默认: the setting plus the co-drive offset (m; the automatic step is not part of it) as the new default, on the
  slider's OFFSET_STEP_CM grid (halves away from 0), within +-MAX_OFFSET_CM. None when that is the setting already."""
  if not (s.on and math.isfinite(codrive)):
    return None
  steps = (s.offset + codrive) * 100.0 / OFFSET_STEP_CM
  cm = int(math.copysign(math.floor(abs(steps) + 0.5), steps)) * OFFSET_STEP_CM
  cm = int(clamp(cm, -MAX_OFFSET_CM, MAX_OFFSET_CM))
  if cm == int(round(s.offset * 100)):
    return None
  return Settings(s.on, cm / 100.0, s.auto, s.mount)


@dataclass(frozen=True)
class Status:
  """What controlsd tells the onroad UI (StatusReader); distances in m, + = right."""
  on: bool
  state: str              # LaneOffsetTrim.state
  target: float | None    # where the trim is taking the car now (None unless state == "active")
  setting: float          # the slider value controlsd is using
  auto: float             # the automatic step
  codrive: float          # the co-drive offset as applied (within the range; LaneOffsetTrim.codrive_effective)
  phase: str              # CoDrive.phase: idle | push | follow | capped | hold | return
  hold_left: float        # s of the hold still to go (0 outside "hold")

  @property
  def active(self) -> bool:
    return self.state == "active"


_PHASES = ("idle", "push", "follow", "capped", "hold", "return")
_STATES = ("off", "slow", "aside", "lost", "far", "settle", "active")


def parse_status(raw: bytes | str) -> Status:
  """Strict: anything unexpected raises ValueError (the UI then shows nothing that depends on it)."""
  try:
    d = json.loads(raw)
    if not isinstance(d, dict) or d.get("kind") != "lane_offset" or d.get("v") != 1:
      raise ValueError("not a version 1 lane_offset status")
    nums = [float(d[k]) / 100.0 for k in ("setting_cm", "auto_cm", "co_cm")] + [float(d["hold_s"])]
    target = d["target_cm"]
    target = None if target is None else float(target) / 100.0
    if not all(math.isfinite(x) for x in nums + ([] if target is None else [target])):
      raise ValueError("not finite")
    state, phase = d["state"], d["phase"]
    if state not in _STATES or phase not in _PHASES or not isinstance(d["on"], bool):
      raise ValueError("unknown state")
    return Status(d["on"], state, target, nums[0], nums[1], nums[2], phase, max(0.0, nums[3]))
  except (KeyError, TypeError, AttributeError) as e:
    raise ValueError(str(e)) from e


def _status_socket():
  """() -> (newest raw status bytes, its logMonoTime in s) or None, from STATUS_SERVICE (imported here: only the UI
  needs it)."""
  import openpilot.cereal.messaging as messaging
  sock = messaging.sub_sock(STATUS_SERVICE, conflate=True)

  def recv():
    m = messaging.recv_one_or_none(sock)
    return None if m is None else (bytes(getattr(m, STATUS_SERVICE)), m.logMonoTime * 1e-9)
  return recv


class StatusReader:
  """The onroad UI's side: get(now) = the newest Status, or None when there is none yet, it is older than `stale`, or
  anything at all went wrong. A failure never escapes; a socket that cannot be opened is not retried. Age = now (the
  UI's time.monotonic()) minus the message's logMonoTime (the same clock in every process on the device), so a status
  that sat in the queue does not count as new; a recv giving bytes alone (tests) is stamped with `now`."""

  def __init__(self, recv=None, stale: float = STATUS_STALE_S):
    self._recv = recv
    self._stale = stale
    self._broken = False
    self._last: Status | None = None
    self._t = -1e9

  def get(self, now: float) -> Status | None:
    if self._broken:
      return None
    try:
      if self._recv is None:
        self._recv = _status_socket()
    except Exception:
      self._broken = True
      return None
    try:
      got = self._recv()
      if got is not None:
        raw, t = got if isinstance(got, tuple) else (got, now)
        self._last, self._t = parse_status(raw), float(t)
    except Exception:
      self._last = None
    if self._last is None or now - self._t > self._stale:
      return None
    return self._last


@dataclass
class LanePosition:
  valid: bool
  pos: float = 0.0        # m, camera relative to the lane centre, + = right
  width: float = 0.0
  edge_left: float = math.inf   # m, how far the left road edge lies beyond the left lane line
  edge_right: float = math.inf


def _y0(line) -> float:
  xs, ys = line.x, line.y
  if len(ys) == 0:
    return math.nan
  if len(xs) == len(ys) and len(xs) > 1 and xs[0] > 0.0:
    # extrapolate back to the car the way the model's own points go
    return float(ys[0] - (ys[1] - ys[0]) * xs[0] / max(xs[1] - xs[0], 1e-3))
  return float(ys[0])


def lane_position(md) -> LanePosition:
  """Where the camera sits in the lane the model sees (modelV2 near lane lines 1 and 2 at x = 0)."""
  lines = md.laneLines
  probs = md.laneLineProbs
  stds = md.laneLineStds
  if len(lines) != 4 or len(probs) != 4 or len(stds) != 4:
    return LanePosition(False)
  yl, yr = _y0(lines[1]), _y0(lines[2])
  if not (math.isfinite(yl) and math.isfinite(yr)):
    return LanePosition(False)
  width = yr - yl
  ok = (probs[1] > LINE_PROB_MIN and probs[2] > LINE_PROB_MIN and stds[1] < LINE_STD_MAX and stds[2] < LINE_STD_MAX and
        WIDTH_MIN < width < WIDTH_MAX)
  edge_left = edge_right = math.inf
  edges, estd = md.roadEdges, md.roadEdgeStds
  if len(edges) == 2 and len(estd) == 2:
    el, er = _y0(edges[0]), _y0(edges[1])
    if math.isfinite(el) and estd[0] < 0.5:
      edge_left = yl - el
    if math.isfinite(er) and estd[1] < 0.5:
      edge_right = er - yr
  return LanePosition(ok, -(yl + yr) / 2.0, width, edge_left, edge_right)


class CoDrive:
  """The co-drive offset (m, + = right) on top of the setting and the automatic step; LaneOffsetTrim drives it.

  A push is watched from CODRIVE_T_ON on and lasts while the torque stays at CODRIVE_T_KEEP or more the same way (gone
  after CODRIVE_RELEASE_S below). Its time counts only while following is allowed: the trim active (>= V_MIN, both lines
  good, no settling, no firm steering) and the curve rule (straight, or a curve below CODRIVE_CURVE_OUT_A pushed toward
  its outside); otherwise it pauses, it does not restart. After CODRIVE_PUSH_S the offset moves (and an earlier push's
  hold / return stops there: the new one goes on from the current offset), for at most CODRIVE_FOLLOW_MAX_S (counted the
  same way): then it is put where the car is and the push is "capped": it follows no more, and letting go starts the
  hold right there (no snap, no glide: a swing of the car meanwhile, e.g. the car controller's sustained-push yield,
  does not move it). To move further: let go and push again. On letting go the offset becomes where the car is (the
  last place it was seen, if the lines are gone then), but only between where this push began moving it and where it got
  to (it never reverses the push). Then the hold / return runs by the clock from the moment of letting go; a new push
  that has not yet moved the offset does not stop it. A blinker (and CODRIVE_BLINKER_S after it), a lane change (or its
  pre-state) or openpilot not steering end a push like letting go."""

  def __init__(self):
    self.offset = 0.0
    self.dir = 0              # the push being watched: +1 = toward the right (torque < 0), -1 = left, 0 = none
    self.pushed_s = 0.0       # s of that push while following was allowed
    self.following = False    # it has moved (or is moving) the offset
    self.capped = False       # it has moved it for CODRIVE_FOLLOW_MAX_S: it waits for the hand to let go, nothing moves
    self.follow_s = 0.0       # s this push has moved the offset
    self.cleared = ""         # why the offset was last cleared (logs, tests)
    self._low_s = 0.0         # s below CODRIVE_T_KEEP (release debounce)
    self._start = 0.0         # offset when this push began to move it
    self._rel_t: float | None = None   # when the last moving push was let go (the hold / return clock)
    self._rel_offset = 0.0
    self._off_since: float | None = None   # openpilot not steering since
    self._rel_dir = 0
    self._glide_until = -1e9
    self._let_go = False      # the torque has dropped below CODRIVE_T_KEEP and the target was put at the car
    self.snapped = False      # this frame the target came back to the car (letting go): the trim drops the push at once
    self._snap_pending = False   # it came back while the trim was not active: tell the next active frame
    self._car: float | None = None   # where the car was (m, relative to the trim's target) in the last frame it was seen
    self._t: float | None = None
    self._now = 0.0

  def phase(self, now: float | None = None) -> str:
    now = self._now if now is None else now
    if self.following:
      return "follow"
    if self.capped:
      return "capped"
    if self._rel_t is not None:
      return "hold" if now - self._rel_t < CODRIVE_HOLD_S else "return"
    return "push" if self.dir else "idle"

  def hold_left(self, now: float) -> float:
    if self.following or self.capped or self._rel_t is None:
      return 0.0
    return max(0.0, CODRIVE_HOLD_S - (now - self._rel_t))

  def clear(self, why: str) -> None:
    if self.offset != 0.0 or self._rel_t is not None or self.following:
      self.cleared = why
    self.offset = 0.0
    self._rel_t = None
    self._end_push()

  def lat_off(self, now: float) -> None:
    """openpilot is not steering: a push ends (the offset stays), and CODRIVE_IDLE_CLEAR_S of it clears the offset."""
    self._now = now
    if self.dir:
      self._release(now, None, 0.0)
    if self._off_since is None:
      self._off_since = now
    self._tick_hold(now)
    if now - self._off_since >= CODRIVE_IDLE_CLEAR_S and (self.offset != 0.0 or self._rel_t is not None):
      self.clear("idle")
    self._t = now

  def step(self, now: float, torque: float, can_push: bool, can_follow: bool, curve_a: float, pos: float | None,
           base: float, lo: float, hi: float) -> None:
    """One modelV2 frame while openpilot steers. torque: low-passed, + = wheel pushed left. can_push: no blinker /
    lane change. can_follow: the trim is active (then pos = the car, base = the trim's target without co-drive, lo / hi
    = the range the two together may use; m, + = right). curve_a: the model's plan, m/s^2, + = right-hand curve."""
    dt = 0.0 if self._t is None else clamp(now - self._t, 0.0, 0.25)
    self._t, self._now = now, now
    self._off_since = None
    self.snapped = False
    self._tick_hold(now)
    if not can_follow:
      pos = None
    else:
      self.snapped, self._snap_pending = self._snap_pending, False
    if pos is not None:
      self._car = pos - base
    if self._rel_t is not None and now < self._glide_until and pos is not None:
      # just let go and the car still going the push's way (its own momentum and the trim's last push): the target
      # goes with it rather than pulling it back
      self._rel_offset = self._outward(self._rel_offset, self._rel_dir, pos, base, lo, hi)
      self.offset = self._rel_offset
    if self.dir == 0:
      if can_push and abs(torque) >= CODRIVE_T_ON:
        self._begin(-1 if torque > 0 else 1)
      return
    mag = -self.dir * torque    # how hard the wheel is pushed toward this push's side
    if not can_push:
      self._release(now, None, base)
      return
    if mag <= -CODRIVE_T_ON:    # pushed the other way now: that is a new push
      d = -self.dir
      self._release(now, pos, base)
      self._begin(d)
      return
    if mag < CODRIVE_T_KEEP:
      self._low_s += dt
      if self.following and pos is not None:
        if not self._let_go:
          self._snap(pos, base)   # perhaps letting go: the target stops leading the car at once (on again if it goes on)
          self._let_go = True
        else:
          self.offset = self._outward(self.offset, self.dir, pos, base, lo, hi)
      if self._low_s >= CODRIVE_RELEASE_S - 1e-9:
        self._release(now, pos, base, snap=False)
      return
    self._low_s = 0.0
    self._let_go = False
    if pos is None or not self._curve_ok(curve_a) or self.capped:
      return                    # paused (nothing counts, nothing moves), or capped (waiting for the hand to let go)
    self.pushed_s += dt
    if self.pushed_s < CODRIVE_PUSH_S - 1e-9:
      return
    if not self.following:
      self.following = True
      self._start = self.offset
      self._rel_t = None        # an earlier push's hold / return ends: this push goes on from the offset as it is
    self.follow_s += dt
    if self.follow_s >= CODRIVE_FOLLOW_MAX_S - 1e-9:
      self._snap(pos, base)     # one push has moved it long enough: it stays where the car is now
      self.following, self.capped = False, True
      return
    d = self.dir
    new = d * self.offset + min(CODRIVE_RATE_MAX, CODRIVE_GAIN * (mag - CODRIVE_T_KEEP)) * dt
    # never more than CODRIVE_LEAD_M ahead of the car and never past the range; neither limit pulls it back
    cap = min(CODRIVE_LEAD_M + d * (pos - base), (hi - base) if d > 0 else (base - lo))
    self.offset = d * min(new, max(d * self.offset, cap))

  def _curve_ok(self, a: float) -> bool:
    if abs(a) <= CURVE_A:
      return True
    inward = self.dir * a > 0   # pushing toward the inside of the bend
    return abs(a) <= CODRIVE_CURVE_OUT_A and not inward

  def _begin(self, d: int) -> None:
    self._end_push()
    self.dir = d

  def _end_push(self) -> None:
    self.dir = 0
    self.pushed_s = 0.0
    self.following = False
    self.capped = False
    self.follow_s = 0.0
    self._low_s = 0.0
    self._let_go = False

  def _snap(self, pos: float, base: float) -> None:
    """Stop where pushed: the target to where the car is, somewhere between where this push started and where it got to"""
    self._snap_rel(pos - base)

  def _snap_rel(self, car: float) -> None:
    lo, hi = sorted((self._start, self.offset))
    new = clamp(car, lo, hi)
    if abs(new - self.offset) > 1e-6:
      self.snapped = True
    self.offset = new

  @staticmethod
  def _outward(offset: float, d: int, pos: float, base: float, lo: float, hi: float) -> float:
    """the offset moved on to the car if the car is further the push's way (d), never back, never past the range"""
    lim = (hi - base) if d > 0 else (base - lo)
    g = d * (pos - base)
    if g <= d * offset:
      return offset
    return d * min(g, max(d * offset, lim))

  def _release(self, now: float, pos: float | None, base: float, snap: bool = True) -> None:
    """The push ends (let go, blinker, lane change, openpilot off, the other way). snap: put the target where the car
    is now (the debounce has done that already when it ends a push); with no car this frame (lines gone, the trim not
    active) where it was last seen, and the next active frame drops the push at once. A capped push keeps its spot."""
    if self.following:
      if pos is not None and snap:
        self._snap(pos, base)
      elif pos is None and not self._let_go and self._car is not None:
        self._snap_rel(self._car)
        self._snap_pending = self._snap_pending or self.snapped
      if self.offset != 0.0:
        self._rel_t, self._rel_offset, self._rel_dir = now, self.offset, self.dir
        self._glide_until = now + CODRIVE_GLIDE_S
    elif self.capped and self.offset != 0.0:
      self._rel_t, self._rel_offset, self._rel_dir = now, self.offset, self.dir
      self._glide_until = -1e9  # no glide: the spot is where the cap put it
    self._end_push()

  def _tick_hold(self, now: float) -> None:
    if self._rel_t is None or self.following:
      return
    m = max(0.0, abs(self._rel_offset) - CODRIVE_RETURN_RATE * max(0.0, now - self._rel_t - CODRIVE_HOLD_S))
    self.offset = math.copysign(m, self._rel_offset)
    if m == 0.0:
      self._rel_t = None
      self.offset = 0.0


class LaneOffsetTrim:
  """Call update() once per modelV2 frame; read .curvature (1/m, add to the model's desiredCurvature)."""

  def __init__(self, reader: SettingsReader | None = None):
    self.reader = reader or SettingsReader()
    self.curvature = 0.0
    self.accel = 0.0          # m/s^2, the trim as lateral acceleration
    self.integ = 0.0          # m/s^2
    self.err = 0.0            # m, low-passed target - position
    self.target = 0.0         # m, car centre relative to lane centre, + = right (rate-limited; setting + automatic step)
    self.target_eff = 0.0     # m, the target actually used: target + co-drive offset, within the range
    self.pos: float | None = None   # m, car centre, + = right (last valid)
    self.pos_lp = 0.0         # m, the same low-passed (ERR_TAU), while active
    self.auto_step = 0.0      # m, + = right: away from a left edge
    self.state = "off"        # off | slow | aside | lost | far | settle | active
    self.in_curve = False     # the model's plan turns harder than CURVE_A: the integrator holds
    self.codrive = CoDrive()
    self.torque = 0.0         # Nm, low-passed driver torque, + = wheel pushed left
    self._torque_t: float | None = None
    self._settings: Settings | None = None   # last settings seen (offset changes clear the co-drive offset)
    self._last_busy = -1e9
    self._last_valid = -1e9
    self._last_jump = -1e9
    self._last_blinker = -1e9
    self._edge: dict[str, float | None] = {"left": None, "right": None}   # m, low-passed edge distance per side
    self._edge_seen = {"left": -1e9, "right": -1e9}                       # when each side last had a measurement
    self._prev_raw: float | None = None   # last valid measurement
    self._swap_raw: float | None = None   # last valid measurement for the lane-swap test (kept while not steering)
    self._swap_t = -1e9

  def reset(self) -> None:
    """The trim (not the co-drive offset: that has its own clearing rules)."""
    self.curvature = self.accel = self.integ = self.err = 0.0
    self.in_curve = False
    self.pos = None
    self._prev_raw = None
    self.target = 0.0
    self.target_eff = 0.0
    self.auto_step = 0.0
    self._edge = {"left": None, "right": None}
    self._edge_seen = {"left": -1e9, "right": -1e9}

  def _fade(self, tau: float) -> None:
    k = math.exp(-DT / tau)
    self.accel *= k
    self.integ *= k

  def _edge_step(self, side: str, dist: float, now: float) -> float:
    """How far (m, >= 0) to keep away from the road edge on `side`, `dist` m beyond that side's lane line this frame."""
    if math.isfinite(dist) and 0.0 < dist < AUTO_EDGE_MAX_M:
      f = self._edge[side]
      if f is None or now - self._edge_seen[side] > AUTO_EDGE_LOST_S:
        f = dist                # first measurement, or the first after a long gap: start from it
      else:
        f += (1.0 - math.exp(-DT / AUTO_EDGE_TAU)) * (dist - f)
      self._edge[side] = f
      self._edge_seen[side] = now
    elif now - self._edge_seen[side] > AUTO_EDGE_LOST_S:
      self._edge[side] = None   # no edge seen for a while: nothing to keep away from
    f = self._edge[side]
    if f is None:
      return 0.0
    return AUTO_SHIFT_M * clamp((AUTO_EDGE_FAR_M - f) / (AUTO_EDGE_FAR_M - AUTO_EDGE_NEAR_M), 0.0, 1.0)

  def _auto(self, lp: LanePosition, now: float) -> float:
    # away from a left edge = right (+), from a right edge = left; edges close on both sides cancel out
    self.auto_step = self._edge_step("left", lp.edge_left, now) - self._edge_step("right", lp.edge_right, now)
    return self.auto_step

  def _filter_torque(self, torque: float, now: float) -> None:
    try:
      x = float(torque)
    except (TypeError, ValueError):
      x = 0.0
    if not math.isfinite(x):
      x = 0.0
    dt = 0.0 if self._torque_t is None else clamp(now - self._torque_t, 0.0, 1.0)
    self._torque_t = now
    if CODRIVE_TORQUE_TAU <= 0.0:
      self.torque = x
    else:
      self.torque += (1.0 - math.exp(-dt / CODRIVE_TORQUE_TAU)) * (x - self.torque)

  def _clear_codrive(self, why: str, fold: bool) -> None:
    """fold: the walked target takes over where the co-drive put it (no jump; it then walks to the new wish)."""
    if fold and self.state == "active":
      self.target = self.target_eff
    self.codrive.clear(why)

  def codrive_effective(self) -> float:
    """The co-drive offset as it is applied (m, + = right): what the range leaves of it (target_eff - target while
    active; otherwise setting + co-drive within +-CODRIVE_MAX_M). The screen's 共驾 text and 设为默认 use this."""
    co = self.codrive.offset
    if co == 0.0:
      return 0.0
    if self.state == "active":
      return self.target_eff - self.target
    s = self._settings or Settings()
    return clamp(s.offset + co, -CODRIVE_MAX_M, CODRIVE_MAX_M) - s.offset

  def update(self, md, v_ego: float, lat_active: bool, steering_pressed: bool, blinker: bool, now: float,
             torque: float = 0.0) -> float:
    """torque: carState.steeringTorque (Nm, + = wheel pushed left), for co-drive."""
    s = self.reader.get(now)
    self._filter_torque(torque, now)
    if blinker:
      self._last_blinker = now
    prev, self._settings = self._settings, s
    if not s.on:
      self.reset()
      self.codrive.clear("off")
      self._swap_raw = None
      self.state = "off"
      return self.curvature
    if prev is not None and prev.on and s.offset != prev.offset:
      self._clear_codrive("setting", fold=True)     # slider moved, or 设为默认 wrote setting + co-drive
    if not lat_active:
      self.reset()
      self.state = "off"
      self.codrive.lat_off(now)
      return self.curvature

    lp = lane_position(md)
    lcs = md.meta.laneChangeState
    lane_change = lcs != log.LaneChangeState.off
    changing = lcs in (log.LaneChangeState.laneChangeStarting, log.LaneChangeState.laneChangeFinishing)
    curve_a = md.action.desiredCurvature * v_ego * v_ego
    self.in_curve = abs(curve_a) > CURVE_A
    raw = lp.pos - s.mount if lp.valid else None
    if raw is not None:
      # lines first seen, back after a real gap, or moved by a lane's worth: let the measurement settle before trusting
      # it (dips of a frame or two in the line probability are routine and do not count)
      if self._prev_raw is None or now - self._last_valid > REACQ_GAP_S or abs(raw - self._prev_raw) > JUMP_M:
        self._last_jump = now
      self._prev_raw = raw
      # in another lane now (also after a lane change the model did not do): the position jumped by most of a lane
      if self._swap_raw is not None and now - self._swap_t <= CODRIVE_SWAP_GAP_S and abs(raw - self._swap_raw) > CODRIVE_SWAP_M:
        changing = True
      self._swap_raw, self._swap_t = raw, now
    if changing:
      self._clear_codrive("lane change", fold=False)
    if lane_change:
      self.integ = 0.0        # a new lane: whatever the old one needed does not carry over
    if lane_change or blinker or steering_pressed:
      self._last_busy = now
    if raw is not None:
      self._last_valid = now

    room = 0.0
    if v_ego < V_MIN:
      self.state = "slow"
      self._fade(FADE_TAU)
    elif now - self._last_busy < SETTLE_S:
      # stepping aside: the model does the lane change, the driver steers; the trim fades out quickly
      self.state = "aside"
      self.accel *= math.exp(-DT / FADE_TAU)
      self.err = 0.0
    elif raw is None:
      self.state = "lost"
      if now - self._last_valid > LOST_HOLD_S:
        self._fade(LOST_TAU)
    elif abs(raw) > FAR_POS_M:
      self.state = "far"      # e.g. still finishing a lane change, or the lines are not what they seem
      self.err = 0.0
      self._fade(LOST_TAU)
    elif now - self._last_jump < SETTLE_S:
      self.state = "settle"   # hold what we have, do not integrate on a measurement that just changed
      self.err = 0.0
    else:
      room = max(0.0, (lp.width - CAR_WIDTH_M) / 2.0 - MIN_CLEARANCE_M)
      if self.state != "active":
        # (re)start from where the car is, then walk the target over at TARGET_RATE: no step in the error (the
        # co-drive offset is kept: the walked part starts that much the other way)
        self.target = clamp(raw - self.codrive.offset, -room, room)
        self.err = 0.0
        self.pos_lp = raw
      self.state = "active"
      self.pos = raw
      self.pos_lp += (1.0 - math.exp(-DT / ERR_TAU)) * (raw - self.pos_lp)
      want = s.offset + (self._auto(lp, now) if s.auto else 0.0)
      # walk toward the wish, never past the room the lane leaves (the clamp also keeps a too-wide wish at the edge)
      self.target = clamp(self.target + clamp(want - self.target, -TARGET_RATE * DT, TARGET_RATE * DT), -room, room)

    active = self.state == "active"
    # co-drive range: setting + automatic step + co-drive within +-CODRIVE_MAX_M (or as far as the walked target alone
    # already is), and within the room the lane leaves
    lo = max(min(-CODRIVE_MAX_M, self.target), -room)
    hi = min(max(CODRIVE_MAX_M, self.target), room)
    can_push = not lane_change and now - self._last_blinker >= CODRIVE_BLINKER_S
    self.codrive.step(now, self.torque, can_push, active, curve_a, self.pos_lp if active else None, self.target, lo, hi)

    if active:
      assert raw is not None
      tgt = clamp(self.target + self.codrive.offset, lo, hi)
      self.target_eff = tgt
      e = tgt - raw
      self.err += (1.0 - math.exp(-DT / ERR_TAU)) * (e - self.err)
      ff = K_FF * tgt
      # integrate only while the output this frame would ask for (feedforward included) is not beyond A_MAX in the
      # direction the error pushes (anti-windup), and only on straight road: in curves the model cuts the inside by its
      # own choice (10-35 cm per m/s^2 on our drives); the proportional part leans against that, but an integrator
      # learning it would push the car past the target after the curve. So the integrator holds the straight-road
      # bias only.
      a_now = ff + KP_A * self.err + self.integ
      pinned = abs(a_now) >= A_MAX - 1e-6 and (self.err > 0) == (a_now > 0)
      if not pinned and not self.in_curve:
        self.integ = clamp(self.integ + KI_A * self.err * DT, -A_MAX, A_MAX)
      want_a = clamp(ff + KP_A * self.err + self.integ, -A_MAX, A_MAX)
      if self.codrive.snapped:
        # the co-drive target has just come back to the car (letting go): the push it no longer needs goes at once, not
        # at A_RATE, which would carry the car on past where it was let go (seen in simulation)
        self.accel = clamp(want_a, min(0.0, self.accel), max(0.0, self.accel))
      else:
        self.accel += clamp(want_a - self.accel, -A_RATE * DT, A_RATE * DT)

    v = max(v_ego, 1.0)
    self.curvature = clamp(self.accel / (v * v), -CURV_MAX, CURV_MAX)
    return self.curvature

  def status(self, now: float) -> dict:
    """For the onroad UI (parse_status reads it back); cm with one decimal. co_cm = the co-drive offset as applied
    (codrive_effective), co_raw_cm = CoDrive's own (beyond the range when that has shrunk; for the logs)."""
    s = self._settings or Settings()
    active = self.state == "active"
    return {"kind": "lane_offset", "v": 1, "on": s.on, "state": self.state,
            "target_cm": round(self.target_eff * 100.0, 1) if active else None,
            "setting_cm": round(s.offset * 100.0, 1), "auto_cm": round(self.auto_step * 100.0, 1) if s.auto else 0.0,
            "co_cm": round(self.codrive_effective() * 100.0, 1), "co_raw_cm": round(self.codrive.offset * 100.0, 1),
            "phase": self.codrive.phase(now), "hold_s": round(self.codrive.hold_left(now), 1),
            "push_s": round(self.codrive.pushed_s, 1), "follow_s": round(self.codrive.follow_s, 1),
            "torque": round(self.torque, 1), "accel": round(self.accel, 3)}

  def status_json(self, now: float) -> str:
    return json.dumps(self.status(now), separators=(",", ":"))
