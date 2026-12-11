"""Song PLUS: the screen switch between "steering and speed" and "steering only", and its second
position, 自动速度 (Autospeed).

In a launch with openpilot longitudinal (the launcher token alpha-long) openpilot may lower
the stock ACC's acceleration request (opendbc byd/values.py, SongPlusLongitudinal). The driver must be
able to fall back to steering only from the car, without a restart, if the speed control misbehaves. The UI
writes the choice to SETTINGS_PATH; controlsd reads it back within PERIOD_S and keeps longActive off
while it says off. It is kept across drives until it is switched again.

  {"on": true}                       openpilot may control the speed (still only while the stock ACC engaged it)
  {"on": true, "autospeed": true}    the same, and the driving model's own speed always takes part in the planner's
                                     minimum, as upstream has it (longitudinal_planner.py skips the e2e gate)
  {"on": false, "autospeed": ...}    steering only: the stock ACC's frames go to the car untouched; "autospeed" is
                                     kept for the next time the switch is turned on

No "autospeed": false, so {"on": true} reads as before. No file: on, autospeed false - that is what
the launch asked for. A file that cannot be read or makes no sense: off and autospeed false, and said
so in the log - when in doubt the car drives on the stock ACC. controlsd reads only "on"; the
longitudinal planner reads both and skips the gate only while both are true.
"""
import json
import os

DEFAULT_SETTINGS_PATH = "/data/songplus-long.json"
SETTINGS_ENV = "SONGPLUS_LONG_FILE"
PERIOD_S = 0.5


def settings_path() -> str:
  return os.environ.get(SETTINGS_ENV, DEFAULT_SETTINGS_PATH)


def parse_state(raw: bytes | str) -> tuple[bool, bool] | None:
  """(on, autospeed) as a file's content has them; None when the content is not a valid setting."""
  try:
    d = json.loads(raw)
  except (ValueError, TypeError):
    return None
  if not isinstance(d, dict) or not isinstance(d.get("on"), bool):
    return None
  autospeed = d.get("autospeed", False)
  if not isinstance(autospeed, bool):
    return None
  return d["on"], autospeed


def parse(raw: bytes | str) -> bool | None:
  """The switch's position in a file's content; None when the content is not a valid setting."""
  state = parse_state(raw)
  return None if state is None else state[0]


def read_state(path: str | None = None) -> tuple[bool, bool, str]:
  """(on, autospeed, why): the switch as the file has it, and how that was decided, for the log."""
  try:
    with open(path or settings_path(), "rb") as f:
      raw = f.read()
  except FileNotFoundError:
    return True, False, "no file"
  except OSError as e:
    return False, False, f"unreadable ({e.__class__.__name__})"
  state = parse_state(raw)
  if state is None:
    return False, False, f"invalid content {raw[:40]!r}"
  return state[0], state[1], "file"


def read_on(path: str | None = None) -> tuple[bool, str]:
  """(on, why): the switch as the file has it, and how that was decided, for the log."""
  on, _, why = read_state(path)
  return on, why


def write_state(on: bool, autospeed: bool, path: str | None = None) -> None:
  """Atomically, and so that it survives the power being cut (the car cuts the device's power at
  ignition-off): temporary file, fsync, rename, fsync of the directory."""
  path = path or settings_path()
  tmp = f"{path}.tmp{os.getpid()}"
  with open(tmp, "w") as f:
    # "autospeed" only when true, so the usual position stays the plain {"on": ...} it always was
    f.write(json.dumps({"on": bool(on), "autospeed": True} if autospeed else {"on": bool(on)}) + "\n")
    f.flush()
    os.fsync(f.fileno())
  os.replace(tmp, path)
  dfd = os.open(os.path.dirname(os.path.abspath(path)), os.O_RDONLY)
  try:
    os.fsync(dfd)
  finally:
    os.close(dfd)


def write_on(on: bool, path: str | None = None) -> None:
  """Switch on or off and keep the mode the file has now (autospeed false when it has none or cannot be read)."""
  _, autospeed, _ = read_state(path)
  write_state(on, autospeed, path)


class LongSwitch:
  """The readers' view (controlsd, the longitudinal planner, the UI): re-reads the file when its mtime (or size, or
  inode) changes, at most every `period` s. `changed` is set when "on" changes (controlsd logs it); a reader that
  cares about "autospeed" compares it itself."""
  def __init__(self, path: str | None = None, period: float = PERIOD_S):
    self.path = path or settings_path()
    self.period = period
    self.on, self.autospeed, self.why = read_state(self.path)
    self._stamp = self._file_stamp()
    self._next_check = 0.0
    self.changed = True   # the caller logs the position once at start, then on every change

  def _file_stamp(self):
    try:
      st = os.stat(self.path)
      return (st.st_mtime_ns, st.st_size, st.st_ino)
    except FileNotFoundError:
      return None
    except OSError:
      return "error"

  def update(self, now: float) -> bool:
    if now >= self._next_check:
      self._next_check = now + self.period
      stamp = self._file_stamp()
      if stamp != self._stamp:
        self._stamp = stamp
        on, self.autospeed, self.why = read_state(self.path)
        self.changed = self.changed or (on != self.on)
        self.on = on
    return self.on
