"""Song PLUS lateral key: the steering wheel's custom key engages lateral control alone.

opendbc's BYD port publishes the custom key's short press as the lkas button (BydFlags.CUSTOM_KEY)
and panda keeps its own rule for the same press (byd.h, the lateral key; BydSafetyFlags.LAT_KEY).
card sets that panda bit only for a launch that asks for it (songplus_lat_key below), so the bit
in CarParams is what turns this on here as well: openpilot and panda cannot disagree about it.

The rule, the same on both sides (the key is an on/off switch for steering, and the pedals are
the driver's alone):
- a press with openpilot not engaged engages it, whatever the stock ACC and the pedals are doing
  ("lateral only"). The usual no-entry conditions still apply (gear, seatbelt, doors, ...),
  except the ACC being unavailable and a pedal being pressed;
- while engaged by the key, neither the ACC being off, nor it engaging or leaving, nor the brake
  ends it (no pcmDisable, wrongCarMode, pedalPressed; panda: brake_keeps_controls); everything
  else does, as before;
- a press while openpilot is engaged ends it, however it was engaged. The stock ACC is left as it
  is: if it was on, it goes on controlling the speed by itself.
While the key engaged openpilot, the speed stays the stock ACC's alone, also in a launch with
openpilot longitudinal (the key and openpilot longitudinal may be on together): controlsd never
sets longActive on a pcmCruise car while the ACC is not engaged, nor while the key engaged openpilot
(KeyEngagement below), and panda never lets ACC_CMD be replaced while the key engaged it
(byd_lat_only). So the key is the driver's "lateral only".
"""
from openpilot.cereal import log
from opendbc.car.structs import car

EventName = log.OnroadEvent.EventName
ButtonType = car.CarState.ButtonEvent.Type

# opendbc/car/byd/values.py BydSafetyFlags, which this file does not import so that it does not
# depend on the BYD port being present
BYD_SAFETY_SONG_PLUS = 1
BYD_SAFETY_LAT_KEY = 16   # bit 4 (bit 3 is BYD_PARAM_LONG_RAISE)


def songplus_lat_key(environ) -> bool:
  """card: may this launch use the lateral key? Only with control allowed at all, and only when the
  launcher asks for it (SONGPLUS_LAT_KEY=1). Nothing stored on the device turns it on."""
  return environ.get("SONGPLUS_ALLOW_CONTROL") == "1" and environ.get("SONGPLUS_LAT_KEY") == "1"


def lat_key_enabled(CP) -> bool:
  return CP.brand == "byd" and not CP.passive and len(CP.safetyConfigs) > 0 and \
         CP.safetyConfigs[0].safetyModel == car.CarParams.SafetyModel.byd and \
         (CP.safetyConfigs[0].safetyParam & (BYD_SAFETY_SONG_PLUS | BYD_SAFETY_LAT_KEY)) == (BYD_SAFETY_SONG_PLUS | BYD_SAFETY_LAT_KEY)


class LatKey:
  def __init__(self, CP):
    self.on = lat_key_enabled(CP)
    self.lat_only = False   # engaged by the key, with the ACC off
    self.pending = False    # asked to engage in this step

  def update(self, events, CS, enabled: bool) -> None:
    """After the car's events and the brake rule, before the state machine. `enabled` is openpilot's
    state from the last step."""
    self.pending = False
    if not self.on:
      return
    if not enabled:
      self.lat_only = False

    if any(be.type == ButtonType.lkas and be.pressed for be in CS.buttonEvents):
      if enabled:
        events.add(EventName.buttonCancel)
        return
      events.add(EventName.buttonEnable)
      self.pending = True

    if self.lat_only or self.pending:
      for name in (EventName.pcmDisable, EventName.wrongCarMode, EventName.pedalPressed):
        events.remove(name)

  def after_state_machine(self, enabled: bool) -> None:
    if self.pending and enabled:
      self.lat_only = True
    self.pending = False


# An engagement within this long of a press of the key is the key's. panda keeps a press's mark
# (byd_lat_only) until openpilot's heartbeat has said "not engaged" a few times, about 2-3 s, so an
# ACC engagement that soon after a press is the key's there as well; and where the two still
# disagree, the safe side is this one: openpilot sends nothing, and the stock ACC drives.
KEY_ENGAGE_WINDOW_S = 3.0
# controlsd may read the carState with the press a step after the selfdriveState that engaged on it
# (the two sockets are read one message each per step); a press this soon after an engagement marks
# it as the key's as well. A press then that was meant to end an ACC engagement ends it anyway.
KEY_ENGAGE_LATE_S = 0.3


class KeyEngagement:
  """controlsd: did the lateral key engage openpilot? Then openpilot does no longitudinal control.

  selfdrived's LatKey knows exactly, but tells no other process: selfdriveState has no field for
  it, and the schema stays upstream's. controlsd reads the same carState and selfdriveState streams,
  in order (SubMaster sockets are not conflated), so it follows panda's own rule (byd.h,
  byd_lat_only): an engagement that starts within KEY_ENGAGE_WINDOW_S of a press of the key is the
  key's (or that sees a press within KEY_ENGAGE_LATE_S after it starts), and it stays the key's until
  openpilot is no longer engaged. Any other engagement is the stock ACC's (pcmEnable).
  """
  def __init__(self, CP):
    self.on = lat_key_enabled(CP)
    self.lat_only = False
    self.press_t: float | None = None
    self.engaged_t = 0.0
    self.enabled_prev = False

  def update(self, CS, enabled: bool, now: float) -> bool:
    """Every controlsd step; `enabled` is selfdriveState.enabled. True: engaged by the key."""
    if not self.on:
      return False
    pressed = any(be.type == ButtonType.lkas and be.pressed for be in CS.buttonEvents)
    if pressed:
      self.press_t = now
    if not enabled:
      self.lat_only = False
    elif not self.enabled_prev:
      self.engaged_t = now
      self.lat_only = self.press_t is not None and (now - self.press_t) <= KEY_ENGAGE_WINDOW_S
    elif pressed and not self.lat_only and (now - self.engaged_t) <= KEY_ENGAGE_LATE_S:
      self.lat_only = True
    self.enabled_prev = enabled
    return self.lat_only
