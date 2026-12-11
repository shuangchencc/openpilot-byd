"""Song PLUS: the following distance level as a tall bar on the left of the AR onroad view.

With openpilot longitudinal on, a vertical bar on the left of the screen shows the following distance level by its
length. Before it, the level was only the grey " · 1 近" at 24 px in the top line of the 纵向 switch
(ar_long_switch.py), which stays as it is but is too small to read while driving.

  - Shown while openpilot has the speed (the 纵向 switch on, in either position: 纵向 or 自动速度) in a launch with
    openpilot longitudinal, and the level file is valid. Hidden with the stock ACC (it does not use openpilot's follow
    distance), during a critical alert, and while the file is missing, unreadable or not valid - never an old value.
  - Four segments stacked bottom up, as many lit as the level: 1 近 the shortest bar ... 4 远 the full one, so the bar's
    length is the gap. Over it the level as a big digit and its name (ar_long_switch.FOLLOW_LABELS).
  - In the position's colour (teal 纵向, violet 自动速度) while openpilot controls the speed (控制中, the 纵向 switch's
    rule: controlsState.longControlState not off), white while it stands by (待命).
  - A level change outlines the panel for FLASH_S.
Reads ar_long_switch.FollowLevel (card's /data/songplus-follow.json) and long_switch.LongSwitch (/data/songplus-long.json),
each at most every 0.5 s, the same files the 纵向 switch reads; nothing here writes anything or takes a touch.
Left edge as the feedback button, below its touch area; the left blind-spot badge moves right of the bar while the bar
is shown (ar_hud.py). Only characters already in the HUD font are drawn (digits and FOLLOW_LABELS' names).
"""
import time

import raylib_nb as rl

from opendbc.car.structs import car
from openpilot.selfdrive.controls.lib import long_switch as LS
from openpilot.selfdrive.ui.onroad import ar_long_switch as ALS
from openpilot.selfdrive.ui.onroad import ar_style as S
from openpilot.selfdrive.ui.ui_state import ui_state

LongCtrlState = car.CarControl.Actuators.LongControlState

PANEL_X = 36            # from the left of the onroad rect, as the feedback button
PANEL_TOP = 196         # below the feedback button and its touch area (24 + 112 + 20 = 156)
PANEL_W = 104
PANEL_PAD_BOTTOM = 18
DIGIT_TOP, DIGIT_SIZE = 8, 64
LABEL_TOP, LABEL_SIZE = 88, 30
SEG_TOP = 136           # first (top) segment, from the panel's top
SEG_N = 4
SEG_W, SEG_H, SEG_GAP = 56, 96, 12
PANEL_H = SEG_TOP + SEG_N * SEG_H + (SEG_N - 1) * SEG_GAP + PANEL_PAD_BOTTOM
SEG_ROUNDNESS = 2 * 12 / SEG_W   # 12 px corners (raylib: roundness = 2 r / the shorter side)
SEG_CORNER_POINTS = 6
BADGE_GAP = 24          # the left blind-spot badge sits this far right of the panel while it is shown
FLASH_S = 1.2


def panel_box(rx: float, ry: float) -> tuple[float, float, float, float]:
  """x, y, w, h of the panel in the onroad rect whose top left is (rx, ry)."""
  return rx + PANEL_X, ry + PANEL_TOP, PANEL_W, PANEL_H


def segment_boxes(rx: float, ry: float) -> list[tuple[float, float, float, float]]:
  """The SEG_N segments' x, y, w, h, the BOTTOM one first: level n lights the first n."""
  x, y, w, _ = panel_box(rx, ry)
  sx = x + (w - SEG_W) / 2
  tops = [y + SEG_TOP + i * (SEG_H + SEG_GAP) for i in range(SEG_N)]
  return [(sx, t, SEG_W, SEG_H) for t in reversed(tops)]


def label_parts(level: int) -> tuple[str, str]:
  """("3", "舒适") from FOLLOW_LABELS' "3 舒适"."""
  digit, _, name = ALS.FOLLOW_LABELS[level].partition(" ")
  return digit, name


def visible(has_long: bool, switch_on: bool, level: int | None, mode: S.Mode) -> bool:
  return has_long and switch_on and level in ALS.FOLLOW_LABELS and mode != S.Mode.ALERT


class FollowBar:
  def __init__(self, follow: ALS.FollowLevel | None = None, switch: LS.LongSwitch | None = None):
    self._follow = follow or ALS.FollowLevel()
    self._switch = switch or LS.LongSwitch(period=LS.PERIOD_S)
    self.shown = False                 # drawn this frame (ar_hud moves the left blind-spot badge aside)
    self._level: int | None = None     # the last level shown, for the change flash
    self._flash_until = 0.0

  def right_edge(self, rect: rl.Rectangle) -> float:
    x, _, w, _ = panel_box(rect.x, rect.y)
    return x + w

  def render(self, rect: rl.Rectangle, mode: S.Mode, fonts) -> None:
    font_bold, font_semi = fonts
    now = time.monotonic()
    self.shown = False
    has_long = ui_state.has_longitudinal_control
    level = self._follow.update(now) if has_long else None
    on = self._switch.update(now) if has_long else False
    if not visible(has_long, on, level, mode):
      self._level = None
      return
    if self._level is not None and level != self._level:
      self._flash_until = now + FLASH_S
    self._level = level
    self.shown = True

    sm = ui_state.sm
    active = sm.valid['controlsState'] and sm['controlsState'].longControlState != LongCtrlState.off
    colour = ALS.position_color(self._switch.autospeed) if active else S.WHITE
    x, y, w, h = panel_box(rect.x, rect.y)
    S.glass(x, y, w, h, 32, 175)
    if active:
      S.rounded_lines(x, y, w, h, 32, 3, S.alpha(colour, 200))
    if now < self._flash_until:
      S.rounded_lines(x - 5, y - 5, w + 10, h + 10, 37, 4, S.alpha(S.WHITE, 230))

    # cheap on the CPU renderer (the 0.11.3 UI has ~17 ms of its 50 ms frame left on the device): the text sits on the
    # dark glass, so no shadow pass; the small segments' corners need few points
    digit, name = label_parts(level)
    cx = x + w / 2
    S.draw_text(digit, cx, y + DIGIT_TOP, DIGIT_SIZE, colour, font_bold, anchor="c", shadow=False)
    S.draw_text(name, cx, y + LABEL_TOP, LABEL_SIZE, colour, font_semi, anchor="c", shadow=False)
    for i, (sx, sy, sw, sh) in enumerate(segment_boxes(rect.x, rect.y)):
      rl.draw_rectangle_rounded(rl.Rectangle(sx, sy, sw, sh), SEG_ROUNDNESS, SEG_CORNER_POINTS,
                                S.alpha(colour, 235) if i < level else S.alpha(S.WHITE, 45))
