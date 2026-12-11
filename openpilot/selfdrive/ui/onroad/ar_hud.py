"""Song PLUS HUD: bottom glass speed bar, top-right data panel, blind-spot badges, lane position slider at the top,
following distance bar on the left (ar_follow_bar.py, while openpilot has the speed).

State (speed, set speed, units) comes from HudRenderer._update_state; only the drawing differs.
"""
import raylib_nb as rl

from openpilot.common.constants import CV
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.controls.lib import lane_offset as LO
from openpilot.selfdrive.ui.onroad import ar_style as S
from openpilot.selfdrive.ui.onroad.ar_lane_offset import LaneOffsetControl
from openpilot.selfdrive.ui.onroad.ar_long_switch import LongSwitchControl
from openpilot.selfdrive.ui.onroad.hud_renderer import HudRenderer, CRUISE_DISABLED_CHAR
from openpilot.selfdrive.ui.ui_state import ui_state

try:
  from openpilot.selfdrive.ui.onroad import ar_follow_bar as FB
except Exception:   # the follow bar is display only: it never takes the HUD down with it
  cloudlog.exception("follow bar: import failed, hidden")
  FB = None

BAR_W, BAR_H, BAR_MARGIN = 760, 150, 36
PANEL_W, PANEL_ROW = 264, 74

BAR_STATE = {
  S.Mode.ENGAGED: (S.TEAL, "辅助驾驶中"),
  S.Mode.OVERRIDE: (S.GREY, "驾驶员覆盖"),
  S.Mode.OFF: (S.GREY, "未开启"),
  S.Mode.ALERT: (S.RED, "请接管"),
}


class ARHudRenderer(HudRenderer):
  def __init__(self):
    super().__init__()
    self._lane_offset = LaneOffsetControl()
    self._lane_offset_ok = True   # an exception in the slider hides it for the rest of the drive; the HUD carries on
    self.alert_shown = False      # set by the onroad view each frame: a banner owns the top centre, the slider hides
    # bottom left, beside the speed bar: steering + speed / steering only (launches with openpilot longitudinal)
    self._long_switch = LongSwitchControl(BAR_W, BAR_H, BAR_MARGIN)
    self._long_switch_ok = True   # likewise; controlsd keeps the last position the file has
    # left, below the feedback button: the following distance level while openpilot has the speed; display only
    self._follow_bar = None
    if FB is not None:
      try:
        self._follow_bar = FB.FollowBar()
      except Exception:
        cloudlog.exception("follow bar: could not start, hidden until the UI restarts")

  def _follow_bar_failed(self, where: str) -> None:
    cloudlog.exception(f"follow bar: {where} failed, hiding it until the UI restarts")
    self._follow_bar = None

  def _follow_bar_right(self, rect: rl.Rectangle) -> float | None:
    """Right edge of the follow bar while it is shown this frame, else None."""
    fb = self._follow_bar
    return fb.right_edge(rect) if fb is not None and fb.shown else None

  def _slider_failed(self, where: str) -> None:
    cloudlog.exception(f"lane offset slider: {where} failed, hiding it until the UI restarts")
    self._lane_offset_ok = False

  def _long_switch_failed(self, where: str) -> None:
    cloudlog.exception(f"long switch: {where} failed, hiding it until the UI restarts")
    self._long_switch_ok = False

  def handle_press(self, pos) -> bool:
    """Touches on the longitudinal switch or the lane position slider; False = not ours."""
    if self._long_switch_ok:
      try:
        if self._long_switch.handle_press(pos):
          return True
      except Exception:
        self._long_switch_failed("press")
    if not self._lane_offset_ok:
      return False
    try:
      return self._lane_offset.handle_press(pos)
    except Exception:
      self._slider_failed("press")
      return False

  def handle_event(self, ev) -> None:
    """Every touch event of the onroad view, so the slider can follow a sliding finger and the switch a held one."""
    if self._long_switch_ok:
      try:
        self._long_switch.handle_event(ev)
      except Exception:
        self._long_switch_failed("touch event")
    if not self._lane_offset_ok:
      return
    try:
      self._lane_offset.handle_event(ev)
    except Exception:
      self._slider_failed("touch event")

  def _render(self, rect: rl.Rectangle) -> None:
    mode = S.current_mode()
    # soft shade under the bar so it reads on a bright road
    rl.draw_rectangle_gradient_v(int(rect.x), int(rect.y + rect.height - 280), int(rect.width), 280,
                                 rl.Color(0, 0, 0, 0), rl.Color(0, 0, 0, 150))
    if self._follow_bar is not None:   # before the blind-spot badges: the left one moves aside while the bar is shown
      try:
        self._follow_bar.render(rect, mode, (self._font_bold, self._font_semi_bold))
      except Exception:
        self._follow_bar_failed("render")
    self._draw_blindspots(rect, mode)
    self._draw_panel(rect)
    self._draw_bar(rect, mode)
    if self._long_switch_ok:
      try:
        self._long_switch.render(rect, (self._font_bold, self._font_semi_bold))
      except Exception:
        self._long_switch_failed("render")
    if self._lane_offset_ok:
      try:
        self._lane_offset.render(rect, mode, (self._font_bold, self._font_semi_bold), hidden=self.alert_shown)
      except Exception:
        self._slider_failed("render")

  # ---------------------------------------------------------------- bottom bar
  def _draw_bar(self, rect: rl.Rectangle, mode: S.Mode) -> None:
    colour, label = BAR_STATE[mode]
    x = rect.x + rect.width / 2 - BAR_W / 2
    y = rect.y + rect.height - BAR_H - BAR_MARGIN
    S.glass(x, y, BAR_W, BAR_H, 44, 175)
    if mode == S.Mode.ALERT:
      S.rounded_lines(x, y, BAR_W, BAR_H, 44, 3, S.alpha(S.RED, 220))

    S.wheel_icon(x + 92, y + BAR_H / 2 - 10, 36, colour)
    S.draw_text(label, x + 92, y + BAR_H - 42, 22, colour, self._font_semi_bold, anchor="c")

    divider = rl.Color(255, 255, 255, 50)
    rl.draw_rectangle(int(x + 190), int(y + 30), 2, BAR_H - 60, divider)
    rl.draw_rectangle(int(x + BAR_W - 190), int(y + 30), 2, BAR_H - 60, divider)

    S.draw_text(str(round(self.speed)), x + BAR_W / 2, y + 10, 92, S.WHITE, self._font_bold, anchor="c")
    unit = "km/h" if ui_state.is_metric else "mph"
    S.draw_text(unit, x + BAR_W / 2, y + BAR_H - 36, 22, S.GREY, self._font_medium, anchor="c")

    S.draw_text("设定", x + BAR_W - 95, y + 28, 22, S.GREY, self._font_semi_bold, anchor="c")
    set_text = str(round(self.set_speed)) if self.is_cruise_set else CRUISE_DISABLED_CHAR
    set_colour = S.TEAL if (self.is_cruise_set and mode == S.Mode.ENGAGED) else S.GREY
    S.draw_text(set_text, x + BAR_W - 95, y + 56, 52, set_colour, self._font_bold, anchor="c")

  # ---------------------------------------------------------------- data panel
  def _draw_panel(self, rect: rl.Rectangle) -> None:
    sm = ui_state.sm
    cs = sm['carState']
    lead = sm['radarState'].leadOne if sm.valid['radarState'] else None
    has_lead = lead is not None and lead.present
    conv = CV.MS_TO_KPH if ui_state.is_metric else CV.MS_TO_MPH
    unit = "km/h" if ui_state.is_metric else "mph"
    rows = (
      ("方向盘", f"{cs.steeringAngleDeg:.1f}°"),
      ("加速度", f"{cs.aEgo:+.2f} m/s²"),
      ("前车车速", f"{lead.vLead * conv:.0f} {unit}" if has_lead else "–"),
      ("车距时间", f"{lead.dRel / max(1.0, cs.vEgo):.1f} s" if has_lead else "–"),
      ("车道偏移", self._lane_pos_text()),
    )
    x = rect.x + rect.width - PANEL_W - 36
    y = rect.y + 36
    S.glass(x, y, PANEL_W, 40 + len(rows) * PANEL_ROW, 28, 160)
    for i, (key, val) in enumerate(rows):
      yy = y + 20 + i * PANEL_ROW
      S.draw_text(key, x + 26, yy, 21, S.GREY, self._font_semi_bold)
      S.draw_text(val, x + 26, yy + 26, 34, S.WHITE, self._font_bold)

  def _lane_pos_text(self) -> str:
    """where the car centre sits in its lane right now, from the model's near lane lines (same measure as the trim)"""
    sm = ui_state.sm
    if not sm.valid['modelV2']:
      return "–"
    lp = LO.lane_position(sm['modelV2'])
    if not lp.valid:
      return "–"
    cm = int(round((lp.pos - self._lane_offset.mount) * 100))
    return "居中" if cm == 0 else (f"右 {cm}cm" if cm > 0 else f"左 {-cm}cm")

  # ---------------------------------------------------------------- blind spot badges
  def _draw_blindspots(self, rect: rl.Rectangle, mode: S.Mode) -> None:
    if mode == S.Mode.ALERT:
      return
    cs = ui_state.sm['carState']
    yb = rect.y + rect.height / 2 + 40
    fb_right = self._follow_bar_right(rect)   # not None only while FB loaded and the bar is shown
    left_x = rect.x + 40 if fb_right is None or FB is None else fb_right + FB.BADGE_GAP
    for on, x in ((cs.leftBlindspot, left_x), (cs.rightBlindspot, rect.x + rect.width - 160)):
      if not on:
        continue
      S.rounded(x, yb - 70, 120, 140, 30, S.alpha(S.RED, 225))
      S.draw_text("盲区", x + 60, yb - 54, 30, S.WHITE, self._font_bold, anchor="c")
      S.draw_text("有车", x + 60, yb - 12, 30, S.WHITE, self._font_bold, anchor="c")
