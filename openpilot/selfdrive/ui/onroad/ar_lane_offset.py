"""Song PLUS lane position control: a long horizontal slider at the top of the AR onroad view.

Layout and touch logic: lane_offset_slider.py (slide to adjust, top of the screen, a long bar).
Settings go to the file controlsd reads (selfdrive/controls/lib/lane_offset.py); nothing here touches the car directly.
The bar is hidden while an alert banner (which also sits at the top centre) or a critical alert is up.
Co-drive (人车共驾): controlsd's trim status (lane_offset.StatusReader) adds the target marker with its hold
ring, the 共驾 line and the 设为默认 button (see lane_offset_slider.py), and decides the thumb ring's colour. A missing,
stale or unreadable status shows none of that; any error in that part hides only it until the UI restarts.
Co-drive shown as it happens (lane_offset_slider.CodriveDisplay): while a co-drive offset
is in the target it is a thumb-size amber knob moving with it, the track lit amber over what the push added (from the
target without co-drive, lane_offset_slider.codrive_band), the value box the total over 共驾中 / 共驾 25s; a push being
watched fills a ring; a push the trim cannot follow says 共驾暂停 (车速<43km/h).
"""
from __future__ import annotations

import time

import raylib_nb as rl

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.controls.lib import lane_offset as LO
from openpilot.selfdrive.ui.onroad import ar_style as S
from openpilot.selfdrive.ui.onroad import lane_offset_slider as SL


class LaneOffsetControl:
  def __init__(self):
    self._reader = LO.SettingsReader(period=0.5)
    self._settings = LO.Settings()
    self._input = SL.SliderInput()
    self._layout: SL.Layout | None = None
    self._visible = False
    self._flash_until = 0.0
    self._flash_key = ""
    self._offer: LO.Settings | None = None   # what the 设为默认 button shown this frame would write
    self._extras_ok = True                   # the co-drive display; a failure hides only it, the slider carries on
    self._status = self._marker = self._default = self._codrive = None
    try:
      self._status = LO.StatusReader()
      self._marker = SL.Marker()
      self._default = SL.DefaultButton()
      self._codrive = SL.CodriveDisplay()
    except Exception:                        # e.g. a lane_offset.py without the status: the slider as before
      cloudlog.exception("lane offset co-drive display unavailable")
      self._extras_ok = False

  @property
  def mount(self) -> float:
    return self._settings.mount

  # ---------------------------------------------------------------- input
  def handle_press(self, pos) -> bool:
    """True if the touch was ours (then the onroad view must not toggle the sidebar)."""
    if not self._visible:
      return False
    lay = self._layout
    if self._offer is not None:
      claimed, new = self._extra("press", lambda: self._default.press(lay, pos.x, pos.y, self._offer, time.monotonic())) or (False, None)
      if claimed:
        self._offer = None
        self._write(new)
        return True
    claimed, new = self._input.press(lay, pos.x, pos.y, self._settings, time.monotonic())
    if new is not None:
      self._write(new)
      chip = lay is not None and lay.chip_hit.contains(pos.x, pos.y)
      self._flash_key, self._flash_until = ("auto" if chip else "toggle"), time.monotonic() + 0.25
    return claimed

  def handle_event(self, ev) -> None:
    """Every touch event of the onroad view (press, move, release), for sliding."""
    if not self._input.dragging or ev.slot != 0:
      return
    if ev.left_released:
      new = self._input.release(self._settings)
      if new is not None:
        self._write(new)
    elif ev.left_down:
      self._input.move(self._layout, ev.pos.x, time.monotonic())

  def _write(self, new: LO.Settings) -> None:
    try:
      LO.write_settings(new, self._reader.path)
      self._settings = new
      self._reader.settings = new
    except OSError:
      cloudlog.exception("lane offset: could not write settings")

  def _extra(self, where: str, fn, *args):
    """One part of the co-drive display; any error hides all of it until the UI restarts (None)."""
    if not self._extras_ok:
      return None
    try:
      return fn(*args)
    except Exception:
      cloudlog.exception(f"lane offset co-drive display: {where} failed, hiding it until the UI restarts")
      self._extras_ok = False
      self._offer = None
      return None

  # ---------------------------------------------------------------- drawing
  def render(self, rect: rl.Rectangle, mode: S.Mode, fonts, hidden: bool = False) -> None:
    font_bold, font_semi = fonts
    now = time.monotonic()
    if not self._input.dragging:
      self._settings = self._reader.get(now)
    s = self._settings
    self._layout = SL.layout(rect.x, rect.y, rect.width, rect.height)
    self._visible = self._layout is not None and not hidden and mode != S.Mode.ALERT
    new = self._input.tick(s, now, self._visible)
    if new is not None:
      self._write(new)
      s = new
    st = self._extra("status", lambda: self._status.get(now)) if self._visible else None
    marker_cm = self._extra("marker", lambda: self._marker.update(st, now))
    cv = self._extra("codrive", lambda: self._codrive.update(st, now))   # every frame: hidden = no status, resets it
    dragging = self._input.dragging
    self._offer = self._extra("button", lambda: self._default.offer(st, s, now, dragging)) if self._visible else None
    if not self._visible:
      return
    lay = self._layout
    assert lay is not None

    cm = self._input.drag_cm if dragging else int(round(s.offset * 100))
    lit = s.on or dragging
    active = s.on and mode == S.Mode.ENGAGED
    trimming = bool(self._extra("ring", SL.ring_lit, st))
    flash = now < self._flash_until

    b = lay.bar
    S.glass(b.x, b.y, b.w, b.h, b.h / 2, 175)

    # toggle zone
    t = lay.toggle
    if flash and self._flash_key == "toggle":
      S.rounded(t.x + 8, t.y + 8, t.w - 16, t.h - 16, (t.h - 16) / 2, S.alpha(S.WHITE, 40))
    tcx = t.x + SL.TOGGLE_W / 2 + 6
    S.draw_text(SL.TEXT_TITLE, tcx, b.y + 16, 24, S.GREY, font_semi, anchor="c")
    S.draw_text(SL.TEXT_ON if s.on else SL.TEXT_OFF, tcx, b.y + 50, 34, S.TEAL if s.on else S.GREY, font_bold, anchor="c")
    rl.draw_rectangle(int(t.x + t.w), int(b.y + 24), 2, int(b.h - 48), rl.Color(255, 255, 255, 50))

    # track: rail, the part from centre to the spot in teal, a tick every 5 cm (centre taller), thumb
    ty = lay.track_y
    rl.draw_rectangle_rounded(rl.Rectangle(lay.x0, ty - 3, lay.x1 - lay.x0, 6), 1.0, 8, S.alpha(S.WHITE, 70))
    xc, xt = SL.cm_to_x(0, lay.x0, lay.x1), SL.cm_to_x(cm, lay.x0, lay.x1)
    if lit and cm != 0:
      lo, hi = min(xc, xt), max(xc, xt)
      rl.draw_rectangle_rounded(rl.Rectangle(lo, ty - 4, hi - lo, 8), 1.0, 8, S.alpha(S.TEAL, 230 if s.on else 150))
    for tick in range(-LO.MAX_OFFSET_CM, LO.MAX_OFFSET_CM + 1, LO.OFFSET_STEP_CM):
      tx = SL.cm_to_x(tick, lay.x0, lay.x1)
      hh, ww, a = (40, 4, 200) if tick == 0 else (16, 2, 110)
      rl.draw_rectangle(int(tx - ww / 2), int(ty - hh / 2), ww, hh, rl.Color(255, 255, 255, a))
    S.draw_text(SL.TEXT_LEFT, lay.x0 - SL.END_LABEL_W / 2, ty - 15, 26, S.GREY, font_semi, anchor="c")
    S.draw_text(SL.TEXT_RIGHT, lay.x1 + SL.END_LABEL_W / 2, ty - 15, 26, S.GREY, font_semi, anchor="c")
    knob = cv is not None and cv.knob and marker_cm is not None and not dragging
    if knob:
      self._extra("knob", self._draw_codrive_band, lay, SL.codrive_band(st, marker_cm))
    elif marker_cm is not None:
      self._extra("marker", self._draw_marker, lay, marker_cm, st)
    if dragging:
      rl.draw_circle_v(rl.Vector2(xt, ty), SL.THUMB_R + 8, S.alpha(S.TEAL, 70))
      rl.draw_circle_v(rl.Vector2(xt, ty), SL.THUMB_R + 2, S.TEAL)
    else:
      rl.draw_circle_v(rl.Vector2(xt, ty), SL.THUMB_R, S.WHITE if lit else S.GREY)
      if s.on:
        # teal only while the trim is trimming (controlsd's status), grey otherwise; with the co-drive display
        # failed (no status read any more) the old rule: teal while engaged
        if self._extras_ok:
          ring = S.TEAL if trimming else S.GREY
        else:
          ring = S.TEAL if active else S.alpha(S.TEAL, 150)
        rl.draw_ring(rl.Vector2(xt, ty), SL.THUMB_R - 7, SL.THUMB_R - 2, 0, 360, 40, ring)
    if knob:
      self._extra("knob", self._draw_knob, lay, marker_cm, st)
    if cv is not None and cv.ring > 0 and not dragging:
      self._extra("ring", self._draw_push_ring, SL.cm_to_x(marker_cm, lay.x0, lay.x1) if marker_cm is not None else xt,
                  ty, cv.ring)

    # value; under it the co-drive line (CodriveView: the total over 共驾中 while it is live, 共驾暂停 when a push cannot
    # be followed, 共驾 偏左 12cm while an offset is held without trimming)
    v = lay.value
    colour = S.TEAL_LIGHT if dragging else S.TEAL if active else S.WHITE if s.on else S.GREY
    view = None if dragging or cv is None or cv.mode == "none" else cv
    if view is None:
      S.draw_text(SL.describe_offset(cm), v.x + v.w / 2, ty - 21, 38, colour, font_bold, anchor="c")
    else:
      big = view.big if view.big is not None else SL.describe_offset(cm)
      big_colour = S.AMBER if view.big_amber else colour
      if view.small:
        S.draw_text(big, v.x + v.w / 2, b.y + 16, 34, big_colour, font_bold, anchor="c")
        self._extra("text", S.draw_text, view.small, v.x + v.w / 2, b.y + 64, 26, S.AMBER if view.small_amber else S.GREY,
                    font_bold, "c")
      else:
        S.draw_text(big, v.x + v.w / 2, ty - 21, 38, big_colour, font_bold, anchor="c")

    # 自动 chip
    c = lay.chip
    if s.auto:
      S.rounded(c.x, c.y, c.w, c.h, c.h / 2, S.alpha(S.TEAL, 215 if s.on else 110))
      S.draw_text(SL.TEXT_AUTO, c.x + c.w / 2, c.y + 14, 28, rl.Color(0x06, 0x22, 0x1D, 255), font_bold, anchor="c", shadow=False)
    else:
      S.glass(c.x, c.y, c.w, c.h, c.h / 2, 150)
      S.draw_text(SL.TEXT_AUTO, c.x + c.w / 2, c.y + 14, 28, S.GREY, font_bold, anchor="c")
    if flash and self._flash_key == "auto":
      S.rounded_lines(c.x - 4, c.y - 4, c.w + 8, c.h + 8, (c.h + 8) / 2, 3, S.alpha(S.WHITE, 160))

    # 设为默认, below the bar
    if self._offer is not None:
      self._extra("button", self._draw_default_button, lay, font_bold)

  def _draw_marker(self, lay: SL.Layout, marker_cm: float, st: LO.Status | None) -> None:
    """Hollow marker at the trim's target (amber while it holds a co-drive offset), the hold's ring running down."""
    c = rl.Vector2(SL.cm_to_x(marker_cm, lay.x0, lay.x1), lay.track_y)
    colour = S.AMBER if SL.marker_is_codrive(st) else S.TEAL_LIGHT
    rl.draw_circle_v(c, SL.MARKER_R, rl.Color(0x0B, 0x0D, 0x10, 200))
    rl.draw_ring(c, SL.MARKER_R - 5, SL.MARKER_R, 0, 360, 36, colour)
    frac = SL.hold_fraction(st)
    if frac > 0:
      rl.draw_ring(c, SL.MARKER_R + 3, SL.MARKER_R + 7, -90, -90 + 360 * frac, 48, S.alpha(S.AMBER, 220))

  @staticmethod
  def _draw_codrive_band(lay: SL.Layout, band: tuple[float, float] | None) -> None:
    """The track lit amber over SL.codrive_band (cm): how far co-drive has moved the target."""
    if band is None:
      return
    xa, xb = SL.cm_to_x(band[0], lay.x0, lay.x1), SL.cm_to_x(band[1], lay.x0, lay.x1)
    lo, hi = min(xa, xb), max(xa, xb)
    if hi - lo >= 1.0:
      rl.draw_rectangle_rounded(rl.Rectangle(lo, lay.track_y - 4, hi - lo, 8), 1.0, 8, S.alpha(S.AMBER, 230))

  @staticmethod
  def _draw_knob(lay: SL.Layout, knob_cm: float, st: LO.Status | None) -> None:
    """Co-drive live: the trim's target as a thumb-size amber knob (glowing while a push moves it), with the hold's ring
    running down around it in white."""
    c = rl.Vector2(SL.cm_to_x(knob_cm, lay.x0, lay.x1), lay.track_y)
    if st is not None and st.phase in ("follow", "capped"):
      rl.draw_circle_v(c, SL.THUMB_R + 8, S.alpha(S.AMBER, 70))
    rl.draw_circle_v(c, SL.THUMB_R, S.AMBER)
    rl.draw_ring(c, SL.THUMB_R - 7, SL.THUMB_R - 2, 0, 360, 40, rl.Color(0x0B, 0x0D, 0x10, 170))
    frac = SL.hold_fraction(st)
    if frac > 0:
      rl.draw_ring(c, SL.THUMB_R + 3, SL.THUMB_R + 7, -90, -90 + 360 * frac, 48, S.alpha(S.WHITE, 220))

  @staticmethod
  def _draw_push_ring(x: float, y: float, frac: float) -> None:
    """A push being watched: an amber ring filling toward the moment the target starts to follow."""
    rl.draw_ring(rl.Vector2(x, y), SL.THUMB_R + 5, SL.THUMB_R + 10, -90, -90 + 360 * frac, 48, S.alpha(S.AMBER, 230))

  def _draw_default_button(self, lay: SL.Layout, font_bold) -> None:
    d = lay.default_btn
    S.glass(d.x, d.y, d.w, d.h, d.h / 2, 190)
    S.rounded_lines(d.x, d.y, d.w, d.h, d.h / 2, 3, S.alpha(S.AMBER, 230))
    S.draw_text(SL.TEXT_SET_DEFAULT, d.x + d.w / 2, d.y + 13, 30, S.AMBER, font_bold, anchor="c")
