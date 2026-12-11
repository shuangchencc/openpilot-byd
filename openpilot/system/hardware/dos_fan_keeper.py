#!/usr/bin/env python3
"""Song PLUS: make the device fan follow hardwared.

The fan hangs off the internal F4 "dos" panda. Our pandad drives only the red panda (its DOS guard never opens the
dos), so nothing talks to the dos: it sees no host heartbeat and holds its heartbeat-lost fallback, 30 % (~1950 rpm),
however hot the device gets. hardwared's fanSpeedPercentDesired (30-100 % onroad) reached no fan, and the device was
seen at 88 °C. On the bench, heartbeat + fan power 60 % took the fan from ~1950 to ~2400 rpm (the bench supply's
limit, it seems; the same firmware ran 2973 rpm at 45 % in the car). Without a heartbeat the dos firmware goes back
to 30 % 1-2 s after the last one, by itself.

What this process sends to the dos, and nothing else, every 0.5 s while deviceState is fresh:
  0xf3 heartbeat, engaged = 0 (no other value: engaged = 1 would arm the dos siren on a later heartbeat loss)
  0xb1 fan power = max(30, fanSpeedPercentDesired) %: never slower than the fallback the fan runs at today
It reads 0xc1 (hw type), 0xd6 (firmware version) and 0xb2 (fan rpm). No other request or value can be sent (Dos._read
and Dos._write refuse anything else): no reset, no bootloader, no safety mode, no power save, no CAN, no flashing.
Only the panda whose serial is in the DOS_SERIAL environment variable (exported by the device's launcher, next to
PANDA_SERIAL) is ever opened, never the red panda (PANDA_SERIAL) or any other; without DOS_SERIAL nothing is opened.
Serial numbers come from sysfs, so finding it costs no USB traffic. It is opened without claiming an interface, the
way pandad's _usb_hw_type reads a panda's type, and written to only while it runs the firmware this was checked
against (FIRMWARE_PREFIX); with any other firmware it is only read.
If deviceState goes stale the heartbeats stop, and the dos returns to its 30 % fallback within 2 s.

This process should not exit while the manager runs it: every error is logged and retried instead. selfdrived does
not raise processNotRunning for it if it ever does (selfdrived.NONCRITICAL_PROCESSES): the dos then falls back to 30 %.
"""
import os
import time

import usb1

import openpilot.cereal.messaging as messaging
from openpilot.common.swaglog import cloudlog

DOS_SERIAL_ENV = "DOS_SERIAL"             # env var with the dos's serial, set by the launcher: the only panda opened
FIRMWARE_PREFIX = "DEV-719e0dd0"          # the dos firmware this was checked against: written to only with it
VENDOR_IDS = (0xbbaa, 0x3801)
APP_PRODUCT_ID = 0xddcc        # panda application firmware; the bootstub (0xddee) is never touched
HW_TYPE_DOS = 0x06
FALLBACK_POWER = 30            # %, what the dos runs the fan at by itself without a heartbeat (while the SoM is up)
REQUEST_IN = usb1.ENDPOINT_IN | usb1.TYPE_VENDOR | usb1.RECIPIENT_DEVICE
REQUEST_OUT = usb1.ENDPOINT_OUT | usb1.TYPE_VENDOR | usb1.RECIPIENT_DEVICE
READS = {0xc1: 0x40, 0xd6: 0x40, 0xb2: 2}   # request -> length: hw type, version, fan rpm. Nothing else is read.
WRITES = {0xf3: range(0, 1),                # heartbeat, engaged = 0 only
          0xb1: range(FALLBACK_POWER, 101)}  # fan power %. Nothing else is written.
TIMEOUT_MS = 500

DT = 0.5                    # s between heartbeats; the dos falls back 1-2 s after the last one
DEVICE_STATE_MAX_AGE = 2.   # s; hardwared publishes at 2 Hz
RESCAN_S = 10.              # s between searches while no dos is open
LOG_S = 10.                 # s between status lines in the log
SYSFS_USB = "/sys/bus/usb/devices"


class ShortReply(Exception):
  """The dos answered with fewer bytes than a reply has: handled like a USB error."""


def fan_power(desired: int) -> int:
  return int(min(100, max(FALLBACK_POWER, desired)))


def sysfs_serial(bus: int, address: int, root: str = SYSFS_USB) -> str | None:
  """The serial of the USB device at bus/address, from the kernel's cached descriptor: no USB traffic at all."""
  try:
    entries = os.listdir(root)
  except OSError:
    return None
  for e in entries:
    d = os.path.join(root, e)
    try:
      with open(os.path.join(d, "busnum")) as f:
        if int(f.read()) != bus:
          continue
      with open(os.path.join(d, "devnum")) as f:
        if int(f.read()) != address:
          continue
      with open(os.path.join(d, "serial")) as f:
        return f.read().strip()
    except (OSError, ValueError):
      continue
  return None


class Dos:
  def __init__(self, handle, serial: str):
    self.handle = handle
    self.serial = serial

  def _read(self, request: int) -> bytes:
    if request not in READS:
      raise ValueError(f"dos read 0x{request:02x} is not allowed")
    return bytes(self.handle.controlRead(REQUEST_IN, request, 0, 0, READS[request], timeout=TIMEOUT_MS))

  def _write(self, request: int, value: int) -> None:
    if request not in WRITES or value not in WRITES[request]:
      raise ValueError(f"dos write 0x{request:02x} = {value} is not allowed")
    self.handle.controlWrite(REQUEST_OUT, request, int(value), 0, b"", timeout=TIMEOUT_MS)

  def hw_type(self) -> int:
    d = self._read(0xc1)
    return d[0] if d else -1

  def version(self) -> str:
    return self._read(0xd6).split(b"\0")[0].decode(errors="replace")

  def rpm(self) -> int:
    d = self._read(0xb2)
    if len(d) < 2:
      raise ShortReply(f"fan rpm reply of {len(d)} bytes")
    return d[0] | (d[1] << 8)

  def heartbeat(self) -> None:
    self._write(0xf3, 0)

  def set_power(self, percent: int) -> None:
    if not FALLBACK_POWER <= percent <= 100:
      raise ValueError(f"fan power {percent} % is outside {FALLBACK_POWER}-100")
    self._write(0xb1, percent)

  def close(self) -> None:
    try:
      self.handle.close()
    except Exception:
      pass


def find_dos(ctx, red_serial: str, dos_serial: str, serial_of=sysfs_serial) -> tuple[Dos | None, str]:
  """Open the dos: the panda with serial dos_serial, which must not be the red panda and must say it is a dos.
  (dos or None, what was found)"""
  if not red_serial:
    return None, "PANDA_SERIAL is not set, so the red panda cannot be told apart"
  if not dos_serial:
    return None, f"{DOS_SERIAL_ENV} is not set, so the dos cannot be told apart"
  if red_serial == dos_serial:
    return None, "PANDA_SERIAL is the dos serial, so the red panda cannot be told apart"
  candidates = []
  for dev in ctx.getDeviceList(skip_on_error=True):
    if dev.getVendorID() not in VENDOR_IDS or dev.getProductID() != APP_PRODUCT_ID:
      continue
    serial = serial_of(dev.getBusNumber(), dev.getDeviceAddress())
    if serial != dos_serial:
      continue   # the red panda, any other panda, or one whose serial is unknown: never opened
    candidates.append((dev, serial))
  found, seen = [], []
  for dev, serial in candidates:
    try:
      dos = Dos(dev.open(), serial)
    except usb1.USBError as e:
      seen.append(f"{serial}: open failed ({e})")
      continue
    try:
      hw = dos.hw_type()
    except usb1.USBError as e:
      hw = None
      seen.append(f"{serial}: hw type read failed ({e})")
    if hw == HW_TYPE_DOS:
      found.append(dos)
    else:
      if hw is not None:
        seen.append(f"{serial}: hw type {hw}")
      dos.close()
  if len(found) == 1:
    return found[0], f"dos {found[0].serial}"
  for dos in found:
    dos.close()
  what = f"{len(found)} pandas with the dos serial" if found else "no dos panda"
  return None, f"{what} ({'; '.join(seen) or 'nothing else found'})"


class Keeper:
  def __init__(self, ctx, red_serial: str, dos_serial: str, sm, clock=time.monotonic, serial_of=sysfs_serial):
    self.ctx = ctx
    self.red_serial = red_serial
    self.dos_serial = dos_serial
    self.sm = sm
    self.clock = clock
    self.serial_of = serial_of
    self.dos: Dos | None = None
    self.writable = False             # the open dos runs FIRMWARE_PREFIX: only then is it written to
    self.next_scan = 0.
    self.next_log = 0.
    self.last_what = ""
    self.power: int | None = None   # last power sent while the heartbeat runs, None while it does not
    self.rpm: int | None = None
    self.errors = 0

  def device_state_fresh(self) -> bool:
    return self.sm.seen['deviceState'] and self.clock() - self.sm.recv_time['deviceState'] < DEVICE_STATE_MAX_AGE

  def drop(self, why: str) -> None:
    if self.dos is not None:
      cloudlog.error(f"dos fan keeper: closing the dos ({why}); its own 30 % fallback takes over")
      self.dos.close()
    self.dos = None
    self.writable = False
    self.power = None
    self.rpm = None
    self.next_scan = self.clock() + RESCAN_S

  def close(self, why: str) -> None:
    """drop the dos and end the USB context: this keeper is not used again"""
    self.drop(why)
    try:
      self.ctx.close()
    except Exception:
      pass

  def step(self) -> None:
    now = self.clock()
    self.sm.update(0)
    if self.dos is None:
      if now < self.next_scan:
        return
      self.next_scan = now + RESCAN_S
      self.dos, what = find_dos(self.ctx, self.red_serial, self.dos_serial, self.serial_of)
      if self.dos is None:
        if what != self.last_what:
          cloudlog.error(f"dos fan keeper: {what}; retrying every {RESCAN_S:.0f} s")
          self.last_what = what
        return
      self.last_what = what
      try:
        version = self.dos.version()
      except usb1.USBError as e:
        self.drop(f"firmware version unreadable: {e}")
        return
      self.writable = version.startswith(FIRMWARE_PREFIX)
      if self.writable:
        cloudlog.warning(f"dos fan keeper: opened {what}, firmware {version}")
      else:
        cloudlog.error(f"dos fan keeper: opened {what}, firmware {version!r} is not {FIRMWARE_PREFIX}: "
                       "reading its fan rpm only, nothing is written")

    try:
      if self.writable and self.device_state_fresh():
        desired = self.sm['deviceState'].fanSpeedPercentDesired
        power = fan_power(desired)
        self.dos.heartbeat()
        self.dos.set_power(power)
        if self.power is None:
          cloudlog.warning(f"dos fan keeper: heartbeat on, fan power {power} %")
        self.power = power
      else:
        if self.power is not None:
          cloudlog.error("dos fan keeper: deviceState is stale, heartbeat off; the dos falls back to 30 %")
        self.power = None
      self.rpm = self.dos.rpm()
      self.errors = 0
    except (usb1.USBError, ShortReply) as e:
      self.errors += 1
      cloudlog.error(f"dos fan keeper: USB error {self.errors} in a row: {e}")
      if self.errors >= 4:
        self.errors = 0
        self.drop("4 USB errors in a row")
      return

    if now >= self.next_log:
      self.next_log = now + LOG_S
      ds = self.sm['deviceState']
      cloudlog.event("dos_fan", power=self.power, rpm=self.rpm, desired=ds.fanSpeedPercentDesired,
                     max_temp=round(ds.maxTempC, 1))


def main() -> None:
  sm = messaging.SubMaster(['deviceState'])
  keeper = None
  while True:
    t = time.monotonic()
    try:
      if keeper is None:
        ctx = usb1.USBContext()
        ctx.open()
        keeper = Keeper(ctx, os.environ.get("PANDA_SERIAL", ""), os.environ.get(DOS_SERIAL_ENV, ""), sm)
      keeper.step()
    except Exception:
      # do not exit: start over on the next step (the dos runs its 30 % fallback meanwhile)
      cloudlog.exception("dos fan keeper: unexpected error, starting over")
      if keeper is not None:
        keeper.close("unexpected error")
      keeper = None
      time.sleep(RESCAN_S)
    time.sleep(max(0., DT - (time.monotonic() - t)))


if __name__ == "__main__":
  main()
