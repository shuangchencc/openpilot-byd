import json
import math
import os
import tempfile
import unittest
from types import SimpleNamespace

from openpilot.cereal import log, messaging
from openpilot.selfdrive.controls.lib import lane_offset as LO
from openpilot.selfdrive.controls.lib.lane_offset import LaneOffsetTrim, SettingsReader, Settings

X = [0.0, 0.25, 1.0, 2.25, 4.0, 6.25, 9.0]
OFF = log.LaneChangeState.off
STARTING = log.LaneChangeState.laneChangeStarting


def line(y0):
  return SimpleNamespace(x=X, y=[y0] * len(X))


def md(pos=0.0, width=3.2, probs=(0.1, 0.95, 0.95, 0.5), stds=(0.4, 0.05, 0.05, 0.2), edge_left=4.5, edge_right=3.0,
       lane_change=OFF, k_plan=0.0):
  """modelV2 with the camera `pos` m RIGHT of the lane centre; road edges that far beyond the near lines; the model's
  own desiredCurvature `k_plan` (1/m, + = right turn)"""
  yl, yr = -width / 2 - pos, width / 2 - pos
  return SimpleNamespace(laneLines=[line(yl - 3.5), line(yl), line(yr), line(yr + 3.5)], laneLineProbs=list(probs),
                         laneLineStds=list(stds), roadEdges=[line(yl - edge_left), line(yr + edge_right)],
                         roadEdgeStds=[0.2, 0.2], meta=SimpleNamespace(laneChangeState=lane_change),
                         action=SimpleNamespace(desiredCurvature=k_plan))


class FixedReader:
  def __init__(self, s: Settings):
    self.settings = s

  def get(self, now):
    return self.settings


def run(trim, frames, t0=0.0, v=25.0, active=True, pressed=False, blinker=False, torque=0.0, **kw):
  """feed `frames` identical modelV2 frames, returns the time after the last one"""
  t = t0
  for _ in range(frames):
    trim.update(md(**kw), v, active, pressed, blinker, t, torque=torque)
    t += LO.DT
  return t


class TestSettings(unittest.TestCase):
  def test_parse(self):
    s = LO.parse_settings(b'{"on": true, "offset_cm": 12, "auto": true, "mount_cm": -4}')
    self.assertEqual(s, Settings(True, 0.12, True, -0.04))

  def test_bad_or_missing_means_off(self):
    for raw in (None, b"", b"{", b"[1]", b'{"on": "yes"}', b'{"on": true, "offset_cm": "x"}', b'{"on": true, "offset_cm": NaN}'):
      with self.subTest(raw=raw):
        self.assertFalse(LO.parse_settings(raw).on)

  def test_clamped(self):
    s = LO.parse_settings(b'{"on": true, "offset_cm": 99, "mount_cm": -99}')
    self.assertAlmostEqual(s.offset, LO.MAX_OFFSET_CM / 100)
    self.assertAlmostEqual(s.mount, -LO.MAX_MOUNT_CM / 100)

  def test_roundtrip_and_reader(self):
    with tempfile.TemporaryDirectory() as d:
      p = os.path.join(d, "lo.json")
      r = SettingsReader(p, period=0.5)
      self.assertFalse(r.get(0.0).on)                 # no file yet
      LO.write_settings(Settings(True, -0.10, False, 0.0), p)
      self.assertFalse(r.get(0.2).on)                 # not re-checked before the period
      self.assertEqual(r.get(0.6), Settings(True, -0.10, False, 0.0))
      with open(p) as f:
        self.assertEqual(json.load(f)["offset_cm"], -10)
      LO.write_settings(Settings(True, 0.05, True, 0.0), p)
      st = os.stat(p)
      os.utime(p, (st.st_atime, st.st_mtime + 2))      # coarse file-system clocks: make the change visible
      self.assertEqual(r.get(1.2), Settings(True, 0.05, True, 0.0))
      os.unlink(p)
      self.assertFalse(r.get(1.8).on)                 # file removed: off again


class TestLanePosition(unittest.TestCase):
  def test_position_and_edges(self):
    lp = LO.lane_position(md(pos=0.12, width=3.3, edge_left=0.7, edge_right=3.0))
    self.assertTrue(lp.valid)
    self.assertAlmostEqual(lp.pos, 0.12)
    self.assertAlmostEqual(lp.width, 3.3)
    self.assertAlmostEqual(lp.edge_left, 0.7)
    self.assertAlmostEqual(lp.edge_right, 3.0)

  def test_invalid(self):
    for kw in ({"probs": (0.1, 0.4, 0.95, 0.5)}, {"stds": (0.4, 0.5, 0.05, 0.2)}, {"width": 2.2}, {"width": 5.2}):
      with self.subTest(**{k: str(v) for k, v in kw.items()}):
        self.assertFalse(LO.lane_position(md(**kw)).valid)

  def test_real_message(self):
    m = messaging.new_message('modelV2').modelV2
    self.assertFalse(LO.lane_position(m).valid)        # empty lists
    lines = m.init('laneLines', 4)
    for ln, y in zip(lines, (-5.0, -1.5, 1.7, 5.0), strict=True):
      ln.x, ln.y = X, [y] * len(X)
    m.laneLineProbs, m.laneLineStds = [0.1, 0.9, 0.9, 0.5], [0.3, 0.05, 0.05, 0.2]
    lp = LO.lane_position(m)
    self.assertTrue(lp.valid)
    self.assertAlmostEqual(lp.pos, -0.1, places=5)     # camera 10 cm left of the centre
    self.assertEqual(lp.edge_left, math.inf)           # no road edges in the message


class TestTrim(unittest.TestCase):
  def setUp(self):
    self.trim = LaneOffsetTrim(FixedReader(Settings(on=True)))

  def test_off_does_nothing(self):
    for s in (Settings(on=False, offset=0.2), Settings(on=True)):
      trim = LaneOffsetTrim(FixedReader(s))
      run(trim, 200, pos=-0.15, active=(s.on is False))
      if not s.on:
        self.assertEqual(trim.curvature, 0.0)
        self.assertEqual(trim.state, "off")
    trim = LaneOffsetTrim(FixedReader(Settings(on=True)))
    run(trim, 200, pos=-0.15, active=False)            # openpilot not steering
    self.assertEqual(trim.curvature, 0.0)

  def test_switching_off_drops_everything_at_once(self):
    for off in ({"settings": Settings(on=False)}, {"active": False}):
      with self.subTest(**{k: str(v) for k, v in off.items()}):
        reader = FixedReader(Settings(on=True))
        trim = LaneOffsetTrim(reader)
        t = run(trim, 600, pos=-0.2)
        self.assertGreater(trim.curvature, 0)
        if "settings" in off:
          reader.settings = off["settings"]
        run(trim, 1, t0=t, pos=-0.2, active=off.get("active", True))
        self.assertEqual((trim.curvature, trim.accel, trim.integ, trim.state), (0.0, 0.0, 0.0, "off"))

  def test_pushes_toward_target(self):
    # car 15 cm left of centre, target centre: the trim asks for a right (positive) curvature, and the opposite case
    for pos, sign in ((-0.15, 1), (0.15, -1)):
      with self.subTest(pos=pos):
        trim = LaneOffsetTrim(FixedReader(Settings(on=True)))
        run(trim, 600, pos=pos)
        self.assertEqual(trim.state, "active")
        self.assertGreater(sign * trim.curvature, 0)
        self.assertGreater(sign * trim.integ, 0)

  def test_offset_setting_direction(self):
    # sitting exactly in the centre, 'right 10 cm' must push right, 'left 10 cm' left
    for off, sign in ((0.10, 1), (-0.10, -1)):
      trim = LaneOffsetTrim(FixedReader(Settings(on=True, offset=off)))
      run(trim, 400, pos=0.0)
      self.assertGreater(sign * trim.curvature, 0, off)

  def test_mount_offset(self):
    # camera 5 cm right of the car centre and reading +5 cm: the car is centred, nothing to do
    trim = LaneOffsetTrim(FixedReader(Settings(on=True, mount=0.05)))
    run(trim, 600, pos=0.05)
    self.assertAlmostEqual(trim.accel, 0.0, places=6)

  def test_bounded(self):
    # a car that never moves (open loop) must not wind the trim past its limits
    for v in (12.5, 25.0, 33.0):
      trim = LaneOffsetTrim(FixedReader(Settings(on=True, offset=0.3)))
      t = run(trim, 20 * 120, v=v, pos=-0.45, width=4.6)
      self.assertLessEqual(abs(trim.accel), LO.A_MAX + 1e-9)
      self.assertLessEqual(abs(trim.curvature), min(LO.CURV_MAX, LO.A_MAX / v**2) + 1e-12)
      # anti-windup: pinned at the limit, the integrator stops instead of filling up to it
      self.assertLess(trim.integ, 0.5 * LO.A_MAX)
      # a push fades the output but keeps the integrator; winding on while the output ramps back stays bounded too
      for _ in range(5):
        t = run(trim, 60, t0=t, v=v, pos=-0.45, width=4.6, pressed=True)
        t = run(trim, 200, t0=t, v=v, pos=-0.45, width=4.6)
        self.assertLessEqual(abs(trim.integ), LO.A_MAX + 1e-9)
        self.assertLessEqual(abs(trim.accel), LO.A_MAX + 1e-9)

  def test_rate_limited(self):
    prev = 0.0
    t = 0.0
    # a slow approach, then the measured position stepping 24 cm in one frame (just under a 'jump')
    for pos, frames in ((-0.45, 400), (-0.2, 200), (0.04, 200)):
      for _ in range(frames):
        self.trim.update(md(pos=pos), 25.0, True, False, False, t)
        self.assertLessEqual(abs(self.trim.accel - prev), LO.A_RATE * LO.DT + 1e-12)
        prev = self.trim.accel
        t += LO.DT
    self.assertEqual(self.trim.state, "active")

  def test_target_clamped_by_lane_width(self):
    # 2.6 m lane, 1.89 m car, 0.3 m clearance to each line: a 30 cm wish becomes 5.5 cm; a 2.5x m lane: about centre
    for width, room in ((2.6, 0.055), (3.2, 0.355), (2.51, 0.01)):
      with self.subTest(width=width):
        trim = LaneOffsetTrim(FixedReader(Settings(on=True, offset=0.3)))
        run(trim, 600, pos=0.0, width=width)
        self.assertAlmostEqual(trim.target, min(room, 0.3), places=6)
        trim = LaneOffsetTrim(FixedReader(Settings(on=True, offset=-0.3)))
        run(trim, 600, pos=0.0, width=width)
        self.assertAlmostEqual(trim.target, -min(room, 0.3), places=6)

  def test_target_walks(self):
    trim = LaneOffsetTrim(FixedReader(Settings(on=True, offset=0.2)))
    run(trim, 41, pos=0.0)                            # 2 s settle (first acquisition), then 1 frame active
    self.assertEqual(trim.state, "active")
    self.assertLessEqual(trim.target, LO.TARGET_RATE * LO.DT + 1e-9)
    run(trim, 40, t0=41 * LO.DT, pos=0.0)
    self.assertAlmostEqual(trim.target, LO.TARGET_RATE * 41 * LO.DT, places=6)

  def test_steps_aside(self):
    for kw, state in (({"lane_change": STARTING}, "aside"), ({"blinker": True}, "aside"), ({"pressed": True}, "aside"),
                      ({"v": 10.0}, "slow")):
      with self.subTest(state=state, **{k: str(v) for k, v in kw.items()}):
        trim = LaneOffsetTrim(FixedReader(Settings(on=True)))
        t = run(trim, 600, pos=-0.2)
        a0 = trim.accel
        self.assertGreater(a0, 0.01)
        t = run(trim, 40, t0=t, pos=-0.2, **kw)          # 2 s
        self.assertEqual(trim.state, state)
        self.assertLess(abs(trim.accel), 0.05 * a0)    # faded within 2 s
        # and it waits SETTLE_S after the event before trimming again
        if state == "aside":
          t = run(trim, 20, t0=t, pos=-0.2)
          self.assertEqual(trim.state, "aside")
          run(trim, 30, t0=t, pos=-0.2)
          self.assertEqual(trim.state, "active")

  def test_curve_holds_integrator(self):
    # straight road: the integrator learns the bias (car 10 cm left of the target)
    v = 25.0
    trim = LaneOffsetTrim(FixedReader(Settings(on=True)))
    t = run(trim, 600, v=v, pos=-0.1)
    i0 = trim.integ
    self.assertGreater(i0, 0.01)
    self.assertFalse(trim.in_curve)
    # the model's plan turning harder than CURVE_A either way, the car cut 10 cm right of the target: the integrator
    # holds, the proportional part leans against the cut
    for k in (1.2 * LO.CURVE_A / v**2, -1.2 * LO.CURVE_A / v**2):
      with self.subTest(k=k):
        t = run(trim, 400, t0=t, v=v, pos=0.1, k_plan=k)
        self.assertEqual(trim.state, "active")
        self.assertTrue(trim.in_curve)
        self.assertEqual(trim.integ, i0)
        self.assertAlmostEqual(trim.accel, i0 - LO.KP_A * 0.1, places=4)
    # a gentle bend below CURVE_A is straight road for the integrator
    run(trim, 200, t0=t, v=v, pos=0.1, k_plan=0.8 * LO.CURVE_A / v**2)
    self.assertFalse(trim.in_curve)
    self.assertLess(trim.integ, i0 - 0.001)

  def test_curve_detection_reads_the_model_not_the_trim(self):
    # the freeze looks at the model's own plan (modelV2 as received; controlsd adds the trim afterwards), never at the
    # trim on top of it: a plan just under CURVE_A plus a trim pushing the same way is still straight road
    v = 25.0
    k = 0.9 * LO.CURVE_A / v**2
    trim = LaneOffsetTrim(FixedReader(Settings(on=True)))
    t = run(trim, 600, v=v, pos=-0.1, k_plan=k)          # open loop: the car stays 10 cm left, the trim pushes right
    self.assertLess(trim.accel, LO.A_MAX - 0.01)         # not pinned, so the integrator is free to run
    self.assertGreater((k + trim.curvature) * v**2, LO.CURVE_A)
    self.assertFalse(trim.in_curve)
    i0 = trim.integ
    run(trim, 20, t0=t, v=v, pos=-0.1, k_plan=k)
    self.assertGreater(trim.integ, i0)

  def test_lane_change_clears_integrator_push_does_not(self):
    trim = LaneOffsetTrim(FixedReader(Settings(on=True)))
    t = run(trim, 600, pos=-0.2)
    i0 = trim.integ
    self.assertGreater(i0, 0)
    t = run(trim, 2, t0=t, pos=-0.2, pressed=True)
    self.assertAlmostEqual(trim.integ, i0)
    run(trim, 2, t0=t, pos=-0.2, lane_change=STARTING)
    self.assertEqual(trim.integ, 0.0)

  def test_lost_lines_hold_then_fade(self):
    t = run(self.trim, 600, pos=-0.2)
    a0 = self.trim.accel
    t = run(self.trim, 10, t0=t, pos=-0.2, probs=(0.1, 0.3, 0.3, 0.5))     # 0.5 s: held
    self.assertEqual(self.trim.state, "lost")
    self.assertAlmostEqual(self.trim.accel, a0)
    run(self.trim, 120, t0=t, pos=-0.2, probs=(0.1, 0.3, 0.3, 0.5))        # 6 s: faded
    self.assertLess(abs(self.trim.accel), 0.2 * a0)

  def test_jump_settles_first(self):
    t = run(self.trim, 600, pos=-0.2)
    i0 = self.trim.integ
    t = run(self.trim, 1, t0=t, pos=0.2)              # lines jump 40 cm in one frame
    self.assertEqual(self.trim.state, "settle")
    run(self.trim, 30, t0=t, pos=0.2)
    self.assertEqual(self.trim.state, "settle")
    self.assertAlmostEqual(self.trim.integ, i0)       # nothing integrated on the new reading yet

  def test_short_dip_is_not_a_reacquisition(self):
    weak = (0.1, 0.3, 0.3, 0.5)
    t = run(self.trim, 600, pos=-0.2)
    t = run(self.trim, 3, t0=t, pos=-0.2, probs=weak)        # 0.15 s dip, as seen ~4 times a minute in our logs
    run(self.trim, 1, t0=t, pos=-0.2)
    self.assertEqual(self.trim.state, "active")
    t = run(self.trim, 15, t0=t + LO.DT, pos=-0.2, probs=weak)  # 0.75 s gap: the measurement has to settle again
    run(self.trim, 1, t0=t, pos=-0.2)
    self.assertEqual(self.trim.state, "settle")

  def test_jump_across_a_dip(self):
    t = run(self.trim, 600, pos=-0.2)
    t = run(self.trim, 2, t0=t, pos=-0.2, probs=(0.1, 0.3, 0.3, 0.5))
    run(self.trim, 1, t0=t, pos=0.2)                          # back after 0.1 s but 40 cm away
    self.assertEqual(self.trim.state, "settle")

  def test_far_from_centre(self):
    run(self.trim, 200, pos=0.7)
    self.assertEqual(self.trim.state, "far")
    self.assertAlmostEqual(self.trim.accel, 0.0)

  def test_auto_graded_by_edge_distance(self):
    # leftmost lane: the closer the barrier beyond the left line, the farther right
    for edge, step in ((0.3, LO.AUTO_SHIFT_M), (0.5, LO.AUTO_SHIFT_M), (0.7, LO.AUTO_SHIFT_M / 2), (0.9, 0.0), (1.2, 0.0)):
      trim = LaneOffsetTrim(FixedReader(Settings(on=True, auto=True)))
      run(trim, 400, pos=0.0, edge_left=edge, edge_right=3.0)
      self.assertAlmostEqual(trim.auto_step, step, places=6, msg=f"edge {edge}")
      self.assertAlmostEqual(trim.target, step, places=6, msg=f"edge {edge}")
    trim = LaneOffsetTrim(FixedReader(Settings(on=True, auto=True)))
    run(trim, 400, pos=0.0, edge_left=0.4, edge_right=3.0)
    self.assertGreater(trim.curvature, 0)

  def test_auto_right_edge_and_both(self):
    # right edge close instead: to the left; both close (narrow road): they cancel out
    trim = LaneOffsetTrim(FixedReader(Settings(on=True, auto=True)))
    run(trim, 400, pos=0.0, edge_left=4.0, edge_right=0.6)
    self.assertAlmostEqual(trim.auto_step, -0.75 * LO.AUTO_SHIFT_M, places=6)
    trim = LaneOffsetTrim(FixedReader(Settings(on=True, auto=True)))
    run(trim, 400, pos=0.0, edge_left=0.6, edge_right=0.6)
    self.assertAlmostEqual(trim.auto_step, 0.0, places=9)
    # auto off: no step
    trim = LaneOffsetTrim(FixedReader(Settings(on=True, auto=False)))
    run(trim, 400, pos=0.0, edge_left=0.4)
    self.assertEqual(trim.target, 0.0)

  def test_auto_edge_is_low_passed(self):
    trim = LaneOffsetTrim(FixedReader(Settings(on=True, auto=True)))
    t = run(trim, 200, pos=0.0, edge_left=1.0)                 # 10 s with the barrier 1 m out: centred
    self.assertEqual(trim.auto_step, 0.0)
    t = run(trim, 20, t0=t, pos=0.0, edge_left=0.4)            # 1 s at 0.4 m: barely started
    self.assertLess(trim.auto_step, 0.01)
    t = run(trim, 80, t0=t, pos=0.0, edge_left=0.4)            # 5 s: f = 0.4 + 0.6 e^-1
    f = 0.4 + 0.6 * math.exp(-1.0)
    self.assertAlmostEqual(trim.auto_step, LO.AUTO_SHIFT_M * (0.9 - f) / 0.4, places=3)
    run(trim, 300, t0=t, pos=0.0, edge_left=0.4)               # 20 s: all the way
    self.assertAlmostEqual(trim.auto_step, LO.AUTO_SHIFT_M, places=3)

  def test_auto_single_frame_spike_does_nothing(self):
    trim = LaneOffsetTrim(FixedReader(Settings(on=True, auto=True)))
    t = run(trim, 200, pos=0.0, edge_left=1.2)
    t = run(trim, 1, t0=t, pos=0.0, edge_left=0.2)             # one frame of a close edge (model noise)
    run(trim, 1, t0=t, pos=0.0, edge_left=1.2)
    self.assertEqual(trim.auto_step, 0.0)

  def test_auto_edge_lost(self):
    trim = LaneOffsetTrim(FixedReader(Settings(on=True, auto=True)))
    t = run(trim, 400, pos=0.0, edge_left=0.4)
    self.assertAlmostEqual(trim.auto_step, LO.AUTO_SHIFT_M, places=6)
    t = run(trim, 40, t0=t, pos=0.0, edge_left=4.5)            # edge not seen for 2 s: held
    self.assertAlmostEqual(trim.auto_step, LO.AUTO_SHIFT_M, places=6)
    t = run(trim, 10, t0=t, pos=0.0, edge_left=0.8)            # back within 3 s: the filter goes on from where it was
    self.assertGreater(trim.auto_step, 0.09)
    t = run(trim, 80, t0=t, pos=0.0, edge_left=4.5)            # 4 s without: no edge, the target walks back
    self.assertEqual(trim.auto_step, 0.0)
    self.assertLess(trim.target, LO.AUTO_SHIFT_M)
    run(trim, 80, t0=t, pos=0.0, edge_left=0.8)                # seen again after the gap: starts from the new distance
    self.assertAlmostEqual(trim.auto_step, LO.AUTO_SHIFT_M / 4, places=6)

  def test_auto_edge_needs_a_confident_edge(self):
    trim = LaneOffsetTrim(FixedReader(Settings(on=True, auto=True)))
    m = md(pos=0.0, edge_left=0.4)
    m.roadEdgeStds = [0.6, 0.2]                                 # the model is unsure where the left edge is
    t = 0.0
    for _ in range(400):
      trim.update(m, 25.0, True, False, False, t)
      t += LO.DT
    self.assertEqual(trim.auto_step, 0.0)

  def test_reset_forgets_the_edge(self):
    reader = FixedReader(Settings(on=True, auto=True))
    trim = LaneOffsetTrim(reader)
    t = run(trim, 400, pos=0.0, edge_left=0.4)
    t = run(trim, 1, t0=t, active=False, pos=0.0, edge_left=0.4)
    self.assertEqual(trim._edge, {"left": None, "right": None})
    self.assertEqual(trim.auto_step, 0.0)



def co_run(trim, seconds, t0, torque=0.0, pos=None, v=25.0, active=True, pressed=False, blinker=False, **kw):
  """`seconds` of modelV2 frames with the driver's torque (+ = left); pos None = the car follows the trim's target
  exactly (it is where the target was a frame ago). Returns the time after the last frame."""
  t = t0
  for _ in range(int(round(seconds / LO.DT))):
    p = trim.target_eff if pos is None else pos
    trim.update(md(pos=p, **kw), v, active, pressed, blinker, t, torque=torque)
    t += LO.DT
  return t


def frames(n):
  return n * LO.DT


def SL_describe(co: float) -> str | None:
  """the screen's 共驾 text (lane_offset_slider.describe_codrive) without importing the UI module"""
  c = int(round(co * 100))
  return None if c == 0 else "共驾 " + (f"偏右 {c}cm" if c > 0 else f"偏左 {-c}cm")


class TestCoDrive(unittest.TestCase):
  """人车共驾 (co-drive): follow a push after 3 s, hold 30 s after letting go, then back at 1 cm/s."""

  def setUp(self):
    self.reader = FixedReader(Settings(on=True))
    self.trim = LaneOffsetTrim(self.reader)
    self.t = co_run(self.trim, 5.0, 0.0)                 # 2 s to settle, then active at the centre
    self.assertEqual(self.trim.state, "active")

  def push(self, seconds, torque=20.0, **kw):
    self.t = co_run(self.trim, seconds, self.t, torque=torque, **kw)

  def follow_left(self, moving_s=2.0, torque=20.0):
    """a left push that has moved the target for about `moving_s`, the car following, then let go"""
    self.push(frames(70) + moving_s, torque)
    self.assertEqual(self.trim.codrive.phase(), "follow")
    self.push(1.0, 0.0)
    self.assertEqual(self.trim.codrive.phase(), "hold")
    return self.trim.codrive.offset

  # ------------------------------------------------------------------ trigger
  def test_torque_low_pass(self):
    self.push(0.5, 20.0)
    self.assertAlmostEqual(self.trim.torque, 20.0 * (1 - math.exp(-1.0)), places=6)

  def test_starts_at_12_and_moves_after_3_s(self):
    # torque 20 from rest: the low-passed value reaches 12 on the 10th frame; 3 s (60 frames) later the target moves
    self.push(frames(9))
    self.assertEqual(self.trim.codrive.dir, 0)
    self.push(frames(1))
    self.assertEqual(self.trim.codrive.dir, -1)          # + torque = wheel pushed left = toward the left (-)
    self.assertEqual(self.trim.codrive.phase(), "push")
    self.push(frames(59))
    self.assertEqual(self.trim.codrive.offset, 0.0)
    self.assertFalse(self.trim.codrive.following)
    self.push(frames(1))
    self.assertTrue(self.trim.codrive.following)
    self.assertLess(self.trim.codrive.offset, 0.0)
    # and to the right for a push the other way
    trim = LaneOffsetTrim(FixedReader(Settings(on=True)))
    t = co_run(trim, 5.0, 0.0)
    co_run(trim, frames(72), t, torque=-20.0)
    self.assertGreater(trim.codrive.offset, 0.0)

  def test_below_12_never_starts(self):
    self.push(20.0, 11.5)
    self.assertEqual(self.trim.codrive.dir, 0)
    self.assertEqual(self.trim.codrive.offset, 0.0)

  def test_8_keeps_a_push(self):
    self.push(1.0, 20.0)                                  # started (12 reached at 0.5 s)
    self.push(frames(60), 9.0)                            # 9 keeps it: the 3 s are full 60 frames after the start
    self.assertTrue(self.trim.codrive.following)
    o0 = self.trim.codrive.offset
    self.push(1.0, 9.0)
    self.assertAlmostEqual(self.trim.codrive.offset - o0, -0.01, delta=0.002)   # 1 cm/s x (9 - 8)

  def test_7_does_not_keep_it(self):
    self.push(1.0, 20.0)
    self.push(3.0, 7.0)
    self.assertEqual(self.trim.codrive.dir, 0)
    self.assertEqual(self.trim.codrive.offset, 0.0)

  def test_released_after_half_a_second_below_8(self):
    self.push(frames(72) + 1.0)
    self.assertTrue(self.trim.codrive.following)
    # from 20 the low-passed torque is below 8 on the 10th frame of letting go; 0.5 s (10 frames) later it is let go
    self.push(frames(18), 0.0)
    self.assertTrue(self.trim.codrive.following)
    self.push(frames(1), 0.0)
    self.assertFalse(self.trim.codrive.following)
    self.assertEqual(self.trim.codrive.phase(), "hold")

  def test_short_dip_is_not_letting_go(self):
    self.push(frames(72) + 0.5)
    self.push(0.6, 0.0)                                   # below 8 for ~0.2 s
    self.push(frames(1))
    self.assertTrue(self.trim.codrive.following)
    o0 = self.trim.codrive.offset
    self.push(1.0)
    self.assertLess(self.trim.codrive.offset, o0 - 0.04)   # still moving, no new 3 s

  def test_speed_formula(self):
    for torque, rate in ((13.0, 0.05), (10.0, 0.02), (20.0, 0.06)):
      with self.subTest(torque=torque):
        trim = LaneOffsetTrim(FixedReader(Settings(on=True)))
        t = co_run(trim, 5.0, 0.0)
        t = co_run(trim, 1.0, t, torque=20.0)            # start the push
        t = co_run(trim, 3.0, t, torque=torque)          # 3 s at this torque: moving from here on (filter settled)
        self.assertTrue(trim.codrive.following)
        o0 = trim.codrive.offset
        co_run(trim, 1.0, t, torque=torque)
        self.assertAlmostEqual(o0 - trim.codrive.offset, rate, delta=0.003)

  # ------------------------------------------------------------------ limits
  def test_at_most_15_cm_ahead_of_the_car(self):
    self.push(8.0, pos=0.0)                               # the car does not move
    self.assertAlmostEqual(self.trim.codrive.offset, -LO.CODRIVE_LEAD_M, places=3)
    self.assertAlmostEqual(self.trim.target_eff, -LO.CODRIVE_LEAD_M, places=3)
    self.push(4.0, pos=-0.10)                             # the car has come 10 cm: the target goes on to 25 cm
    self.assertAlmostEqual(self.trim.codrive.offset, -0.25, places=3)

  def test_30_cm_together(self):
    reader = FixedReader(Settings(on=True, offset=-0.20))
    trim = LaneOffsetTrim(reader)
    t = co_run(trim, 10.0, 0.0)                           # walked to -20 cm with the car
    self.assertAlmostEqual(trim.target, -0.20, places=6)
    t = co_run(trim, 12.0, t, torque=20.0)
    self.assertAlmostEqual(trim.codrive.offset, -0.10, places=6)
    self.assertAlmostEqual(trim.target_eff, -0.30, places=6)
    # the other way it can go back across the centre
    co_run(trim, 20.0, t, torque=-20.0)
    self.assertGreater(trim.target_eff, 0.0)

  def test_setting_at_the_end_leaves_no_room_that_way(self):
    trim = LaneOffsetTrim(FixedReader(Settings(on=True, offset=-0.30)))
    t = co_run(trim, 12.0, 0.0)
    co_run(trim, 8.0, t, torque=20.0)
    self.assertEqual(trim.codrive.offset, 0.0)

  def test_room_in_the_lane(self):
    # 2.9 m lane, 1.89 m car, 0.3 m to each line: 20.5 cm of room
    trim = LaneOffsetTrim(FixedReader(Settings(on=True)))
    t = co_run(trim, 5.0, 0.0, width=2.9)
    co_run(trim, 12.0, t, torque=20.0, width=2.9)
    self.assertAlmostEqual(trim.target_eff, -0.205, places=6)

  # ------------------------------------------------------------------ letting go
  def test_stops_where_the_car_is(self):
    self.push(8.0, pos=-0.05)                             # target 15 cm ahead of a car that got 5 cm
    self.assertAlmostEqual(self.trim.codrive.offset, -0.20, places=3)
    self.push(1.0, 0.0, pos=-0.05)
    self.assertEqual(self.trim.codrive.phase(), "hold")
    self.assertAlmostEqual(self.trim.codrive.offset, -0.05, places=3)
    self.assertAlmostEqual(self.trim.target_eff, -0.05, places=3)

  def test_letting_go_never_reverses_the_push(self):
    o = self.follow_left(2.0)                             # held at about -12 cm
    self.assertLess(o, -0.08)
    self.push(frames(72) + 0.5, pos=o + 0.03)             # a second left push, the car 3 cm right of the offset
    self.assertLess(self.trim.codrive.offset, o)
    self.push(1.0, 0.0, pos=o + 0.03)
    self.assertAlmostEqual(self.trim.codrive.offset, o, places=6)   # back to where this push began, not past it

  # ------------------------------------------------------------------ curves
  def test_curves(self):
    v = 25.0
    for a, torque, moves in ((0.2, 20.0, True), (-0.2, -20.0, True),        # gentle: either way
                             (0.6, 20.0, True), (-0.6, -20.0, True),        # left push in a right-hand curve: outward
                             (0.6, -20.0, False), (-0.6, 20.0, False),      # inward: paused
                             (1.2, 20.0, False), (-1.2, -20.0, False)):     # hard curve: paused
      with self.subTest(a=a, torque=torque):
        trim = LaneOffsetTrim(FixedReader(Settings(on=True)))
        t = co_run(trim, 5.0, 0.0, v=v)
        co_run(trim, 6.0, t, torque=torque, v=v, k_plan=a / v**2)
        self.assertEqual(trim.codrive.offset != 0.0, moves)
        self.assertNotEqual(trim.codrive.dir, 0)        # a paused push goes on
        if not moves:
          self.assertEqual(trim.codrive.pushed_s, 0.0)

  def test_hard_curve_pauses_but_keeps_the_offset(self):
    o = self.follow_left()
    self.push(5.0, 0.0, k_plan=1.5 / 25.0**2)
    self.assertAlmostEqual(self.trim.codrive.offset, o, places=9)
    self.assertEqual(self.trim.codrive.phase(), "hold")

  def test_paused_push_resumes_where_it_was(self):
    self.push(2.0)                                        # 1.5 s counted
    s0 = self.trim.codrive.pushed_s
    self.push(3.0, k_plan=1.5 / 25.0**2)                  # hard curve: nothing counts
    self.assertAlmostEqual(self.trim.codrive.pushed_s, s0, places=9)
    self.push(1.6)
    self.assertTrue(self.trim.codrive.following)

  # ------------------------------------------------------------------ pauses and ends
  def test_firm_steering_pauses(self):
    self.push(2.0)
    s0 = self.trim.codrive.pushed_s
    self.push(1.0, pressed=True)                          # steeringPressed: the trim steps aside (2 s settle after)
    self.push(1.5)
    self.assertEqual(self.trim.state, "aside")
    self.assertAlmostEqual(self.trim.codrive.pushed_s, s0, places=9)
    self.assertEqual(self.trim.codrive.dir, -1)
    self.push(2.0)
    self.assertTrue(self.trim.codrive.following)

  def test_lost_lines_and_low_speed_pause(self):
    for kw in ({"probs": (0.1, 0.3, 0.3, 0.5)}, {"v": 10.0}):
      with self.subTest(**{k: str(v) for k, v in kw.items()}):
        trim = LaneOffsetTrim(FixedReader(Settings(on=True)))
        t = co_run(trim, 5.0, 0.0)
        t = co_run(trim, 1.0, t, torque=20.0)
        s0 = trim.codrive.pushed_s
        co_run(trim, 5.0, t, torque=20.0, **kw)
        self.assertAlmostEqual(trim.codrive.pushed_s, s0, places=9)
        self.assertEqual(trim.codrive.dir, -1)

  def test_blinker_ends_a_push_and_blocks_3_s(self):
    self.push(2.0)
    self.push(frames(1), blinker=True)
    self.assertEqual(self.trim.codrive.dir, 0)
    self.push(2.9)
    self.assertEqual(self.trim.codrive.dir, 0)            # within 3 s of the blinker
    self.push(0.2)
    self.assertEqual(self.trim.codrive.dir, -1)

  def test_blinker_keeps_the_offset(self):
    o = self.follow_left()
    self.push(1.0, 0.0, blinker=True, lane_change=LO.log.LaneChangeState.preLaneChange)
    self.assertAlmostEqual(self.trim.codrive.offset, o, places=9)

  # ------------------------------------------------------------------ after letting go
  def test_hold_30_s_then_back_at_1_cm_per_s(self):
    o = self.follow_left(2.0)
    t_rel = self.trim.codrive._rel_t
    self.assertLess(o, -0.10)
    self.t = co_run(self.trim, t_rel + 29.0 - self.t, self.t)
    self.assertEqual(self.trim.codrive.offset, o)
    self.assertEqual(self.trim.codrive.phase(), "hold")
    self.assertAlmostEqual(self.trim.codrive.hold_left(self.t), 30.0 - (self.t - t_rel), places=6)
    self.t = co_run(self.trim, t_rel + 35.0 - self.t, self.t)
    self.assertEqual(self.trim.codrive.phase(), "return")
    self.assertAlmostEqual(self.trim.codrive.offset, o + 0.01 * (self.t - LO.DT - t_rel - 30.0), places=6)
    self.t = co_run(self.trim, 100 * -o + 1.0, self.t)
    self.assertEqual(self.trim.codrive.offset, 0.0)
    self.assertEqual(self.trim.codrive.phase(), "idle")

  def test_push_again_goes_on_from_the_offset(self):
    o = self.follow_left(2.0)
    self.push(10.0, 0.0)                                  # 10 s into the hold
    self.push(2.0)                                        # a new push not yet at 3 s: the hold clock runs on
    self.assertEqual(self.trim.codrive.phase(), "hold")
    self.assertEqual(self.trim.codrive.offset, o)
    self.push(2.0)
    self.assertEqual(self.trim.codrive.phase(), "follow")
    self.assertLess(self.trim.codrive.offset, o)
    # and a push the other way during the return moves it back from where it is
    self.push(1.0, 0.0)
    o2 = self.trim.codrive.offset
    self.push(4.5, -20.0)
    self.assertTrue(self.trim.codrive.following)
    self.assertGreater(self.trim.codrive.offset, o2)
    self.assertLess(self.trim.codrive.offset, 0.0)

  def test_lane_change_clears_at_once(self):
    self.follow_left()
    self.push(frames(1), 0.0, lane_change=STARTING)
    self.assertEqual(self.trim.codrive.offset, 0.0)
    self.assertEqual(self.trim.codrive.cleared, "lane change")
    self.assertEqual(self.trim.codrive.phase(), "idle")

  def test_lane_swap_clears(self):
    # a lane change the model did not do (driver steered over): the lines swap, the position jumps by a lane
    self.follow_left()
    self.push(frames(1), 0.0, pos=1.6)
    self.assertEqual(self.trim.codrive.offset, 0.0)
    self.assertEqual(self.trim.codrive.cleared, "lane change")

  def test_not_steering_10_s_clears(self):
    o = self.follow_left()
    self.push(9.9, 0.0, active=False)                     # the last of these frames is 9.85 s after the first
    self.assertEqual(self.trim.codrive.offset, o)         # kept (and the hold clock runs on)
    self.push(0.2, 0.0, active=False)
    self.assertEqual(self.trim.codrive.offset, 0.0)
    self.assertEqual(self.trim.codrive.cleared, "idle")

  def test_short_disengagement_keeps_it_and_restarts_from_the_car(self):
    o = self.follow_left()
    self.push(4.0, 0.0, active=False)
    self.push(frames(41), 0.0, pos=0.0)                   # the car back at the centre; 2 s settle, then active
    self.assertEqual(self.trim.state, "active")
    self.assertAlmostEqual(self.trim.codrive.offset, o, places=9)
    self.assertAlmostEqual(self.trim.target_eff, LO.TARGET_RATE * LO.DT * (-1 if o < 0 else 1), places=6)
    self.push(10.0, 0.0)
    self.assertAlmostEqual(self.trim.target_eff, o, places=6)

  def test_setting_change_clears_without_a_jump(self):
    o = self.follow_left()
    before = self.trim.target_eff
    self.reader.settings = Settings(on=True, offset=-0.10)
    self.push(frames(1), 0.0)
    self.assertEqual(self.trim.codrive.offset, 0.0)
    self.assertEqual(self.trim.codrive.cleared, "setting")
    self.assertAlmostEqual(self.trim.target_eff, before, delta=LO.TARGET_RATE * LO.DT + 1e-9)
    self.push(5.0, 0.0)
    self.assertAlmostEqual(self.trim.target_eff, -0.10, places=6)
    self.assertLess(o, -0.10)

  def test_switching_off_clears(self):
    self.follow_left()
    self.reader.settings = Settings(on=False)
    self.push(frames(1), 0.0)
    self.assertEqual(self.trim.codrive.offset, 0.0)
    self.assertEqual(self.trim.state, "off")

  # ------------------------------------------------------------------ the trim with the new constants
  def test_feedforward_holds_a_target_without_the_integrator(self):
    trim = LaneOffsetTrim(FixedReader(Settings(on=True, offset=0.30)))
    co_run(trim, 15.0, 0.0, width=3.6)                    # the car follows the target exactly
    self.assertAlmostEqual(trim.target_eff, 0.30, places=6)
    self.assertAlmostEqual(trim.accel, LO.K_FF * 0.30 + trim.integ, places=3)
    self.assertLess(abs(trim.integ), 0.005)

  def test_curvature_cap_is_a_max_at_v_min(self):
    self.assertAlmostEqual(LO.CURV_MAX, LO.A_MAX / LO.V_MIN**2)
    self.assertEqual((LO.A_MAX, LO.K_FF), (0.20, 0.3))

  # ------------------------------------------------------------------ edge cases
  def test_one_push_follows_at_most_10_s(self):
    # 13 to start, then a steady 10 (2 cm/s): 3 s of counting, 10 s of following, then nothing moves however long
    cd = self.trim.codrive
    self.push(2.0, 13.0)
    self.push(4.0, 10.0)
    self.assertEqual(cd.phase(), "follow")
    t_cap = None
    marks = []
    for _ in range(int(round(19.0 / LO.DT))):            # 25 s of pushing in all
      self.push(LO.DT, 10.0)
      if t_cap is None and cd.phase() == "capped":
        t_cap, at_cap = self.t, cd.offset
      marks.append((self.t, cd.offset))
    self.assertIsNotNone(t_cap)
    self.assertAlmostEqual(cd.follow_s, LO.CODRIVE_FOLLOW_MAX_S)   # counted only while following
    self.assertLess(at_cap, -0.15)
    self.assertTrue(all(o == at_cap for t, o in marks if t >= t_cap))
    self.assertEqual(cd.phase(), "capped")
    self.assertEqual(cd.hold_left(self.t), 0.0)
    self.push(1.0, 0.0)                                    # let go: the hold starts right there
    self.assertEqual(cd.phase(), "hold")
    self.assertEqual(cd.offset, at_cap)

  def test_capped_push_ignores_a_swing(self):
    # the car controller's 15 s sustained-push yield lets the wheel go for a moment: the car swings out and back
    cd = self.trim.codrive
    self.push(2.0, 13.0)
    self.push(14.0, 10.0)
    self.assertEqual(cd.phase(), "capped")
    at_cap, car = cd.offset, self.trim.target_eff
    for k in list(range(11)) + list(range(10, -1, -1)):   # 10 cm further out and back, still pushing
      self.t = co_run(self.trim, LO.DT, self.t, torque=10.0, pos=car - 0.01 * k)
    self.assertEqual(cd.offset, at_cap)
    for k in range(11):                                     # out again, and the hand lets go out there
      self.t = co_run(self.trim, LO.DT, self.t, torque=10.0, pos=car - 0.01 * k)
    self.t = co_run(self.trim, 2.5, self.t, torque=0.0, pos=car - 0.10)   # debounce and the glide window
    self.assertEqual(cd.phase(), "hold")
    self.assertEqual(cd.offset, at_cap)

  def _lagging_push(self, trim, t, seconds=9.0):
    """a left push the car follows at only 2 cm/s, so the target runs 15 cm ahead; returns (t, car)"""
    car = 0.0
    for _ in range(int(round(seconds / LO.DT))):
      t = co_run(trim, LO.DT, t, torque=20.0, pos=car)
      if trim.codrive.following:
        car -= 0.02 * LO.DT
    self.assertEqual(trim.codrive.phase(), "follow")
    self.assertLess(trim.codrive.offset - car, -0.10)
    return t, car

  def test_push_ended_without_a_car_stops_where_it_was_last_seen(self):
    for how in ("blinker", "openpilot off", "lines lost"):
      with self.subTest(how=how):
        trim = LaneOffsetTrim(FixedReader(Settings(on=True)))
        t = co_run(trim, 5.0, 0.0)
        t, car = self._lagging_push(trim, t)
        cd = trim.codrive
        if how == "blinker":
          t = co_run(trim, LO.DT, t, torque=20.0, pos=car, blinker=True)
        elif how == "openpilot off":
          t = co_run(trim, LO.DT, t, torque=20.0, pos=car, active=False)
        else:
          t = co_run(trim, LO.DT, t, torque=20.0, pos=car, probs=(0.1, 0.3, 0.3, 0.5))
          self.assertEqual(trim.state, "lost")
          t = co_run(trim, 1.5, t, torque=0.0, pos=car, probs=(0.1, 0.3, 0.3, 0.5))   # lets go while they are gone
        self.assertEqual(cd.phase(), "hold")
        self.assertAlmostEqual(cd.offset, car, delta=0.012)          # where the car was, not 15 cm ahead of it
        self.assertTrue(cd._snap_pending)
        # the next active frame drops the push at once (snapped)
        for _ in range(200):
          trim.update(md(pos=car), 25.0, True, False, False, t, torque=0.0)
          t += LO.DT
          if trim.state == "active":
            break
        self.assertEqual(trim.state, "active")
        self.assertTrue(cd.snapped)
        self.assertFalse(cd._snap_pending)

  def test_pushing_the_other_way_is_a_new_push_in_the_same_frame(self):
    cd = LO.CoDrive()
    t = 0.0
    for _ in range(80):
      cd.step(t, 20.0, True, True, 0.0, cd.offset, 0.0, -0.3, 0.3)
      t += LO.DT
    self.assertEqual((cd.dir, cd.phase(t)), (-1, "follow"))
    cd.step(t, -15.0, True, True, 0.0, cd.offset, 0.0, -0.3, 0.3)
    self.assertEqual(cd.dir, 1)                              # was _begin(0): the new push only began a frame later
    self.assertEqual(cd.phase(t), "hold")                    # the left one was let go, the right one is counting

  def test_effective_codrive_when_the_automatic_step_takes_room(self):
    # pushed 30 cm left, then a barrier on the right: the automatic step (10 cm left) takes 10 of those 30 cm
    self.reader.settings = Settings(on=True, auto=True)
    self.push(frames(70) + 6.0, 20.0)
    self.push(1.0, 0.0)
    cd = self.trim.codrive
    self.assertAlmostEqual(cd.offset, -0.30, places=3)      # (stops where the car is, a frame behind)
    self.push(20.0, 0.0, edge_right=0.4)
    self.assertEqual(cd.phase(), "hold")
    self.assertAlmostEqual(self.trim.auto_step, -0.10, places=3)
    self.assertAlmostEqual(self.trim.target_eff, -0.30, places=3)
    self.assertAlmostEqual(self.trim.codrive_effective(), -0.20, places=3)
    st = LO.parse_status(self.trim.status_json(self.t))
    self.assertAlmostEqual(st.codrive, -0.20, places=3)
    self.assertEqual(SL_describe(st.codrive), "共驾 偏左 20cm")
    new = LO.default_from_codrive(self.reader.settings, st.codrive)
    self.assertEqual(new.offset, -0.20)
    before = self.trim.target_eff
    self.reader.settings = new                               # 设为默认 written
    self.push(LO.DT, 0.0, edge_right=0.4)
    self.assertEqual(cd.cleared, "setting")
    self.assertAlmostEqual(self.trim.target_eff, before, places=3)   # was: target + raw co-drive = -0.40 (a jump)
    self.push(5.0, 0.0, edge_right=0.4)
    self.assertAlmostEqual(self.trim.target_eff, -0.30, places=3)    # setting -20 + step -10: the car stays

  def test_effective_codrive_when_the_lane_narrows(self):
    self.push(frames(70) + 6.0, 20.0)
    self.push(1.0, 0.0)
    self.assertAlmostEqual(self.trim.codrive.offset, -0.30, places=3)
    self.push(3.0, 0.0, width=2.9)                         # room (2.9 - 1.89) / 2 - 0.30 = 0.205
    self.assertAlmostEqual(self.trim.target_eff, -0.205, places=3)
    st = LO.parse_status(self.trim.status_json(self.t))
    self.assertAlmostEqual(st.codrive, -0.205, places=3)     # not the -30 it was pushed to
    self.assertEqual(LO.default_from_codrive(self.reader.settings, st.codrive).offset, -0.20)
    self.trim.state = "slow"                                 # not trimming: setting + co-drive within +-30 cm
    self.reader.settings = Settings(on=True, offset=-0.10)
    self.trim._settings = self.reader.settings
    self.assertAlmostEqual(self.trim.codrive_effective(), -0.20, places=6)


class TestSetAsDefault(unittest.TestCase):
  def test_rounding(self):
    s = Settings(on=True, offset=0.0, auto=True, mount=-0.04)
    for setting, co, want in ((0.0, -0.12, -0.10), (0.0, -0.13, -0.15), (0.0, 0.125, 0.15), (0.0, -0.125, -0.15),
                              (0.10, 0.07, 0.15), (0.25, 0.12, 0.30), (0.0, 0.02, None), (-0.30, -0.05, None),
                              (0.05, -0.02, None), (0.05, -0.04, 0.0)):
      with self.subTest(setting=setting, co=co):
        new = LO.default_from_codrive(Settings(True, setting, s.auto, s.mount), co)
        if want is None:
          self.assertIsNone(new)
        else:
          self.assertEqual(new, Settings(True, want, True, -0.04))
    self.assertIsNone(LO.default_from_codrive(Settings(on=False), -0.2))
    self.assertIsNone(LO.default_from_codrive(s, math.nan))

  def test_writes_the_file_and_the_trim_takes_it_over(self):
    with tempfile.TemporaryDirectory() as d:
      p = os.path.join(d, "lo.json")
      LO.write_settings(Settings(True, 0.0, True, -0.04), p)
      trim = LaneOffsetTrim(SettingsReader(p, period=0.5))
      t = co_run(trim, 5.0, 0.0)
      t = co_run(trim, 6.0, t, torque=20.0)
      t = co_run(trim, 1.0, t)
      co = trim.codrive.offset
      self.assertLess(co, -0.10)
      new = LO.default_from_codrive(LO.read_settings(p), co)
      self.assertEqual(new, Settings(True, -0.15 if co < -0.125 else -0.10, True, -0.04))
      LO.write_settings(new, p)
      st = os.stat(p)
      os.utime(p, (st.st_atime, st.st_mtime + 2))         # coarse file-system clocks: make the change visible
      with open(p) as f:
        self.assertEqual(json.load(f), {"on": True, "offset_cm": int(round(new.offset * 100)), "auto": True, "mount_cm": -4})
      before = trim.target_eff
      t = co_run(trim, 0.6, t)                            # the reader checks every 0.5 s
      self.assertEqual(trim.codrive.offset, 0.0)
      self.assertEqual(trim.codrive.cleared, "setting")
      self.assertLess(abs(trim.target_eff - before), 0.03)
      co_run(trim, 3.0, t)
      self.assertAlmostEqual(trim.target_eff, new.offset, places=6)


class TestStatus(unittest.TestCase):
  def test_status_round_trip(self):
    trim = LaneOffsetTrim(FixedReader(Settings(on=True, offset=0.05, auto=True)))
    t = co_run(trim, 5.0, 0.0)
    t = co_run(trim, 6.0, t, torque=20.0)
    t = co_run(trim, 1.0, t)
    raw = trim.status_json(t)
    self.assertLess(len(raw), 260)
    st = LO.parse_status(raw.encode())
    self.assertTrue(st.on)
    self.assertTrue(st.active)
    self.assertEqual(st.phase, "hold")
    self.assertAlmostEqual(st.setting, 0.05)
    self.assertAlmostEqual(st.codrive, trim.codrive.offset, places=3)
    self.assertAlmostEqual(st.target, trim.target_eff, places=3)
    self.assertAlmostEqual(st.hold_left, 30.0 - (t - trim.codrive._rel_t), delta=0.06)
    # not active: no target
    trim.update(md(), 25.0, False, False, False, t, torque=0.0)
    st = LO.parse_status(trim.status_json(t))
    self.assertIsNone(st.target)
    self.assertEqual(st.state, "off")

  def test_parse_rejects_anything_odd(self):
    good = json.loads(LaneOffsetTrim(FixedReader(Settings(on=True))).status_json(0.0))
    LO.parse_status(json.dumps(good))
    for bad in ("", "[]", "{", json.dumps({**good, "v": 2}), json.dumps({**good, "co_cm": "x"}),
                json.dumps({**good, "state": "flying"}), json.dumps({**good, "phase": None}),
                json.dumps({k: v for k, v in good.items() if k != "hold_s"}), '{"v": 1, "on": true}',
                json.dumps({**good, "on": 1})) + (b"\xff\xfe",):
      with self.subTest(bad=bad):
        with self.assertRaises(ValueError):
          LO.parse_status(bad)
    with self.assertRaises(ValueError):
      LO.parse_status(json.dumps({**good, "co_cm": float("nan")}))

  def test_parse_needs_the_kind(self):
    good = json.loads(LaneOffsetTrim(FixedReader(Settings(on=True))).status_json(0.0))
    self.assertEqual(good["kind"], "lane_offset")
    for bad in ({k: v for k, v in good.items() if k != "kind"}, {**good, "kind": "truck_hint"}):
      with self.assertRaises(ValueError):
        LO.parse_status(json.dumps(bad))

  def test_reader_uses_the_message_time(self):
    good = LaneOffsetTrim(FixedReader(Settings(on=True))).status_json(0.0).encode()
    q = [(good, 100.0), None, (good, 98.0)]
    r = LO.StatusReader(recv=lambda: q.pop(0), stale=1.0)
    self.assertIsNotNone(r.get(100.5))     # published 0.5 s ago
    self.assertIsNone(r.get(101.2))        # nothing newer: 1.2 s old now
    self.assertIsNone(r.get(101.3))        # just read, but it sat in the queue: published 3.3 s ago

  def test_reader_hides_on_any_trouble(self):
    good = LaneOffsetTrim(FixedReader(Settings(on=True))).status_json(0.0).encode()
    msgs = [good, None, None, b"garbage", good, RuntimeError("socket gone"), good]

    def recv():
      m = msgs.pop(0)
      if isinstance(m, Exception):
        raise m
      return m
    r = LO.StatusReader(recv)
    self.assertIsNotNone(r.get(0.0))
    self.assertIsNotNone(r.get(0.5))                     # nothing new, still fresh
    self.assertIsNone(r.get(1.6))                         # nothing new for > 1 s: stale
    self.assertIsNone(r.get(1.7))                         # unreadable
    self.assertIsNotNone(r.get(1.8))
    self.assertIsNone(r.get(1.9))                         # the socket raised
    self.assertIsNotNone(r.get(2.0))                      # and it reads again afterwards

  def test_reader_without_a_socket(self):
    real = LO._status_socket

    def broken():
      raise OSError("no such service")
    LO._status_socket = broken
    try:
      r = LO.StatusReader()
      self.assertIsNone(r.get(0.0))
      self.assertIsNone(r.get(1.0))
      self.assertTrue(r._broken)
    finally:
      LO._status_socket = real

  def test_reader_on_the_real_service(self):
    # the service exists in this tree's cereal and carries the bytes unchanged
    from openpilot.cereal import services
    self.assertIn(LO.STATUS_SERVICE, services.SERVICE_LIST)
    m = messaging.new_message(None, valid=True)          # a Data service: set the field, no init()
    setattr(m, LO.STATUS_SERVICE, b'{"v":1}')
    r = messaging.log_from_bytes(m.to_bytes())
    self.assertEqual(r.which(), LO.STATUS_SERVICE)
    self.assertEqual(bytes(getattr(r, LO.STATUS_SERVICE)), b'{"v":1}')


if __name__ == "__main__":
  unittest.main()
