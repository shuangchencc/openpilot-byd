"""Song PLUS voice feedback: recorder files, pending count, crash repair, auto-stop, button geometry (no raylib, no mic)."""
import json
import os
import shutil
import struct
import tempfile
import threading
import time
import unittest
import wave
from unittest import mock

from openpilot.selfdrive.ui.onroad import feedback_recorder as FR
from openpilot.selfdrive.ui.onroad import lane_offset_slider as SL

W, H = 2160, 1080
CHUNK = struct.pack("<800h", *range(-400, 400))   # 50 ms of 16 kHz int16, like micd's rawAudioData


class FakeSource:
  """Hands out one chunk per read while `live` is set, else nothing (like a subscriber whose publisher stopped)."""

  def __init__(self, live: threading.Event, opened: list):
    self.live = live
    opened.append(self)
    self.closed = False

  def read(self):
    time.sleep(0.01)
    return [CHUNK] if self.live.is_set() else []

  def close(self):
    self.closed = True


def load(path):
  with open(path) as f:
    return json.load(f)


def wait_for(cond, timeout=3.0):
  end = time.monotonic() + timeout
  while time.monotonic() < end:
    if cond():
      return True
    time.sleep(0.01)
  return False


class RecorderCase(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.mkdtemp()
    self.root = os.path.join(self.tmp, "feedback")
    self.realdata = os.path.join(self.tmp, "realdata")
    os.makedirs(os.path.join(self.realdata, "00000042--abcdef0123--7"))
    self.live = threading.Event()
    self.live.set()
    self.opened: list = []

  def tearDown(self):
    shutil.rmtree(self.tmp, ignore_errors=True)

  def rec(self, **kw):
    kw.setdefault("source_factory", lambda: FakeSource(self.live, self.opened))
    return FR.FeedbackRecorder(root=self.root, realdata=self.realdata, **kw)

  def pending(self):
    return sorted(os.listdir(os.path.join(self.root, "pending")))


class TestRecording(RecorderCase):
  def test_tap_record_tap_save(self):
    r = self.rec()
    self.assertEqual(r.pending_count(), 0)
    self.assertTrue(r.toggle({"car": {"v_kph": 42.0}}))
    self.assertTrue(r.recording)
    self.assertTrue(wait_for(lambda: r._bytes >= 5 * len(CHUNK)))
    self.assertEqual(r.pending_count(), 0)                      # in progress: a hidden .partial, not counted
    self.assertEqual(len(self.pending()), 1)
    self.assertTrue(self.pending()[0].startswith(".") and self.pending()[0].endswith(".partial"))

    self.assertFalse(r.toggle({"car": {"v_kph": 40.0}}))
    self.assertTrue(wait_for(lambda: not r.recording))
    self.assertEqual(r.pending_count(), 1)
    (name,) = self.pending()
    self.assertTrue(name.endswith("_00000042--abcdef0123--7"), name)
    self.assertEqual(r.saved, [name])
    self.assertTrue(self.opened[0].closed)

    d = os.path.join(self.root, "pending", name)
    with wave.open(os.path.join(d, "audio.wav")) as w:
      self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, 16000))
      self.assertGreaterEqual(w.getnframes(), 5 * 800)
      self.assertEqual(w.readframes(800), CHUNK)
    meta = load(os.path.join(d, "meta.json"))
    self.assertEqual(meta["stop_reason"], "button")
    self.assertEqual(meta["state_at_start"], {"car": {"v_kph": 42.0}})
    self.assertEqual(meta["state_at_stop"], {"car": {"v_kph": 40.0}})
    self.assertEqual(meta["segment_at_start"], "00000042--abcdef0123--7")
    self.assertGreater(meta["stop_boot_ns"], meta["start_boot_ns"])
    self.assertAlmostEqual(meta["audio_seconds"], w.getnframes() / 16000, places=2)

  def test_count_follows_files_moved_to_done(self):
    clock = [100.0]
    r = self.rec(clock=lambda: clock[0])
    for i in range(3):
      os.makedirs(os.path.join(self.root, "pending", f"2025011{i}-000000_x"))
    clock[0] += FR.COUNT_REFRESH_S
    self.assertEqual(r.pending_count(), 3)
    shutil.move(os.path.join(self.root, "pending", "20250110-000000_x"), os.path.join(self.root, "done"))
    self.assertEqual(r.pending_count(), 3)                      # cached between refreshes
    clock[0] += FR.COUNT_REFRESH_S
    self.assertEqual(r.pending_count(), 2)
    open(os.path.join(self.root, "pending", "notes.txt"), "w").close()   # stray files are not feedback
    clock[0] += FR.COUNT_REFRESH_S
    self.assertEqual(r.pending_count(), 2)

  def test_three_recordings_in_one_second(self):
    r = self.rec()
    for _ in range(3):
      r.start()                                                 # waits for the previous save, then records again
      self.assertTrue(r.recording)
      self.assertTrue(wait_for(lambda: r._bytes > 0))
      r.stop()
    self.assertTrue(wait_for(lambda: not r.recording))
    self.assertEqual(r.pending_count(), 3)
    self.assertEqual(len(set(r.saved)), 3)
    self.assertEqual(sorted(r.saved), self.pending())

  def test_stop_while_saving_is_harmless(self):
    r = self.rec()
    r.start()
    self.assertTrue(wait_for(lambda: r._bytes > 0))
    r.stop({"a": 1})
    r.stop({"b": 2})
    r.toggle({"c": 3})
    self.assertTrue(wait_for(lambda: not r.recording))
    (name,) = self.pending()
    meta = load(os.path.join(self.root, "pending", name, "meta.json"))
    self.assertEqual(meta["state_at_stop"], {"a": 1})


class TestAutoStop(RecorderCase):
  def test_microphone_stops(self):
    with mock.patch.object(FR, "SILENT_STOP_S", 0.2):
      r = self.rec()
      r.start()
      self.assertTrue(wait_for(lambda: r._bytes > 0))
      self.live.clear()                                         # micd gone (car switched off)
      self.assertTrue(wait_for(lambda: not r.recording))
    (name,) = self.pending()
    meta = load(os.path.join(self.root, "pending", name, "meta.json"))
    self.assertEqual(meta["stop_reason"], "microphone stopped")
    self.assertEqual(meta["state_at_stop"], {})

  def test_max_length(self):
    with mock.patch.object(FR, "MAX_SECONDS", 0.3):
      r = self.rec()
      r.start()
      self.assertTrue(wait_for(lambda: not r.recording))
    (name,) = self.pending()
    meta = load(os.path.join(self.root, "pending", name, "meta.json"))
    self.assertEqual(meta["stop_reason"], "max length")

  def test_no_microphone(self):
    def broken():
      raise RuntimeError("no rawAudioData")
    clock = [10.0]
    r = self.rec(source_factory=broken, clock=lambda: clock[0])
    r.start()
    self.assertFalse(r.no_audio())
    clock[0] += FR.NO_AUDIO_WARN_S + 0.1
    self.assertTrue(r.no_audio())                               # the button shows "!" before the time
    r.stop()
    self.assertTrue(wait_for(lambda: not r.recording))
    (name,) = self.pending()                                    # still saved: the context alone is worth keeping
    meta = load(os.path.join(self.root, "pending", name, "meta.json"))
    self.assertIn("RuntimeError", meta["audio_error"])
    self.assertEqual(meta["audio_seconds"], 0.0)


class TestCrashRepair(RecorderCase):
  def test_partial_left_by_a_crash_is_saved(self):
    p = os.path.join(self.root, "pending", ".20250110-101010_seg.partial")
    os.makedirs(p)
    os.makedirs(os.path.join(self.root, "done"))
    with open(os.path.join(p, "meta.json"), "w") as f:
      json.dump({"start_wall": "x", "state_at_start": {"k": 1}}, f)
    with open(os.path.join(p, "audio.wav"), "wb") as f:
      f.write(FR.wav_header(0) + CHUNK * 4 + b"\x01")             # header never patched, odd trailing byte
    r = self.rec()
    self.assertEqual(self.pending(), ["20250110-101010_seg"])
    self.assertEqual(r.pending_count(), 1)
    d = os.path.join(self.root, "pending", "20250110-101010_seg")
    with wave.open(os.path.join(d, "audio.wav")) as w:
      self.assertEqual(w.getnframes(), 4 * 800)
    meta = load(os.path.join(d, "meta.json"))
    self.assertEqual(meta["state_at_start"], {"k": 1})
    self.assertTrue(meta["stop_reason"].startswith("interrupted"))
    self.assertEqual(meta["audio_seconds"], 0.2)

  def test_power_cut_during_meta_write_keeps_the_context(self):
    p = os.path.join(self.root, "pending", ".20250110-111111_seg.partial")
    os.makedirs(p)
    with open(os.path.join(p, "meta.json.tmp"), "w") as f:      # rename never happened
      json.dump({"state_at_start": {"k": 2}}, f)
    with open(os.path.join(p, "audio.wav"), "wb") as f:
      f.write(FR.wav_header(0) + CHUNK)
    self.rec()
    d = os.path.join(self.root, "pending", "20250110-111111_seg")
    self.assertEqual(sorted(os.listdir(d)), ["audio.wav", "meta.json"])
    self.assertEqual(load(os.path.join(d, "meta.json"))["state_at_start"], {"k": 2})

  def test_audio_is_synced_while_recording(self):
    synced = []
    real = os.fsync
    with mock.patch.object(FR, "SYNC_EVERY_S", 0.1), mock.patch.object(FR.os, "fsync", side_effect=lambda fd: (synced.append(fd), real(fd))):
      r = self.rec()
      r.start()
      self.assertTrue(wait_for(lambda: r._bytes > 0))
      before = len(synced)
      time.sleep(0.5)
      self.assertGreaterEqual(len(synced) - before, 3)          # ~every 0.1 s while audio arrives
      r.stop()
      self.assertTrue(wait_for(lambda: not r.recording))
    (name,) = self.pending()
    self.assertEqual(sorted(os.listdir(os.path.join(self.root, "pending", name))), ["audio.wav", "meta.json"])   # no .tmp

  def test_close_saves(self):
    r = self.rec()
    r.start()
    self.assertTrue(wait_for(lambda: r._bytes > 0))
    r.close()
    self.assertFalse(r.recording)
    (name,) = self.pending()
    meta = load(os.path.join(self.root, "pending", name, "meta.json"))
    self.assertEqual(meta["stop_reason"], "ui exit")

  def test_unwritable_root_does_not_raise(self):
    blocker = os.path.join(self.tmp, "file")
    open(blocker, "w").close()
    r = FR.FeedbackRecorder(root=os.path.join(blocker, "feedback"), realdata=self.realdata,
                            source_factory=lambda: FakeSource(self.live, self.opened))
    self.assertIn("setup", r.last_error)
    self.assertEqual(r.pending_count(), 0)
    r.start()
    self.assertTrue(wait_for(lambda: not r.recording))           # gives up quietly, the UI keeps running
    self.assertTrue(r.last_error)


class TestDeviceImports(unittest.TestCase):
  def test_messaging_import_path(self):
    # the device tree has no top-level "cereal" package (on a bench test the mic source failed to open)
    import inspect
    src = inspect.getsource(FR.AudioSource)
    self.assertIn("from openpilot.cereal import messaging", src)
    self.assertNotIn("import cereal", src)


class TestSegmentName(RecorderCase):
  """A note is named after the drive's newest segment where our loggerd writes ($LOG_ROOT = /data/trial-logs), here
  00001000--fedcba9876--12. Looking in /data/media/0/realdata instead, the recorder named every note after the other
  stack's last segment there, since only the other stack on the device logs to it."""

  def setUp(self):
    super().setUp()
    self.log_root = os.path.join(self.tmp, "trial-logs")
    for i, name in enumerate(("00000fff--0123456789--3", "00001000--fedcba9876--12")):
      d = os.path.join(self.log_root, name)
      os.makedirs(d)
      os.utime(d, (1000.0 + i, 1000.0 + i))           # the second is the newest: loggerd's current segment
    os.makedirs(os.path.join(self.log_root, "boot"))  # not a segment

  def test_default_root_is_log_root(self):
    with mock.patch.dict(os.environ, {"LOG_ROOT": self.log_root}):
      self.assertEqual(FR.log_root(), self.log_root)
      r = FR.FeedbackRecorder(root=self.root, source_factory=lambda: FakeSource(self.live, self.opened))
    self.assertTrue(r.toggle({}))
    self.assertFalse(r.toggle({}))
    self.assertTrue(wait_for(lambda: not r.recording))
    (name,) = self.pending()
    self.assertTrue(name.endswith("_00001000--fedcba9876--12"), name)
    meta = load(os.path.join(self.root, "pending", name, "meta.json"))
    self.assertEqual((meta["segment_at_start"], meta["segment_at_stop"]), ("00001000--fedcba9876--12",) * 2)

  def test_log_root_never_raises(self):
    with mock.patch("importlib.import_module", side_effect=ImportError("no hardware module")), \
         mock.patch.dict(os.environ, {"LOG_ROOT": self.log_root}):
      self.assertEqual(FR.log_root(), self.log_root)
    with mock.patch("importlib.import_module", side_effect=ImportError("no hardware module")), \
         mock.patch.dict(os.environ, {}, clear=True):
      self.assertEqual(FR.log_root(), FR.REALDATA_DIR)


class TestGeometry(unittest.TestCase):
  def test_top_left_clear_of_slider_panel_and_banner(self):
    for rx in (0, 300):                                         # sidebar closed / open
      rw = W - rx
      x, y, w, h = FR.button_box(rx, 0)
      pad = FR.BTN_HIT_PAD
      self.assertGreaterEqual(x - pad, rx)
      self.assertGreaterEqual(y - pad, 0)
      lay = SL.layout(rx, 0, rw, H)
      self.assertIsNotNone(lay)
      self.assertLess(x + w + pad, lay.bar.x)                   # the whole touch area is left of the slider
      self.assertLess(x + w + pad, rx + rw / 2 - 900 / 2)       # and of the alert banner (900 wide, centred)
      self.assertLess(x + w + pad, rx + rw - 264 - 36)          # and of the data panel
      self.assertTrue(FR.button_hit(rx, 0, x + w / 2, y + h / 2))
      self.assertTrue(FR.button_hit(rx, 0, x - pad + 1, y + h + pad - 1))
      self.assertFalse(FR.button_hit(rx, 0, lay.bar.x + 1, lay.bar.y + 1))
      self.assertFalse(FR.button_hit(rx, 0, x + w / 2, H / 2))

  def test_elapsed_text(self):
    self.assertEqual(FR.format_elapsed(0), "0:00")
    self.assertEqual(FR.format_elapsed(9.9), "0:09")
    self.assertEqual(FR.format_elapsed(75), "1:15")
    self.assertEqual(FR.format_elapsed(-1), "0:00")


if __name__ == "__main__":
  unittest.main()
