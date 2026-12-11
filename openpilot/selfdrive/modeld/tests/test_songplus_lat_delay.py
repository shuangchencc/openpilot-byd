import math
import os
import unittest

from openpilot.selfdrive.modeld.songplus_lat_delay import EXTRA_BP_KPH, EXTRA_S, SONG_PLUS, lat_delay_extra

KPH = 1 / 3.6


class TestSongPlusLatDelay(unittest.TestCase):
  def test_schedule_points(self):
    for kph, want in ((0, 0.0), (40, 0.0), (65, 0.0), (75, 0.075), (85, 0.15), (95, 0.2), (105, 0.25), (130, 0.25)):
      self.assertAlmostEqual(lat_delay_extra(SONG_PLUS, kph * KPH), want, places=6, msg=f"{kph} km/h")

  def test_other_cars_untouched(self):
    for fp in ("BYD_ATTO3", "TOYOTA_COROLLA_TSS2", "mock", ""):
      for kph in (0, 90, 130):
        self.assertEqual(lat_delay_extra(fp, kph * KPH), 0.0)

  def test_not_a_number(self):
    self.assertEqual(lat_delay_extra(SONG_PLUS, math.nan), 0.0)
    self.assertEqual(lat_delay_extra(SONG_PLUS, math.inf), 0.0)

  def test_monotonic_and_bounded(self):
    prev = -1.0
    for kph in range(0, 200):
      x = lat_delay_extra(SONG_PLUS, kph * KPH)
      self.assertGreaterEqual(x, prev)
      self.assertGreaterEqual(x, 0.0)
      self.assertLessEqual(x, 0.25)
      prev = x
    # keeps the model's input within what lagd itself can produce (MAX_LAG 0.65): ~0.3 s learned + 0.25 s
    self.assertLessEqual(max(EXTRA_S), 0.3)
    self.assertEqual(list(EXTRA_BP_KPH), sorted(EXTRA_BP_KPH))

  def test_modeld_uses_it(self):
    src = open(os.path.join(os.path.dirname(__file__), "..", "modeld.py")).read()
    self.assertIn("from openpilot.selfdrive.modeld.songplus_lat_delay import lat_delay_extra", src)
    self.assertIn('lat_delay = sm["lateralDelay"].lateralDelay + LAT_SMOOTH_SECONDS + lat_delay_extra(CP.carFingerprint, v_ego)', src)


if __name__ == "__main__":
  unittest.main()
