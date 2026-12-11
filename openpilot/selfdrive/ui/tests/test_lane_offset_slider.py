"""Song PLUS lane position slider: geometry and touch logic (no raylib, no UI state)."""
import os
import re
import unittest

from openpilot.selfdrive.controls.lib import lane_offset as LO
from openpilot.selfdrive.ui.onroad import lane_offset_slider as SL

W, H = 2160, 1080
PANEL_LEFT = W - 264 - 36       # ar_hud.py: PANEL_W 264, 36 from the right edge


def mid(b: SL.Box) -> tuple[float, float]:
  return b.x + b.w / 2, b.y + b.h / 2


class TestLayout(unittest.TestCase):
  def test_full_screen(self):
    lay = SL.layout(0, 0, W, H)
    self.assertIsNotNone(lay)
    b = lay.bar
    self.assertAlmostEqual(b.x + b.w / 2, W / 2)
    self.assertLessEqual(b.y + b.h, 24 + 112 + 1)                  # at the top
    self.assertLess(b.x + b.w, PANEL_LEFT - 20)                   # clear of the data panel
    self.assertGreater(lay.x1 - lay.x0, 600)                      # a long track: > 10 px per cm
    zones = [lay.toggle, lay.track_hit, lay.value, lay.chip_hit]
    for z in zones:                                               # inside the bar, left to right, no overlap
      self.assertGreaterEqual(z.x, b.x - 1e-6)
      self.assertLessEqual(z.x + z.w, b.x + b.w + 1e-6)
    for a, c in zip(zones, zones[1:], strict=False):
      self.assertLessEqual(a.x + a.w, c.x + 1e-6)
    self.assertTrue(lay.track_hit.x <= lay.x0 and lay.x1 <= lay.track_hit.x + lay.track_hit.w)

  def test_sidebar_open_and_too_small(self):
    for rx, rw in ((300, W - 300), (0, 1700)):
      lay = SL.layout(rx, 0, rw, H)
      self.assertIsNotNone(lay)
      self.assertLess(lay.bar.x + lay.bar.w, rx + rw - 300)
      self.assertGreaterEqual(lay.bar.x, rx)
    self.assertIsNone(SL.layout(0, 0, 900, H))
    self.assertIsNone(SL.layout(0, 0, W, 100))


class TestMapping(unittest.TestCase):
  def setUp(self):
    self.lay = SL.layout(0, 0, W, H)
    self.x0, self.x1 = self.lay.x0, self.lay.x1

  def test_ends_centre_clamp(self):
    self.assertEqual(SL.x_to_cm(self.x0, self.x0, self.x1), -LO.MAX_OFFSET_CM)
    self.assertEqual(SL.x_to_cm(self.x1, self.x0, self.x1), LO.MAX_OFFSET_CM)
    self.assertEqual(SL.x_to_cm((self.x0 + self.x1) / 2, self.x0, self.x1), 0)
    self.assertEqual(SL.x_to_cm(self.x0 - 500, self.x0, self.x1), -LO.MAX_OFFSET_CM)
    self.assertEqual(SL.x_to_cm(self.x1 + 500, self.x0, self.x1), LO.MAX_OFFSET_CM)

  def test_round_trip_and_magnet(self):
    for cm in range(-LO.MAX_OFFSET_CM, LO.MAX_OFFSET_CM + 1):
      x = SL.cm_to_x(cm, self.x0, self.x1)
      want = 0 if abs(cm) <= SL.MAGNET_CM else cm
      self.assertEqual(SL.x_to_cm(x, self.x0, self.x1), want, cm)

  def test_monotonic(self):
    prev = -999
    for i in range(1001):
      cm = SL.x_to_cm(self.x0 + (self.x1 - self.x0) * i / 1000, self.x0, self.x1)
      self.assertGreaterEqual(cm, prev)
      prev = cm

  def test_right_is_right(self):
    # positive offset = right (lane_offset.py), drawn to the right of centre
    self.assertGreater(SL.cm_to_x(10, self.x0, self.x1), SL.cm_to_x(0, self.x0, self.x1))
    self.assertEqual(SL.describe_offset(10), "偏右 10cm")
    self.assertEqual(SL.describe_offset(-5), "偏左 5cm")
    self.assertEqual(SL.describe_offset(0), "居中")


class TestTouch(unittest.TestCase):
  def setUp(self):
    self.lay = SL.layout(0, 0, W, H)
    self.inp = SL.SliderInput()
    self.s = LO.Settings(on=False, offset=0.0, auto=False, mount=-0.04)

  def x_for(self, cm):
    return SL.cm_to_x(cm, self.lay.x0, self.lay.x1)

  def test_slide_then_lift_writes_last_value_and_switches_on(self):
    y = self.lay.track_y
    claimed, new = self.inp.press(self.lay, self.x_for(-10), y, self.s, 0.0)
    self.assertTrue(claimed)
    self.assertIsNone(new)                       # nothing written while the finger is down
    self.assertEqual(self.inp.drag_cm, -10)
    self.inp.move(self.lay, self.x_for(12), 0.1)
    self.inp.move(self.lay, self.x_for(15), 0.2)
    self.assertEqual(self.inp.drag_cm, 15)
    out = self.inp.release(self.s)
    self.assertEqual(out, LO.Settings(True, 0.15, False, -0.04))   # mount and auto kept
    self.assertFalse(self.inp.dragging)
    self.assertIsNone(self.inp.release(self.s))  # a second lift writes nothing

  def test_moves_outside_the_bar_keep_following_x(self):
    self.inp.press(self.lay, self.x_for(0), self.lay.track_y, self.s, 0.0)
    self.inp.move(self.lay, self.x_for(20), 0.1)   # finger slid down off the bar: only x matters
    self.inp.move(self.lay, self.lay.x1 + 400, 0.2)
    self.assertEqual(self.inp.drag_cm, LO.MAX_OFFSET_CM)

  def test_moves_without_a_press_are_ignored(self):
    self.inp.move(self.lay, self.x_for(20), 0.1)
    self.assertFalse(self.inp.dragging)
    self.assertIsNone(self.inp.release(self.s))

  def test_taps(self):
    on = LO.Settings(True, 0.10, False, -0.04)
    claimed, new = self.inp.press(self.lay, *mid(self.lay.toggle), on, 0.0)
    self.assertTrue(claimed)
    self.assertEqual(new, LO.Settings(False, 0.10, False, -0.04))    # off, offset remembered
    claimed, new = self.inp.press(self.lay, *mid(self.lay.chip), on, 0.0)
    self.assertEqual(new, LO.Settings(True, 0.10, True, -0.04))      # auto on, the rest kept
    claimed, new = self.inp.press(self.lay, *mid(self.lay.value), on, 0.0)
    self.assertTrue(claimed)                                         # ours (no sidebar), but no change
    self.assertIsNone(new)
    self.assertFalse(self.inp.dragging)
    claimed, new = self.inp.press(self.lay, W / 2, H / 2, on, 0.0)    # the road: not ours
    self.assertFalse(claimed)
    self.assertIsNone(new)
    self.assertEqual(self.inp.press(None, W / 2, 50, on, 0.0), (False, None))

  def test_hidden_cancels_and_stale_lifts(self):
    self.inp.press(self.lay, self.x_for(10), self.lay.track_y, self.s, 0.0)
    self.assertIsNone(self.inp.tick(self.s, 0.5, visible=False))      # an alert came up: no change
    self.assertFalse(self.inp.dragging)
    self.inp.press(self.lay, self.x_for(10), self.lay.track_y, self.s, 10.0)
    self.assertIsNone(self.inp.tick(self.s, 10.0 + SL.DRAG_STALE_S - 0.1, visible=True))
    self.assertEqual(self.inp.tick(self.s, 10.0 + SL.DRAG_STALE_S + 0.1, visible=True), LO.Settings(True, 0.10, False, -0.04))
    self.assertFalse(self.inp.dragging)


class TestFont(unittest.TestCase):
  def test_every_character_is_in_the_hud_font(self):
    # the HUD font is a subset (ar_style.HUD_CJK); a missing glyph draws as '?'. Read it from the source so this test
    # needs no raylib
    with open(os.path.join(os.path.dirname(SL.__file__), "ar_style.py"), encoding="utf-8") as f:
      src = f.read()
    cjk = re.search(r'^HUD_CJK = "([^"]+)"', src, re.M).group(1)
    texts = [SL.TEXT_TITLE, SL.TEXT_ON, SL.TEXT_OFF, SL.TEXT_AUTO, SL.TEXT_LEFT, SL.TEXT_RIGHT,
             SL.describe_offset(0), SL.describe_offset(7), SL.describe_offset(-7),
             SL.TEXT_CODRIVE, SL.TEXT_SET_DEFAULT, SL.TEXT_CODRIVE_ON, SL.TEXT_CODRIVE_HOLD_ON, SL.TEXT_CODRIVE_PAUSED,
             SL.TEXT_CODRIVE_SLOW, SL.describe_codrive(-12.0)]
    for t in texts:
      for ch in t:
        if ord(ch) > 127:
          self.assertIn(ch, cjk, f"{ch!r} of {t!r} is not in the HUD font subset")


def status(state="active", phase="idle", target=0.0, setting=0.0, auto=0.0, codrive=0.0, hold_left=0.0, on=True):
  return LO.Status(on, state, target if state == "active" else None, setting, auto, codrive, phase, hold_left)


class TestCodriveDisplay(unittest.TestCase):
  """Co-drive changing the offset must show on the top bar as it happens; and pushes below V_MIN (e.g. at 17-36 km/h)
  must not look like nothing happened."""

  def setUp(self):
    self.d = SL.CodriveDisplay()

  def test_nothing_without_status_or_co_drive(self):
    self.assertEqual(self.d.update(None, 0.0), SL.NO_CODRIVE)
    self.assertEqual(self.d.update(status(), 0.1).mode, "none")
    self.assertEqual(self.d.update(status(state="slow"), 0.2).mode, "none")

  def test_live_while_following_and_holding(self):
    v = self.d.update(status(phase="follow", target=-0.12, codrive=-0.12), 0.0)
    self.assertEqual((v.mode, v.big, v.small, v.knob, v.big_amber), ("live", "偏左 12cm", SL.TEXT_CODRIVE_ON, True, True))
    v = self.d.update(status(phase="capped", target=-0.25, codrive=-0.25), 0.1)
    self.assertEqual((v.big, v.small), ("偏左 25cm", SL.TEXT_CODRIVE_ON))
    # the total, not the co-drive alone: setting +10 with a -22 co-drive is a target 12 cm left of centre
    v = self.d.update(status(phase="hold", setting=0.10, target=-0.12, codrive=-0.22, hold_left=24.2), 0.2)
    self.assertEqual((v.mode, v.big, v.small), ("live", "偏左 12cm", "共驾 25s"))
    v = self.d.update(status(phase="return", target=0.03, codrive=0.03), 0.3)
    self.assertEqual((v.mode, v.big, v.small), ("live", "偏右 3cm", SL.TEXT_CODRIVE))
    self.assertEqual(self.d.update(status(phase="return", target=0.004, codrive=0.004), 0.4).mode, "none")

  def test_following_shows_even_before_the_offset_has_grown(self):
    v = self.d.update(status(phase="follow", target=0.0, codrive=0.0), 0.0)
    self.assertEqual((v.mode, v.big, v.knob), ("live", "居中", True))

  def test_push_ring_fills_while_the_trim_is_active(self):
    ring = {}
    for i in range(81):                                   # 4 s at 20 frames per second
      ring[i] = self.d.update(status(phase="push"), i * 0.05).ring
    self.assertEqual(ring[0], 0.0)
    self.assertAlmostEqual(ring[15], 0.75 / LO.CODRIVE_PUSH_S)
    self.assertAlmostEqual(ring[30], 1.5 / LO.CODRIVE_PUSH_S)
    self.assertEqual(ring[60], SL.PUSH_RING_MAX)          # never full until the target really follows
    self.assertEqual(ring[80], SL.PUSH_RING_MAX)
    # a pause (lines lost, a curve pushed inward: CoDrive's count pauses too) does not fill it
    d = SL.CodriveDisplay()
    d.update(status(phase="push"), 0.0)
    d.update(status(phase="push"), 0.5)
    for i in range(1, 21):
      self.assertAlmostEqual(d.update(status(state="lost", phase="push"), 0.5 + i * 0.05).ring, 0.0)
    self.assertAlmostEqual(d.update(status(phase="push"), 1.55).ring, 0.55 / LO.CODRIVE_PUSH_S)
    v = self.d.update(status(phase="push"), 4.1)
    self.assertEqual((v.mode, v.big, v.small, v.knob), ("push", None, SL.TEXT_CODRIVE_HOLD_ON, False))
    self.assertEqual(self.d.update(status(), 4.2).ring, 0.0)   # let go: a new push starts from nothing
    self.assertEqual(self.d.update(status(phase="push"), 4.3).ring, 0.0)

  def test_push_below_v_min_says_why_after_a_second_and_lingers(self):
    # as measured in the car: a 5.2 s push at 17-26 km/h while openpilot steered (state "slow")
    t = 0.0
    while t < SL.PUSH_HINT_S - 0.05:
      self.assertEqual(self.d.update(status(state="slow", phase="push"), t).mode, "none", t)   # a short correction
      t += 0.05
    t = SL.PUSH_HINT_S + 0.01
    v = self.d.update(status(state="slow", phase="push"), t)
    self.assertEqual((v.mode, v.big, v.small, v.big_amber, v.small_amber, v.ring),
                     ("paused", SL.TEXT_CODRIVE_PAUSED, "车速<43km/h", True, False, 0.0))
    t_release = 5.2
    self.assertEqual(self.d.update(status(state="slow", phase="push"), t_release).mode, "paused")
    self.assertEqual(self.d.update(status(state="slow"), t_release + 0.1).mode, "paused")
    self.assertEqual(self.d.update(status(state="slow"), t_release + SL.HINT_LINGER_S - 0.05).mode, "paused")
    self.assertEqual(self.d.update(status(state="slow"), t_release + SL.HINT_LINGER_S + 0.05).mode, "none")

  def test_push_paused_for_another_reason(self):
    for t in (0.0, 0.5, 1.1):
      v = self.d.update(status(state="lost", phase="push"), t)
    self.assertEqual((v.mode, v.big, v.small), ("paused", SL.TEXT_CODRIVE_PAUSED, None))

  def test_held_offset_without_trimming_as_before(self):
    v = self.d.update(status(state="slow", phase="hold", codrive=-0.12, hold_left=20.0), 0.0)
    self.assertEqual((v.mode, v.big, v.small, v.knob), ("held", None, "共驾 偏左 12cm", False))

  def test_slow_text_follows_v_min(self):
    self.assertEqual(SL.TEXT_CODRIVE_SLOW, f"车速<{round(LO.V_MIN * 3.6)}km/h")
    self.assertEqual(SL.TEXT_CODRIVE_SLOW, "车速<43km/h")


class TestCodriveBand(unittest.TestCase):
  """The amber band shows what the push added: from the target without co-drive, not from the setting. With 自动 on the
  two differ, and drivers push left against the automatic step in the leftmost lane."""

  def assertBand(self, band, a, b):
    self.assertIsNotNone(band)
    self.assertAlmostEqual(band[0], a, places=6)
    self.assertAlmostEqual(band[1], b, places=6)

  def test_from_the_target_without_co_drive(self):
    # setting +10, automatic step +5, pushed 22 cm left: without co-drive the target is +15, the knob is at -7
    st = status(phase="hold", setting=0.10, auto=0.05, target=-0.07, codrive=-0.22, hold_left=12.0)
    self.assertBand(SL.codrive_band(st, -7.0), 15.0, -7.0)

  def test_push_back_against_the_automatic_step_still_shows(self):
    # 自动 +10 cm, the driver pushes 10 cm back left: the knob sits on the setting (centre), yet the band is 10 cm long
    # (drawn from the setting it would be empty)
    st = status(phase="follow", setting=0.0, auto=0.10, target=0.0, codrive=-0.10)
    self.assertBand(SL.codrive_band(st, 0.0), 10.0, 0.0)

  def test_keeps_the_co_drive_length_behind_the_gliding_knob(self):
    st = status(phase="follow", setting=0.05, target=-0.03, codrive=-0.08)
    self.assertBand(SL.codrive_band(st, -1.5), 6.5, -1.5)

  def test_none_without_status_or_knob(self):
    self.assertIsNone(SL.codrive_band(None, 3.0))
    self.assertIsNone(SL.codrive_band(status(phase="follow", target=0.03, codrive=0.03), None))


if __name__ == "__main__":
  unittest.main()
