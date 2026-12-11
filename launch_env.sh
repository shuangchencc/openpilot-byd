#!/usr/bin/env bash

export OMP_NUM_THREADS=1
export MKL_NUM_THREADS=1
export NUMEXPR_NUM_THREADS=1
export OPENBLAS_NUM_THREADS=1
export VECLIB_MAXIMUM_THREADS=1

# Follow whatever AGNOS is installed (/VERSION) instead of upstream's fixed value.
#
# launch_chffrplus.sh (agnos_init), system/updated/updated.py and tools/op.sh (op start / op switch)
# compare this with /VERSION, and on a mismatch they flash AGNOS into the other slot and switch to it.
# On this device (tici, AGNOS 12.4) that must never happen from software: AGNOS 19.9 bricked it once,
# and the other slot holds 13.1, which has no tici device tree. With equal values all three paths do nothing.
#
# This deliberately gives up automatic AGNOS updates. A 0.11.3 userspace on AGNOS 12.4 is not an
# upstream-supported combination.
if [ -z "$AGNOS_VERSION" ]; then
  if [ -r /VERSION ]; then
    export AGNOS_VERSION="$(cat /VERSION)"
  else
    export AGNOS_VERSION="20.8"   # upstream's value, for a PC or a missing /VERSION
  fi
fi

export STAGING_ROOT="/data/safe_staging"
