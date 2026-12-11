#!/usr/bin/env python3
import time

import numpy as np

import openpilot.cereal.messaging as messaging
from opendbc.car.interfaces import ACCEL_MIN, ACCEL_MAX
from openpilot.common.constants import CV
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.realtime import DT_MDL
from openpilot.selfdrive.modeld.constants import ModelConstants
from openpilot.selfdrive.controls.lib.accel_boost import AccelBoost
from openpilot.selfdrive.controls.lib.curve_speed import CurveSpeed
from openpilot.selfdrive.controls.lib.e2e_gate import E2EGate
from openpilot.selfdrive.controls.lib.long_switch import LongSwitch
from openpilot.selfdrive.controls.lib.songplus_follow import FollowLevel, FollowProfile, profile as follow_profile
from openpilot.selfdrive.controls.lib.longcontrol import LongCtrlState
from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import LongitudinalMpc, LongitudinalPlanSource
from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import T_IDXS as T_IDXS_MPC
from openpilot.selfdrive.controls.lib.drive_helpers import CONTROL_N, get_accel_from_plan, should_stop
from openpilot.selfdrive.car.cruise import V_CRUISE_MAX, V_CRUISE_UNSET
from openpilot.common.swaglog import cloudlog

J_CRUISE_VALS = [1.6, 1.2, 0.8, 0.6]
J_CRUISE_BP = [0., 10.0, 25., 40.]
A_CRUISE_MIN = -0.5
A_FORCE_DECEL_MIN = -1.2  # unresponsive driver, soft disable
CONTROL_N_T_IDX = ModelConstants.T_IDXS[:CONTROL_N]


def get_cruise_accel(v_cruise, v_ego, a_cruise_prev, a_target_prev, dt, a_min=A_CRUISE_MIN):
  target_accel = np.clip(v_cruise - v_ego, a_min, ACCEL_MAX)
  j_cruise = np.interp(v_ego, J_CRUISE_BP, J_CRUISE_VALS)
  target_accel = float(np.clip(target_accel, min(a_cruise_prev, a_target_prev) - j_cruise * dt, a_cruise_prev + j_cruise * dt))

  return target_accel


class LongitudinalPlanner:
  def __init__(self, CP, init_v=0.0, init_a=0.0, dt=DT_MDL):
    self.CP = CP
    self.mpc = LongitudinalMpc(dt=dt)
    self.fcw = False
    self.dt = dt
    self.accel_boost = AccelBoost()
    self.curve_speed = CurveSpeed(dt)
    # BYD Song PLUS: the model's own acceleration only before a big curve or a planned stop (e2e_gate.py).
    # When the gate is closed the e2e candidate is dropped whole, CurveSpeed's offset included.
    self.e2e_gate = E2EGate(dt) if CP.carFingerprint == "BYD_SONG_PLUS_DMI_23" else None
    # ... unless the screen switch is on its 自动速度 position (Autospeed, long_switch.py): then the
    # model's own acceleration always takes part in the minimum, as upstream has it. Read here, by the planner itself.
    self.autospeed_switch: LongSwitch | None = None
    self.autospeed: bool | None = None   # None until the first step has logged the position
    if self.e2e_gate is not None and CP.openpilotLongitudinalControl:
      try:
        self.autospeed_switch = LongSwitch()
      except Exception:
        cloudlog.exception("songplus autospeed: no screen switch, the e2e gate stays on")
    # ... and the following distance comes from the stock distance setting, one of four levels (songplus_follow.py).
    # Without a level the personality decides, as upstream has it.
    self.follow: FollowLevel | None = None
    self.follow_level: int | None = None   # the level the last step applied (None: the personality's)
    self.follow_logged = False             # the first step logs what it applies, later steps every change
    if self.e2e_gate is not None and CP.openpilotLongitudinalControl:
      try:
        self.follow = FollowLevel()
      except Exception:
        cloudlog.exception("songplus follow level: no level file reader, the personality decides")

    self.v_desired_filter = FirstOrderFilter(init_v, 2.0, self.dt)
    self.a_cruise = init_a
    self.output_a_target = init_a
    self.output_should_stop = False

    self.v_desired_trajectory = np.zeros(CONTROL_N)
    self.a_desired_trajectory = np.zeros(CONTROL_N)
    self.j_desired_trajectory = np.zeros(CONTROL_N)

  def _autospeed_on(self) -> bool:
    """The screen switch's 自动速度 position: on and autospeed. False on any car without it, and for the rest of the
    drive after any failure to read it (the gate then works as before): this must never stop the planner."""
    on = False
    if self.autospeed_switch is not None:
      try:
        sw = self.autospeed_switch
        sw.update(time.monotonic())
        on = bool(sw.on and sw.autospeed)
      except Exception:
        cloudlog.exception("songplus autospeed: the screen switch failed, the e2e gate stays on for this drive")
        self.autospeed_switch = None
        on = False
      if on != self.autospeed:
        try:
          why = self.autospeed_switch.why if self.autospeed_switch is not None else "failed"
          cloudlog.event("songplus autospeed", on=on, why=why)
        except Exception:
          pass
    self.autospeed = on
    return on

  def _follow_profile(self) -> FollowProfile | None:
    """The following level's t_follow and jerk factor; None (the personality decides) on any car without the level
    file, while it holds no level 1..4, and for the rest of the drive after any failure to read it: this must never
    stop the planner."""
    level = None
    if self.follow is not None:
      try:
        level = self.follow.update(time.monotonic())
      except Exception:
        cloudlog.exception("songplus follow level: reading the level failed, the personality decides for this drive")
        self.follow = None
        level = None
    prof = follow_profile(level)
    if prof is None:
      level = None
    if self.follow is not None and (not self.follow_logged or level != self.follow_level):
      self.follow_logged = True
      try:
        cloudlog.event("songplus follow level applied", level=level,
                       t_follow=None if prof is None else prof.t_follow, jerk_factor=None if prof is None else prof.jerk_factor)
      except Exception:
        pass
    self.follow_level = level
    return prof

  def update(self, sm):
    v_ego = sm['carState'].vEgo
    personality = sm['selfdriveState'].personality
    v_cruise_kph = min(sm['carState'].vCruise, V_CRUISE_MAX)
    v_cruise = v_cruise_kph * CV.KPH_TO_MS
    a_cruise_min = A_CRUISE_MIN
    if sm['controlsState'].forceDecel:
      v_cruise = 0.0
      a_cruise_min = A_FORCE_DECEL_MIN

    long_control_off = sm['controlsState'].longControlState == LongCtrlState.off

    # Reset current state when not engaged, or user is controlling the speed
    reset_state = long_control_off if self.CP.openpilotLongitudinalControl else not sm['selfdriveState'].enabled
    # PCM cruise speed may be updated a few cycles later, check if initialized
    v_cruise_initialized = sm['carState'].vCruise != V_CRUISE_UNSET
    reset_state = reset_state or not v_cruise_initialized

    if reset_state:
      self.v_desired_filter.x = v_ego
      self.output_a_target = np.clip(sm['carState'].aEgo, ACCEL_MIN, ACCEL_MAX)
      self.a_cruise = self.output_a_target
      self.accel_boost.reset()
      self.curve_speed.reset()

    # Prevent divergence, smooth in current v_ego
    self.v_desired_filter.x = max(0.0, self.v_desired_filter.update(v_ego))

    # No change cost when user is controlling the speed, or when standstill
    prev_accel_constraint = not (reset_state or sm['carState'].standstill)

    follow = self._follow_profile()
    follow_t = None if follow is None else follow.t_follow
    self.mpc.set_weights(prev_accel_constraint, personality=personality,
                         jerk_factor=None if follow is None else follow.jerk_factor)
    if self.CP.openpilotLongitudinalControl:
      self.mpc.set_cur_state(self.v_desired_filter.x, self.output_a_target)
      self.mpc.update(sm['modelV2'], sm['radarState'], personality=personality, t_follow=follow_t)
    else:
      self.mpc.set_cur_state(v_ego, sm['carState'].aEgo)
      self.mpc.update(None, sm['radarState'], personality=personality, t_follow=follow_t)

    self.v_desired_trajectory = np.interp(CONTROL_N_T_IDX, T_IDXS_MPC, self.mpc.v_solution)
    self.a_desired_trajectory = np.interp(CONTROL_N_T_IDX, T_IDXS_MPC, self.mpc.a_solution)
    self.j_desired_trajectory = np.interp(CONTROL_N_T_IDX, T_IDXS_MPC[:-1], self.mpc.j_solution)

    # TODO counter is only needed because radar is glitchy, remove once radar is gone
    self.fcw = self.mpc.crash_cnt > 2 and not sm['carState'].standstill
    if self.fcw:
      cloudlog.info("FCW triggered")

    # Save starting point for next iteration
    a_prev = self.output_a_target

    action_t =  self.CP.longitudinalActuatorDelay + DT_MDL
    output_a_target_mpc = get_accel_from_plan(self.v_desired_trajectory, self.a_desired_trajectory, CONTROL_N_T_IDX,
                                              action_t=action_t)
    output_should_stop_mpc = should_stop(v_ego, output_a_target_mpc)
    curve_offset = self.curve_speed.update(sm['modelV2'], sm['vehicleParameters'].roll)
    output_a_target_e2e = sm['modelV2'].action.desiredAcceleration + curve_offset
    output_should_stop_e2e = sm['modelV2'].action.shouldStop

    self.a_cruise = get_cruise_accel(v_cruise, self.v_desired_filter.x, self.a_cruise, self.output_a_target, self.dt, a_cruise_min)
    cruise_should_stop = should_stop(v_ego, self.a_cruise)

    output_a_target_e2e = self.accel_boost.update(sm, output_a_target_e2e, curve_offset)

    candidates = [(output_a_target_mpc, self.mpc.source, output_should_stop_mpc),
                  (self.a_cruise, LongitudinalPlanSource.cruise, cruise_should_stop)]
    # the gate is stepped every time, so that its hold is current when 自动速度 is switched off again
    autospeed = self._autospeed_on()
    gate_open = self.e2e_gate is None or self.e2e_gate.update(sm['modelV2'], v_ego)
    if gate_open or autospeed:
      candidates.append((output_a_target_e2e, LongitudinalPlanSource.e2e, output_should_stop_e2e))

    output_a_target, self.mpc.source, _ = min(candidates, key=lambda c: c[0])
    self.output_should_stop = any(should_stop for _, _, should_stop in candidates)
    self.output_a_target = np.clip(output_a_target, ACCEL_MIN, ACCEL_MAX)

    self.v_desired_filter.x = self.v_desired_filter.x + self.dt * (self.output_a_target + a_prev) / 2.0

  def publish(self, sm, pm):
    plan_send = messaging.new_message('longitudinalPlan')

    plan_send.valid = sm.all_checks()

    longitudinalPlan = plan_send.longitudinalPlan
    longitudinalPlan.modelMonoTime = sm.logMonoTime['modelV2']
    longitudinalPlan.processingDelay = (plan_send.logMonoTime - sm.logMonoTime['modelV2']) / 1e9
    longitudinalPlan.solverExecutionTime = self.mpc.solve_time

    longitudinalPlan.speeds = self.v_desired_trajectory.tolist()
    longitudinalPlan.accels = self.a_desired_trajectory.tolist()
    longitudinalPlan.jerks = self.j_desired_trajectory.tolist()

    longitudinalPlan.hasLead = sm['radarState'].leadOne.present or sm['radarState'].leadTwo.present
    longitudinalPlan.longitudinalPlanSource = self.mpc.source
    longitudinalPlan.fcw = self.fcw

    longitudinalPlan.aTarget = float(self.output_a_target)
    longitudinalPlan.shouldStop = bool(self.output_should_stop)
    longitudinalPlan.allowBrake = True

    pm.send('longitudinalPlan', plan_send)
