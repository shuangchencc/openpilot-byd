#!/usr/bin/env python3
import os
import signal
import sys
import threading
import time

from openpilot.cereal import messaging
from openpilot.common.hardware import COMMA_HARDWARE
from openpilot.common.realtime import Priority, config_realtime_process
from openpilot.system.ui.lib.application import gui_app
from openpilot.selfdrive.ui.layouts.main import MainLayout
from openpilot.selfdrive.ui.mici.layouts.main import MiciMainLayout
from openpilot.selfdrive.ui.ui_state import ui_state

BIG_UI = gui_app.big_ui()


def set_core_affinity(cores: set[int]):
  # every thread follows the renderer: they take the GIL it needs, and on its core they only run while it waits for vsync.
  # on another core, that core's realtime processes can preempt one holding the GIL, stalling the renderer for a frame
  os.sched_setaffinity(0, cores)
  for thread in threading.enumerate():
    try:
      if thread.native_id is not None:  # None until it's started
        os.sched_setaffinity(thread.native_id, cores)
    except ProcessLookupError:  # it's already gone
      pass


def block_msgq_wakeups():
  """Song PLUS: keep msgq's reader wake-ups off this process's threads.

  msgq sends a SIGUSR2 to every reader thread on every publish (msgq.cc thread_signal), so the renderer, which made
  the ~20 subscribers at import, takes one for each carState, selfdriveState, modelV2, ... message: hundreds a second.
  It never waits on msgq (every read here has timeout 0), so they only interrupt whatever it is in, e.g. the SDE
  rotator's dqbuf wait on AGNOS 12.4, which logs "sde_rotator fail dqbuf r:-512" each time. Blocked, a wake-up stays
  pending instead. Threads started after this inherit the mask; the one that waits on msgq (the feedback recorder's
  audio reader, timeout 100 ms) then wakes on its timeout, and msgq_poll checks its queues after every sleep.
  """
  signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR2})


def main():
  cores = {5, }
  # the threads it starts don't inherit realtime priority, so they can't hold off the renderer
  config_realtime_process(0, Priority.CTRL_HIGH)
  if COMMA_HARDWARE:
    os.sched_setscheduler(0, os.SCHED_FIFO | os.SCHED_RESET_ON_FORK, os.sched_param(Priority.CTRL_HIGH))
    try:
      set_core_affinity(cores)
    except OSError:  # offline in power save, the render loop moves us once it's back
      pass
  # a thread waiting for the GIL takes it from the one holding it after this long
  sys.setswitchinterval(0.001)
  if COMMA_HARDWARE:
    block_msgq_wakeups()

  gui_app.init_window("UI")
  if BIG_UI:
    MainLayout()
  else:
    MiciMainLayout()

  pm = messaging.PubMaster(['uiDebug'])
  for should_render, frame_time, cpu_time in gui_app.render():
    extra_start = time.monotonic()
    ui_state.update()

    if should_render:
      # reaffine after power save offlines our core
      if COMMA_HARDWARE and os.sched_getaffinity(0) != cores:
        try:
          set_core_affinity(cores)
        except OSError:
          pass

      extra_cpu = time.monotonic() - extra_start
      msg = messaging.new_message('uiDebug')
      msg.uiDebug.cpuTimeMillis = (cpu_time + extra_cpu) * 1000
      msg.uiDebug.frameTimeMillis = frame_time * 1000
      pm.send('uiDebug', msg)


if __name__ == "__main__":
  main()
