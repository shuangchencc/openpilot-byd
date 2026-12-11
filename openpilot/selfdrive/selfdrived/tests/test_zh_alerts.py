"""Song PLUS Chinese alerts: device temperature, and that every character of every Chinese alert text in events.py can
be drawn by the UI. The steering-abort texts are in test_steer_startup_alert.py."""
import io
import tokenize
import unittest
from unittest import mock

from opendbc.car.structs import car
from openpilot.cereal import log
from openpilot.common.basedir import BASEDIR
from openpilot.selfdrive.selfdrived import events as ev
from openpilot.selfdrive.selfdrived.events import ET, EVENTS, AlertSize, AudibleAlert, EventName

EVENTS_PY = f"{BASEDIR}/openpilot/selfdrive/selfdrived/events.py"
PO = f"{BASEDIR}/openpilot/selfdrive/ui/translations/app_zh-CHS.po"
FONT = f"{BASEDIR}/openpilot/selfdrive/assets/fonts/NotoSansCJKsc-Regular.otf"


class SM:
  def __init__(self, cpu=(60., 84.6), gpu=(80.,), mem=70.):
    self.frame = 50000
    self.ds = log.DeviceState.new_message()
    self.ds.cpuTempC = list(cpu)
    self.ds.gpuTempC = list(gpu)
    self.ds.memoryTempC = mem

  def __getitem__(self, name):
    assert name == "deviceState"
    return self.ds


def alert(event, et, sm, lang, soft_disable_time=200):
  # soft_disable_time: selfdrived's countdown (frames); 200 = 2 s left, so a soft disable is still the soft one
  CP = car.CarParams.new_message()
  CP.brand = "byd"
  with mock.patch.object(ev, "ui_language", lambda: lang):
    a = EVENTS[event][et]
    return a(CP, car.CarState.new_message(), sm, True, soft_disable_time, None) if callable(a) else a


def chinese_in_string_literals(path):
  """the non-ASCII characters of events.py's string literals (comments are never drawn)"""
  with open(path, encoding="utf-8") as f:
    src = f.read()
  kinds = {tokenize.STRING, getattr(tokenize, "FSTRING_MIDDLE", tokenize.STRING)}
  return {c for t in tokenize.generate_tokens(io.StringIO(src).readline) if t.type in kinds for c in t.string if ord(c) > 0x7f}


class TestDeviceTemperature(unittest.TestCase):
  def test_fan_malfunction_says_the_device_is_hot(self):
    a = alert(EventName.fanMalfunction, ET.PERMANENT, SM(), "zh-CHS")
    self.assertEqual((a.alert_text_1, a.alert_text_2), ("设备温度高", "85 °C"))
    self.assertEqual(a.alert_size, AlertSize.mid)
    self.assertEqual(a.audible_alert, AudibleAlert.none)
    a = alert(EventName.fanMalfunction, ET.PERMANENT, SM(cpu=(70.,), gpu=(91.4,), mem=60.), "zh-CHS")
    self.assertEqual(a.alert_text_2, "91 °C")   # the hottest of cpu, gpu and memory, as the overheat alert
    a = alert(EventName.fanMalfunction, ET.PERMANENT, SM(), "en")
    self.assertEqual((a.alert_text_1, a.alert_text_2), ("Fan Malfunction", "Contact comma.ai/support"))

  def test_overheat(self):
    sm = SM(cpu=(97.2,))
    a = alert(EventName.overheat, ET.PERMANENT, sm, "zh-CHS")
    self.assertEqual((a.alert_text_1, a.alert_text_2), ("设备过热", "97 °C"))
    a = alert(EventName.overheat, ET.NO_ENTRY, sm, "zh-CHS")
    self.assertEqual(a.alert_text_2, "设备过热")
    a = alert(EventName.overheat, ET.SOFT_DISABLE, sm, "zh-CHS")
    self.assertEqual((a.alert_text_1, a.alert_text_2), ("TAKE CONTROL IMMEDIATELY", "设备过热"))
    self.assertEqual(a.audible_alert, AudibleAlert.warningSoft)
    for et, expected in ((ET.PERMANENT, ("System Overheated", "97 °C")), (ET.NO_ENTRY, ("openpilot Unavailable", "System Overheated")),
                         (ET.SOFT_DISABLE, ("TAKE CONTROL IMMEDIATELY", "System Overheated"))):
      a = alert(EventName.overheat, et, sm, "en")
      self.assertEqual((a.alert_text_1, a.alert_text_2), expected)

  def test_overheat_soft_disable_still_turns_immediate_at_the_end(self):
    a = alert(EventName.overheat, ET.SOFT_DISABLE, SM(), "zh-CHS", soft_disable_time=10)   # < 0.5 s left
    self.assertEqual(a.audible_alert, AudibleAlert.warningImmediateSystem)
    self.assertEqual(a.alert_text_2, "设备过热")


class TestGlyphs(unittest.TestCase):
  def test_every_chinese_character_of_events_py_is_loaded_by_the_ui(self):
    chars = chinese_in_string_literals(EVENTS_PY) - {"°"}   # ° is in EXTRA_FONT_CHARS
    self.assertGreater(len(chars), 40)
    for must in "设备温度高过热转向系统已中止请停车熄火后重新启动方盘":
      self.assertIn(must, chars)
    with open(PO, encoding="utf-8") as f:
      po = f.read()
    self.assertEqual(sorted(c for c in chars if c not in po), [])

  def test_the_font_file_has_every_glyph(self):
    try:
      from fontTools.ttLib import TTFont
    except ImportError:
      self.skipTest("fontTools not installed (the device-install checks the font file's sha256 instead)")
    cmap = TTFont(FONT).getBestCmap()
    chars = chinese_in_string_literals(EVENTS_PY)
    self.assertEqual(sorted(c for c in chars if ord(c) not in cmap), [])


if __name__ == "__main__":
  unittest.main()
