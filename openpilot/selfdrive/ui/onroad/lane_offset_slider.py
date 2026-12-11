"""Geometry and touch logic of the Song PLUS lane position slider (top of the AR onroad view). No drawing here.

Slide to adjust, on a long horizontal bar at the top of the screen:

  ( 车道位置 )  左 |----+----+----+----|----+----+----+----| 右   偏右 10cm   [自动]
    已开启                          centre             thumb

- toggle zone (left): tap = trim on / off
- track: press, slide, lift = the spot left/right of centre, 1 cm steps, -30..+30 cm, magnetic within 2 cm of centre;
  only the lift writes the setting (and switches the trim on). The lift's own position is never used: on the touch
  screen a released finger can report (0, 0); the value is the last one seen while the finger was down.
- 自动 chip (right): tap = automatic step away from a close barrier / road edge on / off
- the value text between track and chip shows the spot; a tap there does nothing
Every press on the bar is claimed, so it never toggles the sidebar.

Co-drive (人车共驾), from controlsd's status (lane_offset.StatusReader; none of it while that is
missing, stale or unreadable):
- the thumb stays on the setting; a hollow marker on the track = where the trim is taking the car now (setting +
  automatic step + co-drive; amber while a co-drive offset is in it), with a ring around it that runs down over the
  30 s hold; during the walk back the marker slides home under the thumb
- the value box adds "共驾 偏左 12cm" (the co-drive offset) while one is held
- 设为默认 under the value box, below the bar: setting + co-drive becomes the new default (lane_offset.default_from_codrive,
  5 cm steps), shown only while that would change the setting; controlsd then drops the co-drive offset
- the thumb's ring is teal only while the trim is actually trimming (its state "active"), grey otherwise

Co-drive shown as it happens: a change the co-drive makes to the offset shows on the top bar while it happens, and a
push that cannot move anything (e.g. below V_MIN) says so. CodriveDisplay decides, from the same status:
- "live": a co-drive offset is part of the target (or a push is moving it): the target becomes a thumb-size amber knob
  that moves with it, the track is lit amber over what the push added (codrive_band: from the target without
  co-drive, i.e. the setting plus the automatic step as walked, to the knob), and the value box shows the total in
  amber (where the trim is taking the car now) over 共驾中 / 共驾 25s (the hold's seconds left) / 共驾 (walking back)
- "push": a push is being watched while the trim is active: 共驾 按住 under the setting, and an amber ring filling over
  the CODRIVE_PUSH_S before the target starts to follow
- "paused": a push held PUSH_HINT_S while the trim cannot follow it: 共驾暂停, and 车速<43km/h when that is why; it stays
  HINT_LINGER_S after the hand lets go
- "held": a co-drive offset kept while the trim is not trimming: the setting over 共驾 偏左 12cm, as before
Only characters already in the HUD font (ar_style.HUD_CJK) are used.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from openpilot.selfdrive.controls.lib import lane_offset as LO

BAR_W, BAR_H, BAR_TOP = 1440, 112, 24
PANEL_RESERVE = 300 + 24      # the data panel at the top right (264 wide, 36 margin) plus a gap
SIDE_MARGIN = 36
TOGGLE_W, VALUE_W, CHIP_W, CHIP_H = 210, 210, 132, 60
GAP = 20
END_LABEL_W = 44              # "左" / "右" beside the track ends
THUMB_R = 26
MAGNET_CM = 2
DRAG_STALE_S = 5.0            # no touch event for this long while sliding: treat as lifted
DEFAULT_BTN_H, DEFAULT_BTN_GAP = 60, 12   # 设为默认: under the value box, this far below the bar
MARKER_R = 15                 # the hollow target marker on the track
MARKER_TAU = 0.15             # s, the marker glides between the status updates (5 Hz)
DEFAULT_BLOCK_S = 2.0         # after a 设为默认 press the button stays away this long (one write per press)

TEXT_TITLE = "车道位置"
TEXT_ON, TEXT_OFF = "已开启", "未开启"
TEXT_AUTO = "自动"
TEXT_LEFT, TEXT_RIGHT = "左", "右"
TEXT_CENTRE = "居中"
TEXT_CODRIVE = "共驾"
TEXT_SET_DEFAULT = "设为默认"
TEXT_CODRIVE_ON = "共驾中"
TEXT_CODRIVE_HOLD_ON = "共驾 按住"
TEXT_CODRIVE_PAUSED = "共驾暂停"
TEXT_CODRIVE_SLOW = f"车速<{round(LO.V_MIN * 3.6)}km/h"   # 车速<43km/h
PUSH_HINT_S = 1.0             # a push the trim cannot follow is mentioned once it lasts this long (not a short correction)
HINT_LINGER_S = 3.0           # ... and stays this long after the hand lets go
PUSH_RING_MAX = 0.95          # the push ring stops short of full until the target really starts to follow


@dataclass(frozen=True)
class Box:
  x: float
  y: float
  w: float
  h: float

  def contains(self, px: float, py: float) -> bool:
    return self.x <= px <= self.x + self.w and self.y <= py <= self.y + self.h


@dataclass(frozen=True)
class Layout:
  bar: Box
  toggle: Box
  track_hit: Box
  value: Box
  chip: Box
  chip_hit: Box
  x0: float          # track ends (pixels): -MAX_OFFSET_CM at x0, +MAX_OFFSET_CM at x1
  x1: float
  track_y: float
  default_btn: Box   # 设为默认 (shown only while a co-drive offset can be kept), below the bar
  default_hit: Box


def layout(rx: float, ry: float, rw: float, rh: float) -> Layout | None:
  """The bar centred at the top of the onroad rect, kept clear of the data panel; None if there is no room."""
  w = min(BAR_W, rw - 2 * PANEL_RESERVE)
  inner = w - TOGGLE_W - VALUE_W - CHIP_W - 2 * END_LABEL_W - 6 * GAP
  if inner < 240 or rh < BAR_H + 2 * BAR_TOP:
    return None
  x = rx + rw / 2 - w / 2
  y = ry + BAR_TOP
  bar = Box(x, y, w, BAR_H)
  toggle = Box(x, y, TOGGLE_W + GAP, BAR_H)
  x0 = x + TOGGLE_W + 2 * GAP + END_LABEL_W
  x1 = x0 + inner
  track_hit = Box(x0 - END_LABEL_W, y, inner + 2 * END_LABEL_W, BAR_H)
  value = Box(x1 + END_LABEL_W + GAP, y, VALUE_W, BAR_H)
  cx = value.x + VALUE_W + GAP
  chip = Box(cx, y + (BAR_H - CHIP_H) / 2, CHIP_W, CHIP_H)
  chip_hit = Box(cx - GAP / 2, y, CHIP_W + GAP, BAR_H)
  default_btn = Box(value.x, y + BAR_H + DEFAULT_BTN_GAP, VALUE_W, DEFAULT_BTN_H)
  default_hit = Box(value.x - GAP / 2, y + BAR_H + DEFAULT_BTN_GAP / 2, VALUE_W + GAP, DEFAULT_BTN_H + DEFAULT_BTN_GAP)
  return Layout(bar, toggle, track_hit, value, chip, chip_hit, x0, x1, y + BAR_H / 2, default_btn, default_hit)


def x_to_cm(x: float, x0: float, x1: float) -> int:
  """Pixel on the track -> whole cm, clamped to +-MAX_OFFSET_CM, snapping to 0 within MAGNET_CM."""
  frac = 0.0 if x1 <= x0 else (x - x0) / (x1 - x0)
  frac = min(1.0, max(0.0, frac))
  cm = int(round((2.0 * frac - 1.0) * LO.MAX_OFFSET_CM))
  return 0 if abs(cm) <= MAGNET_CM else cm


def cm_to_x(cm: float, x0: float, x1: float) -> float:
  cm = min(float(LO.MAX_OFFSET_CM), max(-float(LO.MAX_OFFSET_CM), cm))
  return x0 + (cm + LO.MAX_OFFSET_CM) / (2.0 * LO.MAX_OFFSET_CM) * (x1 - x0)


def describe_offset(cm: int) -> str:
  if cm == 0:
    return TEXT_CENTRE
  return f"偏右 {cm}cm" if cm > 0 else f"偏左 {-cm}cm"


def describe_codrive(cm: float) -> str | None:
  """'共驾 偏左 12cm' for a held co-drive offset (cm, + = right); None when it rounds to 0 cm."""
  c = int(round(cm))
  return None if c == 0 else f"{TEXT_CODRIVE} {describe_offset(c)}"


def ring_lit(st: LO.Status | None) -> bool:
  """The thumb's ring is teal only while the trim is actually trimming (not merely switched on / engaged)."""
  return st is not None and st.on and st.active


def hold_fraction(st: LO.Status | None) -> float:
  """Share of the co-drive hold still to go (the ring around the marker); 0 outside the hold."""
  if st is None or st.phase != "hold":
    return 0.0
  return min(1.0, max(0.0, st.hold_left / LO.CODRIVE_HOLD_S))


def marker_is_codrive(st: LO.Status | None) -> bool:
  """The marker is amber while a co-drive offset is part of the target (otherwise it shows the automatic step)."""
  return st is not None and abs(st.codrive) >= 0.005


def codrive_band(st: LO.Status | None, knob_cm: float | None) -> tuple[float, float] | None:
  """The amber band of a live co-drive, (from, to) in cm on the track: from where the target would be without co-drive
  (target - co-drive, lane_offset.codrive_effective: the setting plus the automatic step, as walked) to the knob, i.e.
  what the push added. Not from the setting: with the automatic step on, or while the target walks, the setting is not
  that point (自动 +10 cm and a 10 cm push back left: the knob sits on the setting, the band is 10 cm long)."""
  if st is None or knob_cm is None:
    return None
  return knob_cm - st.codrive * 100.0, knob_cm


class Marker:
  """Where the hollow marker sits (cm on the track): the trim's target, gliding between status updates. None = hidden
  (no fresh status, or the trim is not trimming)."""

  def __init__(self):
    self.cm: float | None = None
    self._t = 0.0

  def update(self, st: LO.Status | None, now: float) -> float | None:
    if st is None or not st.active or st.target is None:
      self.cm = None
      return None
    goal = st.target * 100.0
    if self.cm is None:
      self.cm = goal
    else:
      dt = min(max(now - self._t, 0.0), 0.5)
      self.cm += (goal - self.cm) * (1.0 - math.exp(-dt / MARKER_TAU))
    self._t = now
    return self.cm


class DefaultButton:
  """设为默认. offer() = the settings a press would write now (None = no button); press() = (claimed, settings)."""

  def __init__(self):
    self._block_until = 0.0

  def offer(self, st: LO.Status | None, s: LO.Settings, now: float, dragging: bool = False) -> LO.Settings | None:
    if st is None or dragging or now < self._block_until or not (s.on and st.on):
      return None
    if abs(st.setting - s.offset) > 0.005:   # controlsd is not on this file's setting yet: nothing to combine
      return None
    return LO.default_from_codrive(s, st.codrive)

  def press(self, lay: Layout | None, x: float, y: float, offer: LO.Settings | None, now: float) -> tuple[bool, LO.Settings | None]:
    """`offer` = what the button showed this frame; a press on it is claimed and writes that."""
    if offer is None or lay is None or not lay.default_hit.contains(x, y):
      return False, None
    self._block_until = now + DEFAULT_BLOCK_S
    return True, offer


@dataclass(frozen=True)
class CodriveView:
  """What the bar shows of co-drive this frame (see the top of the file). big / small: the value box's two lines
  (big None = the setting, as without co-drive; small None = one line only)."""
  mode: str = "none"        # none | live | push | paused | held
  big: str | None = None
  small: str | None = None
  big_amber: bool = False
  small_amber: bool = True
  knob: bool = False        # the target drawn as the thumb-size amber knob, the track lit amber over codrive_band
  ring: float = 0.0         # the push ring, 0..1 (0 = none)


NO_CODRIVE = CodriveView()


class CodriveDisplay:
  """update(status, now) once per frame -> CodriveView. Keeps the only state the status does not carry: how long the
  current push has been seen (and of that, while the trim was active: the push ring, close to CoDrive.pushed_s), and
  the "paused" hint's linger."""

  def __init__(self):
    self._push_t0: float | None = None
    self._push_active_s = 0.0
    self._t: float | None = None
    self._hint_until = -1e9
    self._hint_slow = False

  def update(self, st: LO.Status | None, now: float) -> CodriveView:
    dt = 0.0 if self._t is None else min(max(now - self._t, 0.0), 0.5)
    self._t = now
    if st is None:
      self._push_t0, self._push_active_s, self._hint_until = None, 0.0, -1e9
      return NO_CODRIVE
    if st.phase == "push":
      if self._push_t0 is None:
        self._push_t0, self._push_active_s = now, 0.0
      elif st.active:
        self._push_active_s += dt
      if st.active:
        self._hint_until = -1e9    # the trim can follow this push now: no "paused" left over from earlier in it
      elif now - self._push_t0 >= PUSH_HINT_S:
        self._hint_until, self._hint_slow = now + HINT_LINGER_S, st.state == "slow"
    else:
      self._push_t0, self._push_active_s = None, 0.0
    ring = min(PUSH_RING_MAX, self._push_active_s / LO.CODRIVE_PUSH_S) if st.phase == "push" and st.active else 0.0

    if st.active and st.target is not None and (marker_is_codrive(st) or st.phase in ("follow", "capped")):
      if st.phase in ("follow", "capped"):
        small = TEXT_CODRIVE_ON
      elif st.phase == "hold":
        small = f"{TEXT_CODRIVE} {math.ceil(st.hold_left)}s"
      else:
        small = TEXT_CODRIVE
      return CodriveView("live", describe_offset(int(round(st.target * 100.0))), small, big_amber=True, knob=True, ring=ring)
    if st.phase == "push" and st.active:
      return CodriveView("push", None, TEXT_CODRIVE_HOLD_ON, ring=ring)
    if now < self._hint_until:
      return CodriveView("paused", TEXT_CODRIVE_PAUSED, TEXT_CODRIVE_SLOW if self._hint_slow else None, big_amber=True,
                         small_amber=False)
    held = describe_codrive(st.codrive * 100.0)
    if held:
      return CodriveView("held", None, held)
    return NO_CODRIVE


class SliderInput:
  """Touch state of the bar. Methods return the settings to write, or None."""

  def __init__(self):
    self.drag_cm: int | None = None   # preview while a finger is on the track
    self._last_t = 0.0

  @property
  def dragging(self) -> bool:
    return self.drag_cm is not None

  def press(self, lay: Layout | None, x: float, y: float, s: LO.Settings, now: float) -> tuple[bool, LO.Settings | None]:
    """(claimed, settings to write). Claimed = the press was on the bar."""
    if lay is None or not lay.bar.contains(x, y):
      return False, None
    if lay.chip_hit.contains(x, y):
      return True, LO.Settings(s.on, s.offset, not s.auto, s.mount)
    if lay.track_hit.contains(x, y):
      self.drag_cm = x_to_cm(x, lay.x0, lay.x1)
      self._last_t = now
      return True, None
    if lay.toggle.contains(x, y):
      return True, LO.Settings(not s.on, s.offset, s.auto, s.mount)
    return True, None

  def move(self, lay: Layout | None, x: float, now: float) -> None:
    """A finger-down event while sliding (anywhere on screen: the track keeps following x)."""
    if self.drag_cm is None or lay is None:
      return
    self.drag_cm = x_to_cm(x, lay.x0, lay.x1)
    self._last_t = now

  def release(self, s: LO.Settings) -> LO.Settings | None:
    """Finger lifted: write the last value seen while it was down, and switch the trim on."""
    if self.drag_cm is None:
      return None
    cm, self.drag_cm = self.drag_cm, None
    return LO.Settings(True, cm / 100.0, s.auto, s.mount)

  def tick(self, s: LO.Settings, now: float, visible: bool) -> LO.Settings | None:
    """Once per frame: the bar hidden (alert) cancels a slide; a slide without events for DRAG_STALE_S ends as a lift."""
    if self.drag_cm is None:
      return None
    if not visible:
      self.drag_cm = None
      return None
    if now - self._last_t > DRAG_STALE_S:
      return self.release(s)
    return None
