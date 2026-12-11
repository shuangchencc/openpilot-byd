"""Song PLUS: tell the driving model how slowly this car's steering answers small corrections at highway speed.

This model has no action head: modeld reads the lateral command off the model's own plan at
lat_action_t = lateralDelay + 0.075 s (get_curvature_from_plan). lateralDelay comes from lagd, which only learns
from large manoeuvres (>= 80 km/h, blocks with NCC >= 0.95) and settles at about 0.3 s on this car. Small, slow
corrections are what this EPS answers worst: above 80 km/h it sticks and then jumps, so in the 0.1-0.3 Hz band the
wheel lags the sent angle by 0.28-0.37 s (0.09 s at 60-80 km/h), and desiredCurvature -> the car's curvature lags
0.49-0.59 s there. With ~0.3 s of look-ahead the lane-keeping loop has no phase margin left near 0.19 Hz, and on
straight highway the wheel swings left and right with a period of about 5 s, at 80 km/h and above only.

Reading the plan EXTRA_S later restores the look-ahead in that band: +13..18 deg at 80-100 km/h and +16..21 deg
above 100 km/h at 0.15-0.25 Hz on recorded highway drives. This model's plan does not depend on its action_t
input (checked offline), so nothing changes but where the plan is read.
"""
import math

import numpy as np

SONG_PLUS = "BYD_SONG_PLUS_DMI_23"
EXTRA_BP_KPH = (65.0, 85.0, 105.0)   # vEgo, km/h
EXTRA_S = (0.0, 0.15, 0.25)          # added to the lateral delay the model is given; flat outside the breakpoints


def lat_delay_extra(car_fingerprint: str, v_ego: float) -> float:
  """Seconds to add to the model's lateral delay: 0 for other cars, below 65 km/h, or a speed that is not a number."""
  if car_fingerprint != SONG_PLUS or not math.isfinite(v_ego):
    return 0.0
  return float(np.interp(v_ego * 3.6, EXTRA_BP_KPH, EXTRA_S))
