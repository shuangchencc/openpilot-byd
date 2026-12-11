"""ui.py keeps msgq's SIGUSR2 wake-ups off its threads (Song PLUS), and msgq reads still work without them.

The msgq part only means something on Linux (the device): on macOS msgq sends no signals and polls instead.
Runs in a child process with its own msgq prefix, so the mask and the queues don't touch the test runner.
"""
import os
import re
import subprocess
import sys
import textwrap
import unittest

UI_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ui.py")

CHILD = textwrap.dedent("""
  import os, shutil, signal, sys, threading, time
  prefix = f"uisig{os.getpid()}"
  os.environ["OPENPILOT_PREFIX"] = prefix
  qdir = ("/tmp/msgq_" if sys.platform == "darwin" else "/dev/shm/msgq_") + prefix
  os.makedirs(qdir, exist_ok=True)
  try:
    from openpilot.selfdrive.ui.ui import block_msgq_wakeups
    from openpilot.cereal import messaging
    block_msgq_wakeups()
    out = {"main": signal.SIGUSR2 in signal.pthread_sigmask(signal.SIG_BLOCK, [])}
    ready = threading.Event()

    def reader():
      out["thread"] = signal.SIGUSR2 in signal.pthread_sigmask(signal.SIG_BLOCK, [])
      sock = messaging.sub_sock("rawAudioData", conflate=False, timeout=100)
      ready.set()
      t = time.monotonic()
      out["empty"] = (messaging.recv_one(sock), time.monotonic() - t)
      got, t = None, time.monotonic()
      while got is None and time.monotonic() - t < 2.0:
        got = messaging.recv_one(sock)
      out["got"] = (None if got is None else bytes(got.rawAudioData.data), time.monotonic() - t)

    th = threading.Thread(target=reader)
    th.start()
    pub = messaging.pub_sock("rawAudioData")
    ready.wait(2.0)
    time.sleep(0.25)                 # the reader's first, empty wait is over
    for _ in range(20):              # a reader skips what was sent before its first sync: send until it has one
      msg = messaging.new_message("rawAudioData", valid=True)
      msg.rawAudioData.data = b"\\x01\\x02"
      pub.send(msg.to_bytes())
      time.sleep(0.03)
      if "got" in out:
        break
    th.join(5.0)
    print("RESULT", out["main"], out["thread"], out["empty"][0] is None, round(out["empty"][1], 3),
          out["got"][0], round(out["got"][1], 3), th.is_alive())
  finally:
    shutil.rmtree(qdir, ignore_errors=True)
""")


class TestUiSignals(unittest.TestCase):
  def test_main_blocks_wakeups_on_the_device_before_the_window(self):
    src = open(UI_PY).read()
    main = src[src.index("def main():"):]
    self.assertRegex(main, r"if COMMA_HARDWARE:\n    block_msgq_wakeups\(\)\n")
    self.assertLess(main.index("block_msgq_wakeups()"), main.index("gui_app.init_window("))
    self.assertIn("signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR2})", src)

  def test_mask_is_inherited_and_msgq_reads_still_work(self):
    env = dict(os.environ)
    env.setdefault("RAYLIB_BACKEND", "headless" if sys.platform != "darwin" else "desktop")
    r = subprocess.run([sys.executable, "-c", CHILD], env=env, capture_output=True, text=True, timeout=60)
    line = [ln for ln in r.stdout.splitlines() if ln.startswith("RESULT")]
    self.assertTrue(line, r.stdout[-2000:] + r.stderr[-2000:])
    main, thread, empty_none, empty_s, got, got_s, alive = line[0].split(" ", 1)[1].split(" ", 6)
    self.assertEqual((main, thread), ("True", "True"))             # blocked on the renderer, inherited by its threads
    self.assertEqual(empty_none, "True")                            # nothing sent: the read returns ...
    self.assertLess(float(empty_s), 0.5)                            # ... on its own 100 ms timeout, no hang
    self.assertTrue(re.fullmatch(r"b'\\x01\\x02'", got), got)       # a sent message still arrives
    self.assertLess(float(got_s), 1.5)
    self.assertEqual(alive, "False")


if __name__ == "__main__":
  unittest.main()
