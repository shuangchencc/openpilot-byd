"""Song PLUS: the EPS comes up with lane keeping already aborted (events.steer_unavailable_*_alert)."""
import unittest
from unittest import mock

from opendbc.car.structs import car
from openpilot.common.basedir import BASEDIR
from openpilot.common.realtime import DT_CTRL
from openpilot.selfdrive.selfdrived import events as ev
from openpilot.selfdrive.selfdrived.events import ET, EVENTS, AlertSize, AlertStatus, AudibleAlert, EventName, Events, Priority

ZH_TITLE, ZH_BODY = "转向系统启动自检未通过", "请熄火重启，启动时转动方向盘"
# an abort first seen while driving or late: Chinese too, the stock wording and banner sizes
ZH_ABORT = ("转向系统已中止", "请停车熄火后重新启动")
ZH_ABORT_LINE = "转向系统已中止，请停车熄火后重新启动"
STOCK_PERMANENT = "LKAS Fault: Restart the car to engage"
STOCK_NO_ENTRY = "LKAS Fault: Restart the Car"


class FakeSM:
  def __init__(self):
    self.frame = 0


def car_params(brand="byd"):
  CP = car.CarParams.new_message()
  CP.brand = brand
  return CP


def car_state(v_ego=0.):
  CS = car.CarState.new_message()
  CS.vEgo = v_ego
  CS.standstill = v_ego < 0.01
  return CS


class TestSteerStartupAlert(unittest.TestCase):
  def setUp(self):
    ev.steer_fault_startup.__init__()
    ev.ui_language.cache_clear()
    self.sm = FakeSM()
    self.lang = mock.patch.object(ev, "ui_language", lambda: "zh-CHS")
    self.lang.start()

  def tearDown(self):
    self.lang.stop()
    ev.steer_fault_startup.__init__()
    ev.ui_language.cache_clear()

  def alerts(self, CP, CS, frame):
    self.sm.frame = frame
    args = [CP, CS, self.sm, True, 0, None]
    permanent = EVENTS[EventName.steerUnavailable][ET.PERMANENT](*args)
    no_entry = EVENTS[EventName.steerUnavailable][ET.NO_ENTRY](*args)
    return permanent, no_entry

  def run_episode(self, CP, CS, first, last):
    out = None
    for frame in range(first, last + 1):
      out = self.alerts(CP, CS, frame)
    return out

  def test_startup_abort_parked_is_chinese_mid_banner_with_one_chime(self):
    CP, CS = car_params(), car_state()
    permanent, no_entry = self.alerts(CP, CS, int(5.3 / DT_CTRL))   # where 0x62 first showed it
    self.assertEqual((permanent.alert_text_1, permanent.alert_text_2), (ZH_TITLE, ZH_BODY))
    self.assertEqual(permanent.alert_size, AlertSize.mid)
    self.assertEqual(permanent.alert_status, AlertStatus.userPrompt)
    self.assertEqual(permanent.priority, Priority.LOW)
    self.assertEqual(permanent.audible_alert, AudibleAlert.prompt)
    self.assertEqual((no_entry.alert_text_1, no_entry.alert_text_2), (ZH_TITLE, ZH_BODY))
    self.assertEqual(no_entry.audible_alert, AudibleAlert.refuse)
    # the chime only during the first seconds of the episode, so it does not come back after every NO_ENTRY
    permanent, _ = self.run_episode(CP, CS, int(5.3 / DT_CTRL) + 1, int(5.3 / DT_CTRL) + int(ev.STEER_FAULT_SOUND_TIME / DT_CTRL) + 1)
    self.assertEqual(permanent.audible_alert, AudibleAlert.none)
    self.assertEqual(permanent.alert_text_1, ZH_TITLE)
    # and it stays for the whole drive, also once the car moves (the episode began parked)
    permanent, _ = self.run_episode(car_params(), car_state(25.), int(7 / DT_CTRL), int(9 / DT_CTRL))
    self.assertEqual(permanent.alert_text_1, ZH_TITLE)

  def test_english_ui_gets_english_startup_text(self):
    with mock.patch.object(ev, "ui_language", lambda: "en"):
      permanent, no_entry = self.alerts(car_params(), car_state(), 500)
    self.assertEqual((permanent.alert_text_1, permanent.alert_text_2), ("Steering Self-Test Failed", "Switch the car off and on again"))
    self.assertEqual(no_entry.alert_text_1, "Steering Self-Test Failed")

  def test_fault_first_seen_while_moving_gets_the_abort_text(self):
    permanent, no_entry = self.alerts(car_params(), car_state(20.), 500)
    self.assertEqual((permanent.alert_text_1, permanent.alert_text_2), (ZH_ABORT_LINE, ""))
    self.assertEqual(permanent.alert_size, AlertSize.small)   # one line for the rest of the drive, like the stock one
    self.assertEqual(permanent.audible_alert, AudibleAlert.none)
    self.assertEqual((no_entry.alert_text_1, no_entry.alert_text_2), ZH_ABORT)
    self.assertEqual(no_entry.audible_alert, AudibleAlert.refuse)
    with mock.patch.object(ev, "ui_language", lambda: "en"):
      permanent, no_entry = self.alerts(car_params(), car_state(20.), 501)
    self.assertEqual(permanent.alert_text_1, STOCK_PERMANENT)
    self.assertEqual(no_entry.alert_text_2, STOCK_NO_ENTRY)

  def test_fault_first_seen_late_gets_the_abort_text(self):
    permanent, _ = self.alerts(car_params(), car_state(), int((ev.STEER_FAULT_STARTUP_WINDOW + 10) / DT_CTRL))
    self.assertEqual(permanent.alert_text_1, ZH_ABORT_LINE)

  def test_other_brands_keep_stock_text(self):
    permanent, no_entry = self.alerts(car_params("toyota"), car_state(), 500)
    self.assertEqual(permanent.alert_text_1, STOCK_PERMANENT)
    self.assertEqual(no_entry.alert_text_2, STOCK_NO_ENTRY)

  def test_new_episode_after_a_gap(self):
    CP = car_params()
    permanent, _ = self.run_episode(CP, car_state(), 500, 600)
    self.assertEqual(permanent.alert_text_1, ZH_TITLE)
    # a gap shorter than STEER_FAULT_NEW_EPISODE_GAP is the same episode
    permanent, _ = self.alerts(CP, car_state(20.), 600 + int(0.5 / DT_CTRL))
    self.assertEqual(permanent.alert_text_1, ZH_TITLE)
    # gone for longer, then back while driving: an abort while moving, the abort text
    permanent, _ = self.alerts(CP, car_state(20.), 30000)
    self.assertEqual(permanent.alert_text_1, ZH_ABORT_LINE)

  def test_through_events_create_alerts(self):
    events = Events()
    events.add(EventName.steerUnavailable)
    self.sm.frame = 530
    alerts = events.create_alerts([ET.PERMANENT, ET.NO_ENTRY], [car_params(), car_state(), self.sm, True, 0, None])
    by_type = {a.alert_type: a for a in alerts}
    self.assertEqual(by_type["steerUnavailable/permanent"].alert_text_1, ZH_TITLE)
    self.assertEqual(by_type["steerUnavailable/noEntry"].alert_text_1, ZH_TITLE)
    # the immediate-disable alert (an abort while engaged): Chinese title and body, everything else as the stock one
    args = [car_params(), car_state(20.), self.sm, True, 0, None]
    zh = EVENTS[EventName.steerUnavailable][ET.IMMEDIATE_DISABLE](*args)
    stock = ev.ImmediateDisableAlert(STOCK_NO_ENTRY)
    self.assertEqual((zh.alert_text_1, zh.alert_text_2), ZH_ABORT)
    for k in ("alert_status", "alert_size", "priority", "visual_alert", "audible_alert", "duration", "creation_delay"):
      self.assertEqual(getattr(zh, k), getattr(stock, k), k)
    args[0] = car_params("toyota")
    self.assertEqual(EVENTS[EventName.steerUnavailable][ET.IMMEDIATE_DISABLE](*args).alert_text_2, STOCK_NO_ENTRY)
    with mock.patch.object(ev, "ui_language", lambda: "en"):
      en = EVENTS[EventName.steerUnavailable][ET.IMMEDIATE_DISABLE](car_params(), car_state(20.), self.sm, True, 0, None)
    self.assertEqual((en.alert_text_1, en.alert_text_2), ("TAKE CONTROL IMMEDIATELY", STOCK_NO_ENTRY))

  def test_ui_language_reads_param(self):
    self.lang.stop()   # the real, cached function again
    ev.ui_language.cache_clear()
    try:
      for stored in ("zh-CHS", "main_zh-CHS"):   # the device stores "zh-CHS"; older settings "main_<code>"
        with mock.patch.object(ev, "Params") as P:
          P.return_value.get.return_value = stored
          self.assertEqual(ev.ui_language(), "zh-CHS")
        ev.ui_language.cache_clear()
      with mock.patch.object(ev, "Params") as P:
        P.return_value.get.return_value = None
        self.assertEqual(ev.ui_language(), "en")
      ev.ui_language.cache_clear()
      with mock.patch.object(ev, "Params", side_effect=RuntimeError):
        self.assertEqual(ev.ui_language(), "en")
    finally:
      ev.ui_language.cache_clear()
      self.lang.start()

  def test_chinese_glyphs_are_in_the_ui_font(self):
    # the UI draws Chinese alerts with the zh-CHS fallback font, loaded with the characters of app_zh-CHS.po only
    with open(f"{BASEDIR}/openpilot/selfdrive/ui/translations/app_zh-CHS.po", encoding="utf-8") as f:
      po = f.read()
    missing = [c for c in ZH_TITLE + ZH_BODY + "".join(ZH_ABORT) + ZH_ABORT_LINE if c not in po]
    self.assertEqual(missing, [])


if __name__ == "__main__":
  unittest.main()
