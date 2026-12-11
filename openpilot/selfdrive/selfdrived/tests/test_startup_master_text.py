"""Song PLUS: the startup banner (startupMaster) in Chinese when the UI is in Chinese (events.startup_master_texts)."""
import unittest
from unittest import mock

from opendbc.car.structs import car
from openpilot.common.basedir import BASEDIR
from openpilot.selfdrive.selfdrived import events as ev
from openpilot.selfdrive.selfdrived.events import ET, EVENTS, AlertSize, AlertStatus, AudibleAlert, EventName, Events

ZH_1, ZH_2 = "请始终准备好接管", "本软件为开发版本"
EN_1 = "WARNING: This branch is not tested"


class FakeSM:
  frame = 0


def alert_for(language):
  with mock.patch.object(ev, "ui_language", lambda: language), mock.patch.object(ev, "get_short_branch", lambda: "songplus-test"):
    return EVENTS[EventName.startupMaster][ET.PERMANENT](car.CarParams.new_message(), car.CarState.new_message(), FakeSM(), True, 0, None)


class TestStartupMasterText(unittest.TestCase):
  def test_chinese_ui_gets_chinese_text_and_the_same_banner(self):
    zh, en = alert_for("zh-CHS"), alert_for("en")
    self.assertEqual((zh.alert_text_1, zh.alert_text_2), (ZH_1, ZH_2))
    # only the words change: same status, size, priority, sound and duration as upstream's banner
    for attr in ("alert_status", "alert_size", "priority", "visual_alert", "audible_alert", "duration"):
      self.assertEqual(getattr(zh, attr), getattr(en, attr), attr)
    self.assertEqual(zh.alert_status, AlertStatus.userPrompt)
    self.assertEqual(zh.audible_alert, AudibleAlert.none)
    self.assertEqual(zh.alert_size, AlertSize.mid)

  def test_other_languages_keep_upstream_text(self):
    for language in ("en", "de", "zh-CHT", "ja"):
      a = alert_for(language)
      self.assertEqual((a.alert_text_1, a.alert_text_2), (EN_1, "songplus-test"), language)

  def test_through_events_create_alerts(self):
    events = Events()
    events.add(EventName.startupMaster)
    with mock.patch.object(ev, "ui_language", lambda: "zh-CHS"):
      alerts = events.create_alerts([ET.PERMANENT], [car.CarParams.new_message(), car.CarState.new_message(), FakeSM(), True, 0, None])
    self.assertEqual([(a.alert_type, a.alert_text_1, a.alert_text_2) for a in alerts], [("startupMaster/permanent", ZH_1, ZH_2)])

  def test_chinese_glyphs_are_in_the_ui_font(self):
    # the UI draws Chinese alerts with the zh-CHS fallback font, loaded with the characters of app_zh-CHS.po only
    with open(f"{BASEDIR}/openpilot/selfdrive/ui/translations/app_zh-CHS.po", encoding="utf-8") as f:
      po = f.read()
    self.assertEqual([c for c in ZH_1 + ZH_2 if c not in po], [])


if __name__ == "__main__":
  unittest.main()
