"""Song PLUS voice feedback button, top left of the AR onroad view (recording logic: feedback_recorder.py).

  idle       glass circle, white microphone; amber badge = feedback not yet dealt with (pending count)
  recording  red circle with a white stop square, pulsing ring, elapsed time under it
             (amber "!" before the time when no audio arrives from the microphone)
  saved      teal ring for a second, the badge counts the new one
Only shapes and digits are drawn: the HUD font is a subset (ar_style.HUD_CJK), so no new Chinese text here.
A failure anywhere hides the button for the rest of the drive; the rest of the HUD carries on.
"""
import json
import math
import time

import raylib_nb as rl

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.ui.onroad import ar_style as S
from openpilot.selfdrive.ui.onroad import feedback_recorder as FR
from openpilot.selfdrive.ui.ui_state import ui_state

TAP_DEBOUNCE_S = 0.6     # a bounce or a double tap must not stop the recording it just started
SAVED_FLASH_S = 1.2
LANE_OFFSET_FILE = "/data/songplus-lane-offset.json"


def car_snapshot() -> dict:
  """What the car and openpilot were doing at the tap, for working out later what the feedback is about."""
  sm = ui_state.sm
  out: dict = {"ui_status": ui_state.status.name}
  try:
    cs = sm['carState']
    out["car"] = {
      "v_kph": round(cs.vEgo * 3.6, 1), "a": round(cs.aEgo, 2),
      "steer_deg": round(cs.steeringAngleDeg, 1), "steer_torque": round(cs.steeringTorque, 1),
      "steering_pressed": cs.steeringPressed, "brake": cs.brakePressed, "gas": cs.gasPressed,
      "cruise_on": cs.cruiseState.enabled, "cruise_kph": round(cs.cruiseState.speed * 3.6, 1),
      "left_blinker": cs.leftBlinker, "right_blinker": cs.rightBlinker,
    }
    ss = sm['selfdriveState']
    out["openpilot"] = {"enabled": ss.enabled, "active": ss.active, "alert": [ss.alertText1, ss.alertText2],
                        "alert_type": ss.alertType}
    for gps in ("gpsLocationExternal", "gpsLocation"):
      if sm.valid[gps] and sm[gps].hasFix:
        g = sm[gps]
        out["gps"] = {"lat": g.latitude, "lon": g.longitude, "source": gps}
        break
  except Exception as e:  # the snapshot is a bonus; the recording matters more
    out["snapshot_error"] = f"{type(e).__name__}: {e}"
  try:
    with open(LANE_OFFSET_FILE) as f:
      out["lane_offset"] = json.load(f)
  except (OSError, ValueError):
    pass
  return out


class FeedbackButton:
  def __init__(self):
    self._ok = True
    self._rec: FR.FeedbackRecorder | None = None
    self._last_tap = -1e9
    self._seen_saved = 0
    self._flash_until = 0.0
    self._origin = (0.0, 0.0)
    try:
      self._rec = FR.FeedbackRecorder()
      self._seen_saved = len(self._rec.saved)
    except Exception:
      self._fail("setup")

  def _fail(self, where: str) -> None:
    cloudlog.exception(f"feedback button: {where} failed, hiding it until the UI restarts")
    self._ok = False

  # ---------------------------------------------------------------- input
  def handle_press(self, pos) -> bool:
    """True if the touch was on the button (then the onroad view must not toggle the sidebar)."""
    if not self._ok or self._rec is None or not FR.button_hit(*self._origin, pos.x, pos.y):
      return False
    now = time.monotonic()
    if now - self._last_tap < TAP_DEBOUNCE_S:
      return True
    self._last_tap = now
    try:
      started = self._rec.toggle(car_snapshot())
      cloudlog.info(f"feedback button: {'recording' if started else 'stop'}")
    except Exception:
      self._fail("tap")
    return True

  # ---------------------------------------------------------------- drawing
  def render(self, rect: rl.Rectangle, fonts) -> None:
    if not self._ok or self._rec is None:
      return
    try:
      self._draw(rect, fonts)
    except Exception:
      self._fail("render")

  def _draw(self, rect: rl.Rectangle, fonts) -> None:
    rec = self._rec
    self._origin = (rect.x, rect.y)
    x, y, w, h = FR.button_box(rect.x, rect.y)
    cx, cy, r = x + w / 2, y + h / 2, w / 2
    now = time.monotonic()
    if len(rec.saved) != self._seen_saved:
      self._seen_saved = len(rec.saved)
      self._flash_until = now + SAVED_FLASH_S

    if rec.recording:
      pulse = 0.5 + 0.5 * math.sin(now * 2 * math.pi / 1.2)
      rl.draw_circle_v(rl.Vector2(cx, cy), r + 6 + 6 * pulse, S.alpha(S.RED, 70 + 60 * pulse))
      rl.draw_circle_v(rl.Vector2(cx, cy), r, S.alpha(S.RED, 150 if rec.saving else 235))
      sq = 34
      S.rounded(cx - sq / 2, cy - sq / 2, sq, sq, 6, S.WHITE)
      label = FR.format_elapsed(rec.elapsed())
      colour = S.WHITE
      if rec.no_audio():
        label, colour = "! " + label, S.AMBER
      S.draw_text(label, cx, y + h + 10, 30, colour, fonts[0], anchor="c")
    else:
      rl.draw_circle_v(rl.Vector2(cx, cy), r, S.alpha(S.GLASS, 175))
      edge = S.TEAL if now < self._flash_until else S.GLASS_EDGE
      rl.draw_ring(rl.Vector2(cx, cy), r - (4 if now < self._flash_until else 1.5), r, 0, 360, 48, edge)
      self._mic(cx, cy, S.WHITE)

    n = rec.pending_count()
    if n > 0:
      text = str(n) if n < 100 else "99+"
      bw = max(44.0, S.text_width(text, 26, fonts[0]) + 22)
      bx, by = x + w - bw / 2 + 6, y - 6
      S.rounded(bx - bw / 2, by - 22, bw, 44, 22, S.AMBER)
      S.draw_text(text, bx, by - 17, 26, rl.Color(20, 20, 20, 255), fonts[0], anchor="c", shadow=False)

  @staticmethod
  def _mic(cx: float, cy: float, colour: rl.Color) -> None:
    S.rounded(cx - 13, cy - 34, 26, 42, 13, colour)                       # capsule
    rl.draw_ring(rl.Vector2(cx, cy - 6), 21, 26, 0, 180, 24, colour)      # cradle (lower half: y points down)
    rl.draw_rectangle_rec(rl.Rectangle(cx - 2.5, cy + 19, 5, 13), colour)  # stem
    S.rounded(cx - 15, cy + 30, 30, 5, 2.5, colour)                       # base

  def close(self) -> None:
    if self._rec is not None:
      self._rec.close()
