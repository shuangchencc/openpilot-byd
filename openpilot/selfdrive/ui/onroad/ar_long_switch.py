"""Song PLUS: who controls the speed - the stock ACC or openpilot (纵向 / 自动速度) - bottom left of the AR onroad view.

With openpilot longitudinal the driver can fall back to the stock ACC from the car, and Autospeed (the driving model's
own speed always taking part) is a position of this switch. It is labelled as a choice between the stock ACC and
openpilot, not as on/off. Shown only in a launch with openpilot longitudinal.
The choice goes to the file controlsd and the longitudinal planner read (selfdrive/controls/lib/long_switch.py: "on"
false = the stock ACC controls the speed while openpilot steers; "on" true = openpilot may lower the stock ACC's
request) and is kept until switched again; nothing here touches the car.

  - Touch while openpilot has the speed (either position): back to the stock ACC at once. Holding on changes nothing,
    so a press held in a hurry never hands the speed back to openpilot, nor switches its position.
  - Press held while the stock ACC has it: after HOLD_S openpilot has it again, in the position it had last (a ring
    fills while held, in that position's colour); held on for another HOLD_S, it switches to the other position (a
    second ring, in that position's colour). So: back to the stock ACC, then a longer hold, is how 纵向 and 自动速度 are
    swapped.

What it shows, in three lines:
  stock ACC   控制中 (white: the stock ACC is engaged, carState.cruiseState.enabled) / 待命 (grey)
              原车ACC (white)
              长按切到 openpilot (grey)
  openpilot   控制中 (the position's colour: openpilot controls the speed now, controlsState.longControlState not
              off; and a border in that colour) / 待命 (white: the stock ACC is off or overridden, or the key engaged
              steering only)
              openpilot (the position's colour: teal 纵向, violet 自动速度)
              纵向 / 自动速度 (the position's colour); while a hold that handed the speed to openpilot goes on:
              按住切到 自动速度 / 纵向 (the other position's colour)
In both, the top line also carries the following distance level, " · 1 近 / 2 较近 / 3 舒适 / 4 远" in grey after
the status (FOLLOW_LABELS; four levels, the car's distance setting and openpilot's follow each
other, so the stock ACC and openpilot use the same one). card writes the level to FOLLOW_PATH, {"level": 1..4} - that
file is the interface between the two; this only reads it, at most every FOLLOW_PERIOD_S, and shows nothing while it is
missing, unreadable or not valid. The big middle word and the bottom line (and the top line) take the largest size, up to BIG_MAX / LINE_MAX
(STATUS_SIZE), that leaves MARGIN free on both sides, measured with the font ar_style.draw_text draws them with. The
rings are drawn under the text.
"""
import json
import math
import time

import raylib_nb as rl

from opendbc.car.structs import car
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.controls.lib import long_switch as LS
from openpilot.selfdrive.ui.onroad import ar_style as S
from openpilot.selfdrive.ui.ui_state import ui_state

LongCtrlState = car.CarControl.Actuators.LongControlState

W, H = 220, 150          # the speed bar's height, so the two read as one row
GAP = 28                 # to the speed bar
HOLD_S = 0.8
FLASH_S = 0.3

MARGIN = 12              # free on both sides of the big word and of the bottom line
STATUS_SIZE = 24
BIG_MAX = 40
LINE_MAX = 22
STATUS_TOP = 14          # top of the status line's text box, from the top of the switch
BIG_CENTER = 75          # middle of the big word's text box
LINE_BOTTOM = 134        # bottom of the bottom line's text box (clear of the rounded corners)

TEXT_ACTIVE = "控制中"
TEXT_READY = "待命"
TEXT_STOCK = "原车ACC"
TEXT_OPENPILOT = "openpilot"
TEXT_TO_OPENPILOT = "长按切到 openpilot"
TEXT_LONG = "纵向"
TEXT_AUTOSPEED = "自动速度"
TEXT_SWITCH = "按住切到"
# the following distance level -> what the top line shows after the status; the names are tentative, this is the one
# place to change them
FOLLOW_LABELS = {1: "1 近", 2: "2 较近", 3: "3 舒适", 4: "4 远"}
# every CJK character above; ar_style.HUD_CJK (and the subset font) must hold them all
CJK = "控制中待命原车长按切到纵向自动速度按住近较舒适远"
SEP = " · "              # between the status and the following distance ("·" is in ar_style.HUD_EXTRA)

FOLLOW_PATH = "/data/songplus-follow.json"   # written by card: {"level": n}, n one of FOLLOW_LABELS' (1..4)
FOLLOW_PERIOD_S = 0.5                        # read at most this often
FOLLOW_MAX_BYTES = 256                       # a longer file is not a valid one


def box(rect: rl.Rectangle, bar_w: float, bar_h: float, bar_margin: float) -> tuple[float, float, float, float]:
  """(x, y, w, h): left of the speed bar (ar_hud._draw_bar), on its row."""
  bar_x = rect.x + rect.width / 2 - bar_w / 2
  return bar_x - GAP - W, rect.y + rect.height - bar_h - bar_margin, W, bar_h


def position_name(autospeed: bool) -> str:
  return TEXT_AUTOSPEED if autospeed else TEXT_LONG


def position_color(autospeed: bool) -> "rl.Color":
  # 自动速度 violet, 纵向 teal; an older ar_style without VIOLET draws both teal rather than failing
  return getattr(S, "VIOLET", S.TEAL) if autospeed else S.TEAL


def fit_size(s: str, max_size: float, max_w: float, latin) -> float:
  """The largest size up to max_size (in half pixels) at which ar_style.draw_text draws s at most max_w wide. The width
  is measured with the font draw_text picks (the HUD font for Chinese, else the given Latin font) and is proportional
  to the size. An older ar_style without text_width: max_size."""
  measure = getattr(S, "text_width", None)
  if measure is None:
    return max_size
  w = measure(s, max_size, latin)
  if w <= max_w:
    return max_size
  size = math.floor(2 * max_size * max_w / w) / 2
  while size > 1 and measure(s, size, latin) > max_w:
    size -= 0.5
  return size


def parse_follow(raw: bytes | str) -> int | None:
  """The level in a follow file's content: {"level": n} with n one of FOLLOW_LABELS' (an int, not a bool or a float or
  a string); None for anything else."""
  try:
    d = json.loads(raw)
  except (ValueError, TypeError):
    return None
  n = d.get("level") if isinstance(d, dict) else None
  if isinstance(n, bool) or not isinstance(n, int) or n not in FOLLOW_LABELS:
    return None
  return n


class FollowLevel:
  """The level in FOLLOW_PATH, read at most every FOLLOW_PERIOD_S (the first time at the first update); None while the
  file is missing, unreadable or not valid - a bad read never keeps the last level. Never raises: it is only a label."""
  def __init__(self, path: str | None = None, period: float = FOLLOW_PERIOD_S):
    self.path = path or FOLLOW_PATH
    self.period = period
    self.level: int | None = None
    self._next_read: float | None = None

  def update(self, now: float) -> int | None:
    if self._next_read is None or now >= self._next_read:
      self._next_read = now + self.period
      try:
        with open(self.path, "rb") as f:
          raw = f.read(FOLLOW_MAX_BYTES + 1)
        self.level = parse_follow(raw) if len(raw) <= FOLLOW_MAX_BYTES else None
      except Exception:
        self.level = None
    return self.level


class LongSwitchControl:
  def __init__(self, bar_w: float, bar_h: float, bar_margin: float):
    self._bar = (bar_w, bar_h, bar_margin)
    self._switch = LS.LongSwitch(period=0.5)
    self._box: tuple[float, float, float, float] | None = None
    self._visible = False
    self._hold_t0: float | None = None    # a hold that started while the switch was off
    self._hold_stage = 0                  # 0: filling the first ring, 1: on, filling the second, 2: done
    self._flash_until = 0.0
    self._follow = FollowLevel()          # the following distance level, only shown

  def _contains(self, x: float, y: float) -> bool:
    if self._box is None:
      return False
    bx, by, bw, bh = self._box
    return bx <= x <= bx + bw and by <= y <= by + bh

  def _write(self, on: bool, autospeed: bool) -> None:
    try:
      LS.write_state(on, autospeed, self._switch.path)
      self._switch.on, self._switch.autospeed, self._switch.why = on, autospeed, "screen"
      cloudlog.event("songplus long switch (screen)", on=on, autospeed=autospeed)
    except OSError:
      cloudlog.exception("songplus long switch: could not write")
    self._flash_until = time.monotonic() + FLASH_S

  # ---------------------------------------------------------------- input
  def handle_press(self, pos) -> bool:
    """True if the touch was ours (then the onroad view must not toggle the sidebar)."""
    if not self._visible or not self._contains(pos.x, pos.y):
      return False
    if self._switch.on:
      self._hold_t0 = None
      self._write(False, self._switch.autospeed)    # off at once; the position is kept for the next time
    else:
      self._hold_t0 = time.monotonic()
      self._hold_stage = 0
    return True

  def handle_event(self, ev) -> None:
    """Every touch event of the onroad view: a hold ends when the finger lifts or leaves the switch."""
    if self._hold_t0 is None or ev.slot != 0:
      return
    if ev.left_released or (ev.left_down and not self._contains(ev.pos.x, ev.pos.y)):
      self._hold_t0 = None

  def step_hold(self, now: float) -> None:
    """Advance a hold that started while off: on (last position) after HOLD_S, the other position after 2 * HOLD_S."""
    if self._hold_t0 is None:
      return
    held = now - self._hold_t0
    if self._hold_stage == 0 and held >= HOLD_S:
      self._hold_stage = 1
      self._write(True, self._switch.autospeed)
    if self._hold_stage == 1 and held >= 2 * HOLD_S:
      self._hold_stage = 2
      self._hold_t0 = None
      self._write(True, not self._switch.autospeed)

  # ---------------------------------------------------------------- drawing
  @staticmethod
  def _ring(cx: float, cy: float, h: float, frac: float, color) -> None:
    rl.draw_ring(rl.Vector2(cx, cy), h / 2 - 10, h / 2 - 4, -90, -90 + 360 * frac, 48, color)

  def render(self, rect: rl.Rectangle, fonts) -> None:
    font_bold, font_semi = fonts
    now = time.monotonic()
    self._visible = ui_state.has_longitudinal_control
    if not self._visible:
      self._hold_t0 = None
      return
    self._switch.update(now)
    self.step_hold(now)
    on, autospeed = self._switch.on, self._switch.autospeed

    self._box = box(rect, *self._bar)
    x, y, w, h = self._box
    sm = ui_state.sm
    color = position_color(autospeed)
    cx = x + w / 2

    S.glass(x, y, w, h, 44, 175)
    if now < self._flash_until:
      S.rounded(x + 6, y + 6, w - 12, h - 12, 38, S.alpha(S.WHITE, 40))
    if on:
      # openpilot has the speed
      active = sm.valid['controlsState'] and sm['controlsState'].longControlState != LongCtrlState.off
      if active:
        S.rounded_lines(x, y, w, h, 44, 3, S.alpha(color, 200))
      status = (TEXT_ACTIVE, color) if active else (TEXT_READY, S.WHITE)
      big = (TEXT_OPENPILOT, color)
      line = (position_name(autospeed), color)
      if self._hold_t0 is not None and self._hold_stage == 1:
        # turned on by this hold; held on, it switches to the other position
        frac = min(1.0, (now - self._hold_t0 - HOLD_S) / HOLD_S)
        other = not autospeed
        self._ring(cx, y + h / 2, h, frac, position_color(other))
        line = (TEXT_SWITCH + position_name(other), position_color(other))
    else:
      # the stock ACC has the speed; no border, so that openpilot taking it stands out
      stock_active = sm.valid.get('carState', False) and sm['carState'].cruiseState.enabled
      status = (TEXT_ACTIVE, S.WHITE) if stock_active else (TEXT_READY, S.GREY)
      big = (TEXT_STOCK, S.WHITE)
      line = (TEXT_TO_OPENPILOT, S.GREY)
      if self._hold_t0 is not None:
        # in the colour of the position this hold hands the speed to
        self._ring(cx, y + h / 2, h, min(1.0, (now - self._hold_t0) / HOLD_S), color)

    scale = getattr(S, "FONT_SCALE", 1.0)   # draw_text's sizes are scaled by it; the boxes below are in pixels
    label = FOLLOW_LABELS.get(self._follow.update(now))
    measure = getattr(S, "text_width", None)
    if label is None or measure is None:
      S.draw_text(status[0], cx, y + STATUS_TOP, STATUS_SIZE, status[1], font_semi, anchor="c")
    else:
      # "控制中 · 2 较近": the status in its colour, then the following distance in grey (never a position's colour),
      # the two centred together
      tail = SEP + label
      size = fit_size(status[0] + tail, STATUS_SIZE, w - 2 * MARGIN, font_semi)
      left = cx - measure(status[0] + tail, size, font_semi) / 2
      left += S.draw_text(status[0], left, y + STATUS_TOP, size, status[1], font_semi)
      S.draw_text(tail, left, y + STATUS_TOP, size, S.GREY, font_semi)
    size = fit_size(big[0], BIG_MAX, w - 2 * MARGIN, font_bold)
    S.draw_text(big[0], cx, y + BIG_CENTER - size * scale / 2, size, big[1], font_bold, anchor="c")
    size = fit_size(line[0], LINE_MAX, w - 2 * MARGIN, font_semi)
    S.draw_text(line[0], cx, y + LINE_BOTTOM - size * scale, size, line[1], font_semi, anchor="c")
