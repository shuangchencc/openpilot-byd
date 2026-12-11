"""Song PLUS one-tap voice feedback: record the cabin microphone into a WAV file plus a JSON snapshot of the car.

One tap starts recording (the icon changes), the next tap stops it (the icon returns) and saves it as one feedback
item; the icon shows how many are pending. No raylib and no UI state here (ar_feedback_button.py draws the button),
so it is testable on a Mac.

Layout on the device (outside realdata, so the log pruning never touches it):
  /data/feedback/pending/<YYYYmmdd-HHMMSS>_<segment>/audio.wav   16 kHz mono int16, from micd's rawAudioData
  /data/feedback/pending/<...>/meta.json                         times, segment, car state at start and stop
  /data/feedback/done/<...>                                       moved here once the feedback has been dealt with
A recording in progress lives in pending/.<name>.partial and is renamed when it is saved, so the pending count only
ever sees finished feedback. The device loses power the instant the car is switched off, so the audio is fsynced every
SYNC_EVERY_S and every save is tmp + fsync + rename + directory fsync. A partial left by a power cut or a crashed UI
is repaired (WAV header) and saved on the next start.

The audio is read on a worker thread with its own subscriber, so the UI frame loop never blocks on the file.
The recording stops by itself (and is saved) after MAX_SECONDS, or when the microphone has gone quiet for
SILENT_STOP_S after audio had arrived (micd stops when the car is switched off).
"""
from __future__ import annotations

import importlib
import json
import os
import struct
import threading
import time
from collections.abc import Callable

FEEDBACK_DIR = os.environ.get("SONGPLUS_FEEDBACK_DIR", "/data/feedback")
REALDATA_DIR = "/data/media/0/realdata"   # the stock log root: only a fallback, see log_root()
SAMPLE_RATE = 16000
MAX_SECONDS = 300.0        # a forgotten recording is saved after 5 minutes
SYNC_EVERY_S = 1.0         # the device loses power the instant the car is switched off: at most this much audio is lost
SILENT_STOP_S = 3.0        # audio had been arriving and stopped this long ago: micd is gone, save and stop
NO_AUDIO_WARN_S = 1.5      # recording and nothing arrived for this long: the button shows "no audio"
COUNT_REFRESH_S = 2.0      # the pending count follows files moved to done/ from outside within this time
PARTIAL_PREFIX, PARTIAL_SUFFIX = ".", ".partial"


# ---------------------------------------------------------------- button geometry (top left of the onroad view)
# The top centre holds the lane position slider (starts >= 324 px from the left edge, lane_offset_slider.PANEL_RESERVE)
# and the alert banner (900 wide, centred); the top right holds the data panel. The top left is free.
BTN_SIZE, BTN_LEFT, BTN_TOP = 112, 36, 24    # same height and top as the slider
BTN_HIT_PAD = 20                             # a finger on a moving car: the touch area is a bit larger than the drawing


def button_box(rx: float, ry: float) -> tuple[float, float, float, float]:
  """x, y, w, h of the drawn button in the onroad rect whose top left is (rx, ry)."""
  return rx + BTN_LEFT, ry + BTN_TOP, BTN_SIZE, BTN_SIZE


def button_hit(rx: float, ry: float, px: float, py: float) -> bool:
  x, y, w, h = button_box(rx, ry)
  return x - BTN_HIT_PAD <= px <= x + w + BTN_HIT_PAD and y - BTN_HIT_PAD <= py <= y + h + BTN_HIT_PAD


def format_elapsed(s: float) -> str:
  s = max(0, int(s))
  return f"{s // 60}:{s % 60:02d}"


class AudioSource:
  """micd's rawAudioData as raw int16 bytes. Imported lazily: the messaging library is only built on the device."""

  def __init__(self):
    from openpilot.cereal import messaging
    self._messaging = messaging
    self._sock = messaging.sub_sock("rawAudioData", conflate=False, timeout=100)

  def read(self) -> list[bytes]:
    """All chunks queued since the last call (waits up to 100 ms for the first one)."""
    out = []
    msg = self._messaging.recv_one(self._sock)
    while msg is not None:
      out.append(bytes(msg.rawAudioData.data))
      msg = self._messaging.recv_one_or_none(self._sock)
    return out

  def close(self) -> None:
    self._sock = None


def boot_ns() -> int:
  """The clock of every logMonoTime (CLOCK_BOOTTIME on the device), so a feedback lines up with the rlog exactly."""
  clk = getattr(time, "CLOCK_BOOTTIME", None)
  return time.clock_gettime_ns(clk) if clk is not None else time.monotonic_ns()


def log_root() -> str:
  """Where loggerd writes the segments: Paths.log_root(), i.e. $LOG_ROOT (our launchers set /data/trial-logs).
  The recorder used to look in REALDATA_DIR, where only the other stack on the device logs, so every feedback was named
  after that stack's last segment instead of the drive's. Paths lives in openpilot.common.hardware.hw in both device trees
  (old and 0.11.3). Never raises.
  The newest segment is picked by directory mtime (current_segment): an offload prune refreshes old segment
  directories' mtimes, but it never runs while loggerd does, and the button only exists onroad."""
  try:
    return str(importlib.import_module("openpilot.common.hardware.hw").Paths.log_root())
  except Exception:
    return os.environ.get("LOG_ROOT") or REALDATA_DIR


def current_segment(realdata: str = REALDATA_DIR) -> str:
  """The newest log segment directory under `realdata` (a log root: the one loggerd is writing), or "" when there is
  none."""
  try:
    best, best_t = "", -1.0
    with os.scandir(realdata) as it:
      for e in it:
        if e.is_dir() and "--" in e.name:
          t = e.stat().st_mtime
          if t > best_t:
            best, best_t = e.name, t
    return best
  except OSError:
    return ""


def wav_header(n_bytes: int, rate: int = SAMPLE_RATE) -> bytes:
  return struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + n_bytes, b"WAVE", b"fmt ", 16, 1, 1, rate, rate * 2, 2, 16,
                     b"data", n_bytes)


def fix_wav(path: str) -> float:
  """Rewrite the header sizes from the file length (a crash leaves them at 0); returns the audio length in seconds."""
  size = os.path.getsize(path)
  n = max(0, size - 44) & ~1
  with open(path, "r+b") as f:
    f.seek(0)
    f.write(wav_header(n))
    f.truncate(44 + n)
    f.flush()
    os.fsync(f.fileno())
  return n / (2 * SAMPLE_RATE)


def fsync_dir(path: str) -> None:
  fd = os.open(path, os.O_RDONLY)
  try:
    os.fsync(fd)
  finally:
    os.close(fd)


def write_json_durable(path: str, obj: dict) -> None:
  """tmp file, fsync, rename, fsync of the directory: a power cut leaves the old or the new file, never half of one."""
  tmp = path + ".tmp"
  with open(tmp, "w") as f:
    json.dump(obj, f, ensure_ascii=False, indent=1)
    f.flush()
    os.fsync(f.fileno())
  os.rename(tmp, path)
  fsync_dir(os.path.dirname(path))


class FeedbackRecorder:
  def __init__(self, root: str = FEEDBACK_DIR, source_factory: Callable[[], AudioSource] = AudioSource,
               realdata: str | None = None, clock: Callable[[], float] = time.monotonic):
    """realdata: the log root to take the segment names from; None = log_root()."""
    self.root = root
    self.pending_dir = os.path.join(root, "pending")
    self.done_dir = os.path.join(root, "done")
    self._source_factory = source_factory
    self._realdata = log_root() if realdata is None else realdata
    self._clock = clock
    self._lock = threading.Lock()
    self._thread: threading.Thread | None = None
    self._stop = threading.Event()
    self._recording = False
    self._started_at = 0.0
    self._last_audio_at: float | None = None
    self._bytes = 0
    self._stop_snapshot: dict = {}
    self._stop_reason = "button"
    self._pending = 0
    self._count_at = -1e9
    self.last_error = ""
    self.saved: list[str] = []         # names saved since start-up, newest last (for the UI's "saved" flash)
    try:
      os.makedirs(self.pending_dir, exist_ok=True)
      os.makedirs(self.done_dir, exist_ok=True)
      self._recover_partials()
    except OSError as e:
      self.last_error = f"setup: {e}"
    self.refresh_count(force=True)

  # ---------------------------------------------------------------- state for the button
  @property
  def recording(self) -> bool:
    with self._lock:
      return self._recording

  @property
  def saving(self) -> bool:
    """Stop was asked for and the worker is still writing the file."""
    with self._lock:
      return self._recording and self._stop.is_set()

  def elapsed(self) -> float:
    with self._lock:
      return self._clock() - self._started_at if self._recording else 0.0

  def no_audio(self) -> bool:
    """Recording, but the microphone has sent nothing for a while (micd not running)."""
    with self._lock:
      if not self._recording:
        return False
      ref = self._last_audio_at if self._last_audio_at is not None else self._started_at
      return self._clock() - ref > NO_AUDIO_WARN_S

  def pending_count(self) -> int:
    self.refresh_count()
    return self._pending

  def refresh_count(self, force: bool = False) -> None:
    now = self._clock()
    if not force and now - self._count_at < COUNT_REFRESH_S:
      return
    self._count_at = now
    try:
      self._pending = sum(1 for n in os.listdir(self.pending_dir)
                          if not n.startswith(PARTIAL_PREFIX) and os.path.isdir(os.path.join(self.pending_dir, n)))
    except OSError:
      pass

  # ---------------------------------------------------------------- start / stop
  def toggle(self, snapshot: dict | None = None) -> bool:
    """Start if idle, stop and save if recording. Returns True when recording afterwards."""
    if self.recording:
      self.stop(snapshot)
      return False
    return self.start(snapshot)

  def start(self, snapshot: dict | None = None) -> bool:
    self._wait_worker()   # a previous recording still saving (it takes ~0.1 s after stop)
    with self._lock:
      if self._recording:
        return True
      self._recording = True
      self._started_at = self._clock()
      self._last_audio_at = None
      self._bytes = 0
      self._stop_snapshot, self._stop_reason = {}, "button"
      self._stop.clear()
      meta = {
        "version": 1,
        "start_wall": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "start_boot_ns": boot_ns(),
        "sample_rate": SAMPLE_RATE,
        "state_at_start": snapshot or {},
      }
      self._thread = threading.Thread(target=self._run, args=(meta,), name="feedback-recorder", daemon=True)
      self._thread.start()
    return True

  def stop(self, snapshot: dict | None = None, reason: str = "button") -> None:
    """Ask the worker to save; does not wait (the UI thread calls this). recording stays True until it is saved."""
    with self._lock:
      if not self._recording or self._stop.is_set():
        return
      self._stop_snapshot = snapshot or {}
      self._stop_reason = reason
      self._stop.set()

  def close(self) -> None:
    """UI shutting down: save what has been recorded."""
    self.stop(reason="ui exit")
    self._wait_worker()

  def _wait_worker(self) -> None:
    t = self._thread
    if t is not None and t is not threading.current_thread():
      t.join(timeout=3.0)

  # ---------------------------------------------------------------- worker
  def _run(self, meta: dict) -> None:
    meta["segment_at_start"] = current_segment(self._realdata)   # here, not in start(): a directory scan
    name = time.strftime("%Y%m%d-%H%M%S") + (f"_{meta['segment_at_start']}" if meta["segment_at_start"] else "")
    partial = os.path.join(self.pending_dir, f"{PARTIAL_PREFIX}{name}{PARTIAL_SUFFIX}")
    reason, source, f = "button", None, None
    try:
      os.makedirs(partial, exist_ok=True)
      fsync_dir(self.pending_dir)
      write_json_durable(os.path.join(partial, "meta.json"), meta)   # first: a power cut still leaves the context
      f = open(os.path.join(partial, "audio.wav"), "wb")
      f.write(wav_header(0))
      f.flush()
      os.fsync(f.fileno())
      fsync_dir(partial)
      synced_at = self._clock()
      try:
        source = self._source_factory()
      except Exception as e:  # a missing mic must not take the UI down; the feedback is still saved
        meta["audio_error"] = f"{type(e).__name__}: {e}"
      while not self._stop.is_set():
        chunks = source.read() if source is not None else []
        if source is None:
          self._stop.wait(0.1)
        now = self._clock()
        for c in chunks:
          f.write(c)
        if chunks and now - synced_at >= SYNC_EVERY_S:
          f.flush()
          os.fsync(f.fileno())
          synced_at = now
        with self._lock:
          if chunks:
            self._bytes += sum(len(c) for c in chunks)
            self._last_audio_at = now
          started, last = self._started_at, self._last_audio_at
        if now - started >= MAX_SECONDS:
          reason = "max length"
          break
        if last is not None and now - last >= SILENT_STOP_S:
          reason = "microphone stopped"
          break
      else:
        reason = self._stop_reason
    except Exception as e:
      meta["error"] = f"{type(e).__name__}: {e}"
      self.last_error = meta["error"]
    finally:
      if source is not None:
        try:
          source.close()
        except Exception:
          pass
      if f is not None:
        f.close()
      self._finish(partial, name, meta, reason)

  def _finish(self, partial: str, name: str, meta: dict, reason: str) -> None:
    try:
      wav = os.path.join(partial, "audio.wav")
      secs = fix_wav(wav) if os.path.exists(wav) else 0.0
      meta.update({
        "stop_wall": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "stop_boot_ns": boot_ns(),
        "segment_at_stop": current_segment(self._realdata),
        "stop_reason": reason,
        "audio_seconds": round(secs, 2),
        "state_at_stop": self._stop_snapshot if self._stop.is_set() else {},
      })
      write_json_durable(os.path.join(partial, "meta.json"), meta)
      final, i = name, 1
      while os.path.exists(os.path.join(self.pending_dir, final)) or os.path.exists(os.path.join(self.done_dir, final)):
        i += 1
        final = f"{name}-{i}"   # two feedbacks in the same second
      os.rename(partial, os.path.join(self.pending_dir, final))
      fsync_dir(self.pending_dir)
      self.saved.append(final)
    except OSError as e:
      self.last_error = f"save: {e}"
    finally:
      with self._lock:
        self._recording = False
        self._stop_snapshot = {}
      self.refresh_count(force=True)

  def _recover_partials(self) -> None:
    for n in os.listdir(self.pending_dir):
      if not (n.startswith(PARTIAL_PREFIX) and n.endswith(PARTIAL_SUFFIX)):
        continue
      p = os.path.join(self.pending_dir, n)
      name = n[len(PARTIAL_PREFIX):-len(PARTIAL_SUFFIX)]
      meta: dict = {}
      for cand in ("meta.json", "meta.json.tmp"):   # a cut during write_json_durable can leave only the tmp
        try:
          with open(os.path.join(p, cand)) as mf:
            meta = json.load(mf)
          break
        except (OSError, ValueError):
          pass
      try:
        os.unlink(os.path.join(p, "meta.json.tmp"))
      except OSError:
        pass
      wav = os.path.join(p, "audio.wav")
      meta["audio_seconds"] = round(fix_wav(wav), 2) if os.path.exists(wav) else 0.0
      meta["stop_reason"] = "interrupted (power cut or ui restart while recording)"
      write_json_durable(os.path.join(p, "meta.json"), meta)
      dst = os.path.join(self.pending_dir, name)
      os.rename(p, dst + "-recovered" if os.path.exists(dst) else dst)
      fsync_dir(self.pending_dir)
