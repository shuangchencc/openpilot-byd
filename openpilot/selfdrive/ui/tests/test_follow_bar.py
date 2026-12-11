"""Song PLUS following distance bar (ar_follow_bar.py): where it sits, when it shows, what it lights, its characters.

With openpilot longitudinal on, a vertical bar on the left of the screen shows the following distance level by its
length, because the level's small text in the speed switch is too hard to read while driving.
"""
import itertools
import os
import re
import tempfile
import unittest

from openpilot.selfdrive.ui.onroad import ar_follow_bar as FB
from openpilot.selfdrive.ui.onroad import ar_long_switch as ALS
from openpilot.selfdrive.ui.onroad import ar_style as S
from openpilot.selfdrive.ui.onroad import feedback_recorder as FR
from openpilot.selfdrive.ui.onroad import lane_offset_slider as SL

W, H = 2160, 1080
SPEED_BAR_W, SPEED_BAR_H, SPEED_BAR_MARGIN = 760, 150, 36   # ar_hud.py
BADGE_W, BADGE_H = 120, 140                                 # ar_hud._draw_blindspots


def overlap(a, b) -> bool:
  ax, ay, aw, ah = a
  bx, by, bw, bh = b
  return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


class TestGeometry(unittest.TestCase):
  def test_left_and_tall(self):
    for rx in (0, 300):                               # sidebar closed / open
      x, y, _, h = FB.panel_box(rx, 0)
      self.assertEqual(x, rx + FR.BTN_LEFT)           # the left edge of the feedback button
      self.assertGreater(h, H / 2)                    # a tall bar: the 24 px text was too small to read
      self.assertLess(y + h, H - SPEED_BAR_H - SPEED_BAR_MARGIN - 40)

  def test_clear_of_its_neighbours(self):
    for rx, rw in ((0, W), (300, W - 300)):
      bar = FB.panel_box(rx, 0)
      bx, by, bw, bh = FR.button_box(rx, 0)
      pad = FR.BTN_HIT_PAD
      self.assertFalse(overlap(bar, (bx - pad, by - pad, bw + 2 * pad, bh + 2 * pad)), "feedback button touch area")
      lay = SL.layout(rx, 0, rw, H)
      for name in ("bar", "default_hit"):
        b = getattr(lay, name)
        self.assertFalse(overlap(bar, (b.x, b.y, b.w, b.h)), name)
      speed_x = rx + rw / 2 - SPEED_BAR_W / 2
      self.assertFalse(overlap(bar, ALS.box(rectangle(rx, rw), SPEED_BAR_W, SPEED_BAR_H, SPEED_BAR_MARGIN)), "纵向 switch")
      self.assertFalse(overlap(bar, (speed_x, H - SPEED_BAR_H - SPEED_BAR_MARGIN, SPEED_BAR_W, SPEED_BAR_H)), "speed bar")
      # the left blind-spot badge moves right of the bar while the bar is shown (ar_hud._draw_blindspots)
      badge = (bar[0] + bar[2] + FB.BADGE_GAP, H / 2 + 40 - 70, BADGE_W, BADGE_H)
      self.assertFalse(overlap(bar, badge))
      self.assertLess(badge[0] + badge[2], rx + rw / 2 - SPEED_BAR_W / 2)

  def test_segments_bottom_up_inside_the_panel(self):
    x, y, w, h = FB.panel_box(0, 0)
    segs = FB.segment_boxes(0, 0)
    self.assertEqual(len(segs), FB.SEG_N)
    for a, b in itertools.pairwise(segs):
      self.assertGreater(a[1], b[1] + b[3])           # each one above the one before: level n = the bottom n
    for sx, sy, sw, sh in segs:
      self.assertTrue(x < sx and sx + sw < x + w and y < sy and sy + sh < y + h)
    self.assertGreater(segs[-1][1], y + FB.LABEL_TOP + FB.LABEL_SIZE * S.FONT_SCALE)   # under the level's name


def rectangle(rx, rw):
  class R:
    pass
  r = R()
  r.x, r.y, r.width, r.height = rx, 0, rw, H
  return r


class TestVisibility(unittest.TestCase):
  def test_only_while_openpilot_has_the_speed_and_the_level_is_valid(self):
    E = S.Mode.ENGAGED
    self.assertTrue(FB.visible(True, True, 3, E))
    for mode in (S.Mode.OFF, S.Mode.OVERRIDE):          # 待命 shows too (white)
      self.assertTrue(FB.visible(True, True, 1, mode))
    self.assertFalse(FB.visible(True, False, 3, E))     # the stock ACC has the speed
    self.assertFalse(FB.visible(False, True, 3, E))     # a launch without openpilot longitudinal
    self.assertFalse(FB.visible(True, True, None, E))   # level file missing / unreadable / not valid
    self.assertFalse(FB.visible(True, True, 5, E))
    self.assertFalse(FB.visible(True, True, 2, S.Mode.ALERT))

  def test_bad_level_file_hides_never_an_old_value(self):
    with tempfile.TemporaryDirectory() as d:
      path = os.path.join(d, "songplus-follow.json")
      f = ALS.FollowLevel(path=path, period=0.0)
      with open(path, "w") as fh:
        fh.write('{"level": 2}')
      self.assertEqual(f.update(1.0), 2)
      with open(path, "w") as fh:
        fh.write('{"level": "2"}')
      self.assertIsNone(f.update(2.0))
      os.remove(path)
      self.assertIsNone(f.update(3.0))


class TestLabels(unittest.TestCase):
  def test_digit_and_name(self):
    self.assertEqual([FB.label_parts(n) for n in (1, 2, 3, 4)], [("1", "近"), ("2", "较近"), ("3", "舒适"), ("4", "远")])

  def test_every_character_is_in_the_hud_font(self):
    with open(os.path.join(os.path.dirname(FB.__file__), "ar_style.py"), encoding="utf-8") as f:
      cjk = re.search(r'^HUD_CJK = "([^"]+)"', f.read(), re.M).group(1)
    for n in ALS.FOLLOW_LABELS:
      for part in FB.label_parts(n):
        for ch in part:
          self.assertTrue(ord(ch) < 128 or ch in cjk, f"{ch!r} not in the HUD font subset")


if __name__ == "__main__":
  unittest.main()
