#!/usr/bin/env python3
import math
import os
import time
from numbers import Number

from openpilot.cereal import log
from opendbc.car.structs import car
import openpilot.cereal.messaging as messaging
from openpilot.common.constants import CV
from openpilot.common.params import Params
from openpilot.common.realtime import config_realtime_process, DT_CTRL, Priority, Ratekeeper
from openpilot.common.swaglog import cloudlog

from opendbc.car.car_helpers import interfaces
from opendbc.car.vehicle_model import VehicleModel
from openpilot.selfdrive.controls.lib.drive_helpers import clip_curvature
from openpilot.selfdrive.controls.lib import lane_offset as lane_offset_lib
from openpilot.selfdrive.controls.lib.lane_offset import LaneOffsetTrim
from openpilot.selfdrive.controls.lib.long_switch import LongSwitch
from openpilot.selfdrive.selfdrived.lat_key import KeyEngagement
from openpilot.selfdrive.controls.lib.latcontrol import LatControl
from openpilot.selfdrive.controls.lib.latcontrol_pid import LatControlPID
from openpilot.selfdrive.controls.lib.latcontrol_angle import LatControlAngle, STEER_ANGLE_SATURATION_THRESHOLD
from openpilot.selfdrive.controls.lib.latcontrol_curvature import LatControlCurvature
from openpilot.selfdrive.controls.lib.latcontrol_torque import LatControlTorque
from openpilot.selfdrive.controls.lib.longcontrol import LongControl
from openpilot.selfdrive.modeld.modeld import LAT_SMOOTH_SECONDS
from openpilot.selfdrive.locationd.helpers import PoseCalibrator, Pose

State = log.SelfdriveState.OpenpilotState
LaneChangeState = log.LaneChangeState
LaneChangeDirection = log.LaneChangeDirection

ACTUATOR_FIELDS = tuple(car.CarControl.Actuators.schema.fields.keys())

# Song PLUS lane position status for the onroad UI. Looked up, not imported by name: an older
# lane_offset.py without it must never stop controlsd (the trim then drops itself on its first update, as any failure)
LANE_OFFSET_STATUS = getattr(lane_offset_lib, "STATUS_SERVICE", None)
LANE_OFFSET_STATUS_PERIOD = getattr(lane_offset_lib, "STATUS_PERIOD", 0.2)


def songplus_force_decel(dm_force_decel: bool, soft_disabling: bool, dm_off: bool) -> bool:
  """controlsState.forceDecel (the planner then aims for 0 km/h): a soft disable always; the driver monitor's
  "driver unresponsive" slow-down (driverMonitoringState.noResponseForceDecel) only while driver monitoring is on.
  Song PLUS: with monitoring off (launcher token dm-off, SONGPLUS_DM_OFF=1) selfdrived shows none of its alerts, and
  this device has no cabin camera, so the monitor only counts steering torque / gas: 30 s without either slowed the car
  with no warning at all."""
  return bool((dm_force_decel and not dm_off) or soft_disabling)


class Controls:
  def __init__(self) -> None:
    self.params = Params()
    cloudlog.info("controlsd is waiting for CarParams")
    self.CP = messaging.log_from_bytes(self.params.get("CarParams", block=True), car.CarParams)
    cloudlog.info("controlsd got CarParams")

    self.CI = interfaces[self.CP.carFingerprint](self.CP)

    self.sm = messaging.SubMaster(['lateralDelay', 'vehicleParameters', 'lateralTorqueParameters', 'modelV2', 'selfdriveState',
                                   'extrinsicsCalibration', 'deviceMotion', 'longitudinalPlan', 'lateralManeuverPlan', 'carState', 'carOutput',
                                   'driverMonitoringState', 'onroadEvents', 'driverAssistance'], poll='selfdriveState')
    self.pm = messaging.PubMaster(['carControl', 'controlsState'])

    self.steer_limited_by_safety = False
    self.curvature = 0.0
    self.desired_curvature = 0.0

    self.pose_calibrator = PoseCalibrator()
    self.calibrated_pose: Pose | None = None

    # Song PLUS: hold a chosen spot in the lane (UI setting, off unless /data/songplus-lane-offset.json turns it on),
    # moved by leaning on the wheel (co-drive); its status goes to the onroad UI's slider
    self.lane_offset = LaneOffsetTrim() if self.CP.brand == "byd" else None
    self.lane_offset_status = LANE_OFFSET_STATUS is not None
    self.lane_offset_status_next = 0.0
    self.lane_offset_sock = None   # its own socket, made on first use in publish(): a failure there stops only the status

    # Song PLUS with openpilot longitudinal: no speed control while the lateral key engaged
    # openpilot (as in panda), nor while the screen switch says "steering only" (long_switch.py)
    self.key_engagement = KeyEngagement(self.CP)
    # driver monitoring off for this launch (the same switch selfdrived reads): no monitor slow-down, see songplus_force_decel
    self.dm_off = os.environ.get("SONGPLUS_DM_OFF") == "1"
    if self.dm_off:
      cloudlog.event("songplus dm-off: the driver-unresponsive slow-down is off")
    self.long_switch: LongSwitch | None = None
    self.long_switch_failed = False
    if self.CP.brand == "byd" and self.CP.openpilotLongitudinalControl:
      try:
        self.long_switch = LongSwitch()
      except Exception:
        cloudlog.exception("songplus long switch: cannot read it, steering only for this launch")
        self.long_switch_failed = True

    self.LoC = LongControl(self.CP)
    self.VM = VehicleModel(self.CP)
    self.LaC: LatControl
    if self.CP.steerControlType == car.CarParams.SteerControlType.angle:
      self.LaC = LatControlAngle(self.CP, self.CI, DT_CTRL)
    elif self.CP.steerControlType == car.CarParams.SteerControlType.curvature:
      self.LaC = LatControlCurvature(self.CP, self.CI, DT_CTRL)
    elif self.CP.lateralTuning.which() == 'pid':
      self.LaC = LatControlPID(self.CP, self.CI, DT_CTRL)
    elif self.CP.lateralTuning.which() == 'torque':
      self.LaC = LatControlTorque(self.CP, self.CI, DT_CTRL)

  def update(self):
    self.sm.update(15)
    if self.sm.updated["extrinsicsCalibration"]:
      self.pose_calibrator.feed_extrinsics_calibration(self.sm['extrinsicsCalibration'])
    if self.sm.updated["deviceMotion"]:
      device_motion = Pose.from_device_motion(self.sm['deviceMotion'])
      self.calibrated_pose = self.pose_calibrator.build_calibrated_pose(device_motion)

  def state_control(self):
    CS = self.sm['carState']

    # Update VehicleModel
    lp = self.sm['vehicleParameters']
    x = max(lp.stiffnessFactor, 0.1)
    sr = max(lp.steerRatio, 0.1)
    self.VM.update_params(x, sr)

    steer_angle_without_offset = math.radians(CS.steeringAngleDeg - lp.angleOffsetDeg)
    self.curvature = -self.VM.calc_curvature(steer_angle_without_offset, CS.vEgo, lp.roll)

    # Update Torque Params
    if isinstance(self.LaC, LatControlTorque):
      torque_params = self.sm['lateralTorqueParameters']
      if self.sm.all_checks(['lateralTorqueParameters']) and torque_params.useParams:
        self.LaC.update_torque_parameters(torque_params.latAccelFactorFiltered, torque_params.latAccelOffsetFiltered,
                                           torque_params.frictionCoefficientFiltered)

    long_plan = self.sm['longitudinalPlan']
    model_v2 = self.sm['modelV2']

    CC = car.CarControl.new_message()
    CC.enabled = self.sm['selfdriveState'].enabled

    # Check which actuators can be enabled
    standstill = abs(CS.vEgo) <= max(self.CP.minSteerSpeed, 0.3) or CS.standstill
    CC.latActive = self.sm['selfdriveState'].active and not CS.steerFaultTemporary and not CS.steerFaultPermanent and \
                   (not standstill or self.CP.steerAtStandstill)
    CC.longActive = CC.enabled and not any(e.overrideLongitudinal for e in self.sm['onroadEvents']) and self.CP.openpilotLongitudinalControl
    # With the car's own cruise doing the engaging, openpilot controls speed only while that cruise is
    # engaged. Engaged without it (the Song PLUS lateral key, selfdrived/lat_key.py) is lateral only.
    CC.longActive = CC.longActive and (not self.CP.pcmCruise or CS.cruiseState.enabled)
    # Song PLUS: engaged by the lateral key = steering only (panda refuses ACC_CMD then as well)
    if self.key_engagement.update(CS, CC.enabled, time.monotonic()):
      CC.longActive = False
    if self.CP.openpilotLongitudinalControl and not self._long_switch_on():
      CC.longActive = False

    actuators = CC.actuators
    actuators.longControlState = self.LoC.long_control_state

    # Enable blinkers while lane changing
    if model_v2.meta.laneChangeState != LaneChangeState.off:
      CC.leftBlinker = model_v2.meta.laneChangeDirection == LaneChangeDirection.left
      CC.rightBlinker = model_v2.meta.laneChangeDirection == LaneChangeDirection.right

    if not CC.latActive:
      self.LaC.reset()
    if not CC.longActive:
      self.LoC.reset()

    # accel PID loop
    pid_accel_limits = self.CI.get_pid_accel_limits(self.CP, CS.vEgo, CS.vCruise * CV.KPH_TO_MS)
    actuators.accel = float(self.LoC.update(CC.longActive, CS, long_plan.aTarget, long_plan.shouldStop, pid_accel_limits))

    # Steering PID loop and lateral MPC
    # Reset desired curvature to current to avoid violating the limits on engage
    if self.sm.valid['lateralManeuverPlan']:
      new_desired_curvature = self.sm['lateralManeuverPlan'].desiredCurvature if CC.latActive else self.curvature
    else:
      new_desired_curvature = model_v2.action.desiredCurvature if CC.latActive else self.curvature
      if self.lane_offset is not None:
        try:
          if self.sm.updated['modelV2'] or not CC.latActive:
            self.lane_offset.update(model_v2, CS.vEgo, CC.latActive, CS.steeringPressed, CS.leftBlinker or CS.rightBlinker,
                                    time.monotonic(), torque=CS.steeringTorque)
          if CC.latActive:
            # a small, slow, bounded trim (<= lane_offset.A_MAX, 0.20 m/s^2) on top of the model; clip_curvature's
            # limits still apply
            new_desired_curvature += self.lane_offset.curvature
        except Exception:
          # an extra must never take controlsd down: drop it for the rest of the drive, the model steers alone
          cloudlog.exception("lane offset trim failed, disabled until restart")
          self.lane_offset = None
    self.desired_curvature, curvature_limited = clip_curvature(CS.vEgo, self.desired_curvature, new_desired_curvature, lp.roll)
    lat_delay = self.sm["lateralDelay"].lateralDelay + LAT_SMOOTH_SECONDS

    actuators.curvature = self.desired_curvature
    steer, lateral_output, lac_log = self.LaC.update(CC.latActive, CS, self.VM, lp,
                                                     self.steer_limited_by_safety, self.desired_curvature,
                                                     curvature_limited, lat_delay)
    actuators.torque = float(steer)
    if self.CP.steerControlType == car.CarParams.SteerControlType.curvature:
      actuators.curvature = float(lateral_output)
    else:
      actuators.steeringAngleDeg = float(lateral_output)
    # Ensure no NaNs/Infs
    for p in ACTUATOR_FIELDS:
      attr = getattr(actuators, p)
      if not isinstance(attr, Number):
        continue

      if not math.isfinite(attr):
        cloudlog.error(f"actuators.{p} not finite {actuators.to_dict()}")
        setattr(actuators, p, 0.0)

    return CC, lac_log

  def _long_switch_on(self) -> bool:
    """The screen switch (long_switch.py); True on any car that has none. A failure turns it off for the
    rest of the drive: the stock ACC then drives, and steering goes on."""
    if self.long_switch is None:
      return not self.long_switch_failed
    try:
      on = self.long_switch.update(time.monotonic())
      if self.long_switch.changed:
        self.long_switch.changed = False
        cloudlog.event("songplus long switch", on=on, why=self.long_switch.why)
      return on
    except Exception:
      cloudlog.exception("songplus long switch failed, steering only until restart")
      self.long_switch = None
      self.long_switch_failed = True
      return False

  def publish(self, CC, lac_log):
    CS = self.sm['carState']

    # Orientation and angle rates can be useful for carcontroller
    # Only calibrated (car) frame is relevant for the carcontroller
    CC.currentCurvature = self.curvature
    if self.calibrated_pose is not None:
      CC.orientationNED = self.calibrated_pose.orientation.xyz.tolist()
      CC.angularVelocity = self.calibrated_pose.angular_velocity.xyz.tolist()

    CC.cruiseControl.override = CC.enabled and not CC.longActive and self.CP.openpilotLongitudinalControl
    CC.cruiseControl.cancel = CS.cruiseState.enabled and (not CC.enabled or not self.CP.pcmCruise)
    CC.cruiseControl.resume = CC.enabled and CS.cruiseState.standstill and not self.sm['longitudinalPlan'].shouldStop

    hudControl = CC.hudControl
    hudControl.setSpeed = float(CS.vCruiseCluster * CV.KPH_TO_MS)
    hudControl.speedVisible = CC.enabled
    hudControl.lanesVisible = CC.enabled
    hudControl.leadVisible = self.sm['longitudinalPlan'].hasLead
    hudControl.leadDistanceBars = self.sm['selfdriveState'].personality.raw + 1
    hudControl.visualAlert = self.sm['selfdriveState'].alertHudVisual

    hudControl.rightLaneVisible = True
    hudControl.leftLaneVisible = True
    if self.sm.valid['driverAssistance']:
      hudControl.leftLaneDepart = self.sm['driverAssistance'].leftLaneDeparture
      hudControl.rightLaneDepart = self.sm['driverAssistance'].rightLaneDeparture

    if self.sm['selfdriveState'].active:
      CO = self.sm['carOutput']
      if self.CP.steerControlType == car.CarParams.SteerControlType.angle:
        self.steer_limited_by_safety = abs(CC.actuators.steeringAngleDeg - CO.actuatorsOutput.steeringAngleDeg) > \
                                              STEER_ANGLE_SATURATION_THRESHOLD
      else:
        self.steer_limited_by_safety = abs(CC.actuators.torque - CO.actuatorsOutput.torque) > 1e-2

    # TODO: both controlsState and carControl valids should be set by
    #       sm.all_checks(), but this creates a circular dependency

    # controlsState
    dat = messaging.new_message('controlsState')
    dat.valid = CS.canValid
    cs = dat.controlsState

    cs.curvature = self.curvature
    cs.longitudinalPlanMonoTime = self.sm.logMonoTime['longitudinalPlan']
    cs.lateralPlanMonoTime = self.sm.logMonoTime['modelV2']
    cs.desiredCurvature = self.desired_curvature
    cs.longControlState = self.LoC.long_control_state
    cs.upAccelCmd = float(self.LoC.pid.p)
    cs.uiAccelCmd = float(self.LoC.pid.i)
    cs.ufAccelCmd = float(self.LoC.pid.f)
    cs.forceDecel = songplus_force_decel(self.sm['driverMonitoringState'].noResponseForceDecel,
                                         self.sm['selfdriveState'].state == State.softDisabling, self.dm_off)

    # trigger the car's stock driver monitoring escalation
    CC.driverMonitoringEscalation = cs.forceDecel

    lat_tuning = self.CP.lateralTuning.which()
    if self.CP.steerControlType == car.CarParams.SteerControlType.angle:
      cs.lateralControlState.angleState = lac_log
    elif self.CP.steerControlType == car.CarParams.SteerControlType.curvature:
      cs.lateralControlState.curvatureState = lac_log
    elif lat_tuning == 'pid':
      cs.lateralControlState.pidState = lac_log
    elif lat_tuning == 'torque':
      cs.lateralControlState.torqueState = lac_log

    self.pm.send('controlsState', dat)

    # carControl
    cc_send = messaging.new_message('carControl')
    cc_send.valid = CS.canValid
    cc_send.carControl = CC
    self.pm.send('carControl', cc_send)

    # Song PLUS lane position status for the onroad UI (lane_offset.StatusReader): JSON on a registered raw-data service,
    # so no cereal schema change (and it is logged)
    if self.lane_offset is not None and self.lane_offset_status:
      now = time.monotonic()
      if now >= self.lane_offset_status_next:
        self.lane_offset_status_next = now + LANE_OFFSET_STATUS_PERIOD
        try:
          if self.lane_offset_sock is None:
            self.lane_offset_sock = messaging.pub_sock(LANE_OFFSET_STATUS)
          msg = messaging.new_message(None, valid=True)
          setattr(msg, LANE_OFFSET_STATUS, self.lane_offset.status_json(now).encode())
          self.lane_offset_sock.send(msg.to_bytes())
        except Exception:
          # only the screen loses the marker (the UI hides it once the status stops); the trim itself goes on
          cloudlog.exception("lane offset status failed, not sent until restart")
          self.lane_offset_status = False

  def run(self):
    rk = Ratekeeper(100, print_delay_threshold=None)
    while True:
      self.update()
      CC, lac_log = self.state_control()
      self.publish(CC, lac_log)
      rk.monitor_time()


def main():
  config_realtime_process(4, Priority.CTRL_HIGH)
  controls = Controls()
  controls.run()


if __name__ == "__main__":
  main()
