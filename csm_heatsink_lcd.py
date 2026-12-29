#!/usr/bin/env python3
"""
csm_heatsink_lcd.py
===================
OpenWrt-ready driver for the CSM heatsink LCD (USB HID 0x5131:0x2007).

Adapted from the Vevor "cooler-lcd-linux" Python driver, with protocol
findings from reverse-engineering the Windows `CSM.exe` app (hidapi.dll,
MFC + CPUID SDK, 65-byte HID output reports).

Two protocol modes
------------------
  --protocol vevor   (default)  0x00/0x01/0x02 header + 33 value bytes.
                                Fully documented, same hardware. Most likely
                                to work out of the box.
  --protocol csm             0x40 header + 16-bit value, built from the
                                CSM.exe send function (0x40bea0). Best-effort
                                until verified on hardware (see PROTOCOL-csm.md).

Sensor reading needs NO psutil and NO root: it reads /proc and /sys directly.
psutil is used only if already installed (nicer GPU/fan data). NVIDIA GPU is
optional and never required.

Deps:
    pip install hidapi            # or pass --hidraw /dev/hidrawN to skip hidapi
Run:
    python3 csm_heatsink_lcd.py                    # vevor protocol
    python3 csm_heatsink_lcd.py --protocol csm     # csm protocol
    python3 csm_heatsink_lcd.py --probe            # send test frames, watch screen
    python3 csm_heatsink_lcd.py --print            # also print values to console
"""

import sys
import os
import time
import glob
import signal
import struct
import argparse
from datetime import datetime

# ---- optional deps (all optional; graceful fallbacks below) -----------------
try:
    import hid
    _HAS_HID = True
except Exception:
    _HAS_HID = False

try:
    import psutil
    _HAS_PSUTIL = True
except Exception:
    _HAS_PSUTIL = False


# ---------------------------------------------------------------------------
# Device constants
# ---------------------------------------------------------------------------
VID = 0x5131
PID = 0x2007
REPORT_LEN = 64            # data bytes (excludes the leading report-ID byte)
REPORT_ID = 0x00

PROTOCOL_VEVOR = "vevor"
PROTOCOL_CSM = "csm"

REFRESH_S = 0.2           # 200 ms (Vevor Thread_Send cadence)
USE_FAHRENHEIT = False    # 0 = Celsius, 1 = Fahrenheit


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------
def _read_int(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError, TypeError):
        return None


def _read_str(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Sensors — /proc + /sys first, psutil as an enhancement if present
# ---------------------------------------------------------------------------
class Sensors:
    def __init__(self):
        self._rapl = "/sys/class/powercap/intel-rapl:0/energy_uj"
        self._e_prev = _read_int(self._rapl)
        self._t_prev = time.monotonic()
        self._cpu_stat_prev = self._read_cpu_stat()
        self._gpu = None          # pynvml handle (optional)
        self._gpu_last_try = 0.0
        self._has_pynvml = self._init_pynvml()
        if _HAS_PSUTIL:
            psutil.cpu_percent(interval=None)  # prime

    # -- pynvml (optional, lazy) --------------------------------------------
    def _init_pynvml(self):
        try:
            import pynvml  # noqa
            pynvml.nvmlInit()
            self._gpu = pynvml.nvmlDeviceGetHandleByIndex(0)
            return True
        except Exception:
            return False

    def _ensure_gpu(self):
        if not self._has_pynvml:
            return
        import pynvml
        if self._gpu is None:
            now = time.monotonic()
            if now - self._gpu_last_try < 5.0:
                return
            self._gpu_last_try = now
            try:
                self._gpu = pynvml.nvmlDeviceGetHandleByIndex(0)
            except Exception:
                self._gpu = None

    # -- CPU temperature -----------------------------------------------------
    def cpu_temp(self):
        # 1) psutil (best labels)
        if _HAS_PSUTIL:
            t = psutil.sensors_temperatures()
            for key in ("coretemp", "k10temp", "zenpower"):
                if t.get(key):
                    pkg = next((s for s in t[key] if "Package" in (s.label or "")), None)
                    return float((pkg or t[key][0]).current)
        # 2) thermal zones (millidegrees C)
        best = None
        for z in glob.glob("/sys/class/thermal/thermal_zone*"):
            try:
                name = _read_str(os.path.join(z, "type")) or ""
                val = _read_int(os.path.join(z, "temp"))
            except OSError:
                continue
            if val is None:
                continue
            c = val / 1000.0
            # prefer x86_pkg_temp / cpu / SoC; skip acpitz (often a limit)
            if any(k in name.lower() for k in ("x86_pkg", "cpu", "soc", "k10temp", "coretemp")):
                best = c
            elif best is None:
                best = c
        # 3) hwmon
        if best is None:
            for h in glob.glob("/sys/class/hwmon/hwmon*"):
                for f in sorted(glob.glob(os.path.join(h, "temp*_input"))):
                    v = _read_int(f)
                    if v is not None:
                        return v / 1000.0
        return best if best is not None else 0.0

    # -- CPU usage -----------------------------------------------------------
    def _read_cpu_stat(self):
        try:
            with open("/proc/stat") as f:
                parts = f.readline().split()
            vals = list(map(int, parts[1:]))
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            return (sum(vals), idle)
        except (OSError, ValueError, IndexError):
            return (0, 0)

    def cpu_usage(self):
        if _HAS_PSUTIL:
            return psutil.cpu_percent(interval=None)
        tot, idle = self._read_cpu_stat()
        pt, pi = self._cpu_stat_prev
        dt = tot - pt
        di = idle - pi
        self._cpu_stat_prev = (tot, idle)
        if dt <= 0:
            return 0.0
        return max(0.0, min(100.0, (1.0 - di / dt) * 100.0))

    # -- CPU power (Intel RAPL) ---------------------------------------------
    def cpu_power(self):
        e_now = _read_int(self._rapl)
        t_now = time.monotonic()
        if e_now is None or self._e_prev is None:
            return 0.0
        dt = max(t_now - self._t_prev, 1e-3)
        de = e_now - self._e_prev
        if de < 0:
            de = 0
        self._e_prev, self._t_prev = e_now, t_now
        return de / 1_000_000.0 / dt

    # -- CPU frequency -------------------------------------------------------
    def cpu_freq(self):
        # scaling_cur_freq is in kHz
        for p in glob.glob("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq"):
            v = _read_int(p)
            if v:
                return v / 1000.0
        if _HAS_PSUTIL:
            f = psutil.cpu_freq()
            return float(f.current) if f else 0.0
        # /proc/cpuinfo "cpu MHz"
        try:
            for line in open("/proc/cpuinfo"):
                if line.lower().startswith("cpu mhz"):
                    return float(line.split(":")[1].strip())
        except (OSError, ValueError, IndexError):
            pass
        return 0.0

    # -- CPU voltage (hwmon) -------------------------------------------------
    def cpu_volt(self):
        for h in glob.glob("/sys/class/hwmon/hwmon*"):
            for f in sorted(glob.glob(os.path.join(h, "in*_input"))):
                v = _read_int(f)
                if v is not None:
                    return v / 1000.0
        return 0.0

    # -- GPU (pynvml optional; amdgpu hwmon fallback) ------------------------
    def gpu_temp(self):
        if self._has_pynvml:
            self._ensure_gpu()
            if self._gpu:
                import pynvml
                try:
                    return float(pynvml.nvmlDeviceGetTemperature(self._gpu, pynvml.NVML_TEMPERATURE_GPU))
                except Exception:
                    self._gpu = None
        for h in glob.glob("/sys/class/drm/card*/hwmon/hwmon*"):
            v = _read_int(os.path.join(h, "temp1_input"))
            if v is not None:
                return v / 1000.0
        return 0.0

    def gpu_usage(self):
        if self._has_pynvml and self._gpu:
            import pynvml
            try:
                return float(pynvml.nvmlDeviceGetUtilizationRates(self._gpu).gpu)
            except Exception:
                self._gpu = None
        return 0.0

    def gpu_power(self):
        if self._has_pynvml and self._gpu:
            import pynvml
            try:
                return pynvml.nvmlDeviceGetPowerUsage(self._gpu) / 1000.0
            except Exception:
                self._gpu = None
        # amdgpu: power1_input is in microwatts
        for h in glob.glob("/sys/class/drm/card*/hwmon/hwmon*"):
            v = _read_int(os.path.join(h, "power1_input"))
            if v is not None:
                return v / 1_000_000.0
        return 0.0

    def gpu_freq(self):
        if self._has_pynvml and self._gpu:
            import pynvml
            try:
                return float(pynvml.nvmlDeviceGetClockInfo(self._gpu, pynvml.NVML_CLOCK_GRAPHICS))
            except Exception:
                self._gpu = None
        for h in glob.glob("/sys/class/drm/card*/device/turbo_freq"):
            v = _read_int(h)
            if v:
                return v / 1000.0
        return 0.0

    # -- Fans ----------------------------------------------------------------
    def fan_rpm(self):
        if _HAS_PSUTIL:
            fans = psutil.sensors_fans()
            for chip in fans.values():
                for f in chip:
                    if f.current:
                        return float(f.current)
        for h in glob.glob("/sys/class/hwmon/hwmon*"):
            for f in sorted(glob.glob(os.path.join(h, "fan*_input"))):
                v = _read_int(f)
                if v:
                    return float(v)
        return 0.0

    # -- RAM -----------------------------------------------------------------
    def ram_usage(self):
        if _HAS_PSUTIL:
            return int(psutil.virtual_memory().percent)
        mi = {}
        try:
            for line in open("/proc/meminfo"):
                k, _, rest = line.partition(":")
                mi[k.strip()] = int(rest.strip().split()[0])
        except (OSError, ValueError, IndexError):
            return 0
        tot = mi.get("MemTotal", 0)
        avail = mi.get("MemAvailable", mi.get("MemFree", 0))
        if tot <= 0:
            return 0
        return int((1.0 - avail / tot) * 100.0)


# ---------------------------------------------------------------------------
# Vevor protocol frame encoder (1:1 with the .NET SendData2 / SendValueArray)
# ---------------------------------------------------------------------------
def build_value_bytes(s):
    v = [0] * 33

    def b(x):
        return max(0, min(255, int(x)))

    cpu_t = s.cpu_temp()
    cpu_p = s.cpu_power()
    cpu_f = s.cpu_freq()
    cpu_v = s.cpu_volt()
    gpu_t = s.gpu_temp()
    gpu_p = s.gpu_power()
    gpu_f = s.gpu_freq()
    fan = s.fan_rpm()
    unit = 1 if USE_FAHRENHEIT else 0

    v[0] = b(cpu_t // 1)
    v[1] = b((cpu_t - (cpu_t // 1)) * 100)
    v[2] = unit
    v[3] = b(s.cpu_usage())
    cpu_p_i = cpu_p // 1
    v[4] = b(cpu_p_i % 100)
    v[5] = b((cpu_p - cpu_p_i) * 100)
    v[31] = b(cpu_p_i // 100)
    cpu_f_i = cpu_f // 1
    v[6] = b(cpu_f_i // 100)
    v[7] = b(cpu_f_i % 100)
    cpu_v_i = cpu_v // 1
    v[8] = b(cpu_v_i)
    v[9] = b(cpu_v_i * 100)
    v[10] = b(gpu_t // 1)
    v[11] = b((gpu_t - (gpu_t // 1)) * 100)
    v[12] = unit
    v[13] = b(s.gpu_usage())
    gpu_p_i = gpu_p // 1
    v[14] = b(gpu_p_i % 100)
    v[15] = b((gpu_p - gpu_p_i) * 100)
    v[32] = b(gpu_p_i // 100)
    gpu_f_i = gpu_f // 1
    v[16] = b(gpu_f_i // 100)
    v[17] = b(gpu_f_i % 100)
    fan_i = fan // 1
    v[18] = b(fan_i // 100)
    v[19] = b(fan_i % 100)
    now = datetime.now()
    yr = f"{now.year:04d}"
    v[22] = b(int(yr[:2]))
    v[23] = b(int(yr[2:]))
    v[24] = now.month
    v[25] = now.day
    v[26] = now.hour
    v[27] = now.minute
    v[28] = now.second
    v[29] = now.isoweekday() % 7
    v[30] = b(s.ram_usage())
    return v


def build_frame_vevor(s):
    data = [0x00, 0x01, 0x02] + build_value_bytes(s)
    data += [0x00] * (REPORT_LEN - len(data))
    return bytes([REPORT_ID]) + bytes(data[:REPORT_LEN])


def build_shutdown_vevor():
    data = [0x00, 0x0F] + [0x00] * (REPORT_LEN - 2)
    return bytes([REPORT_ID]) + bytes(data[:REPORT_LEN])


# ---------------------------------------------------------------------------
# CSM protocol frame encoder
#
# CONFIRMED against hardware (2026-12-28): the LCD reads byte[2] as a single
# temperature byte and displays it directly in °C. Verified: byte[2]=0x01 ->
# shows "1", byte[2]=0x00 -> shows "0", byte[2]=43 -> shows "43C". The device
# is a temperature-only display; the other bytes are not shown.
#   byte[0] = 0x00 (report ID)
#   byte[1] = 0x40 (header)
#   byte[2] = temperature, single byte, °C (0..255)
#   byte[3..64] = 0
# ---------------------------------------------------------------------------
def build_frame_csm(s, scale=1, temp=None):
    if temp is None:
        temp = s.cpu_temp()
    if USE_FAHRENHEIT:
        temp = temp * 1.8 + 32.0
    val = max(0, min(0xFF, int(round(temp * scale))))
    buf = bytearray(65)
    buf[0] = REPORT_ID
    buf[1] = 0x40
    buf[2] = val
    return bytes(buf)


def build_shutdown_csm():
    # Optional exit frame (used only with --no-blank). The CSM LCD has a
    # watchdog that blanks the screen when frames stop arriving, so the default
    # exit path simply stops sending and lets it blank. If you'd rather show a
    # value on exit, this frame renders byte[2]=0 (a CPU never reads 0C, so it
    # reads as "off"). Note: there is NO true blank/off command — the Vevor
    # 0x0F "blank" opcode is ignored by this display (it just shows 15).
    buf = bytearray(65)
    buf[0] = REPORT_ID
    buf[1] = 0x00
    buf[2] = 0x00
    return bytes(buf)


# ---------------------------------------------------------------------------
# Device open — hidapi first, /dev/hidraw fallback
# ---------------------------------------------------------------------------
class HidrawDevice:
    """Minimal /dev/hidraw writer (no hidapi needed)."""
    def __init__(self, path):
        self.path = path
        self.fd = os.open(path, os.O_WRONLY)

    def write(self, data):
        n = os.write(self.fd, data)
        return n

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


def find_hidraw():
    """Return the /dev/hidrawN path for VID:PID, or None."""
    for h in glob.glob("/dev/hidraw*"):
        try:
            with open(os.path.join("/sys", "dev", "hidraw", os.path.basename(h), "device", "idVendor")) as f:
                if f.read().strip().lower() == f"{VID:04x}":
                    with open(os.path.join("/sys", "dev", "hidraw", os.path.basename(h), "device", "idProduct")) as f:
                        if f.read().strip().lower() == f"{PID:04x}":
                            return h
        except OSError:
            continue
    return None


def open_device(hidraw_path=None):
    if _HAS_HID:
        try:
            d = hid.device()
            d.open(VID, PID)
            d.set_nonblocking(1)
            return d
        except Exception as e:
            print(f"[!] hidapi open failed ({e}); trying /dev/hidraw ...", file=sys.stderr)
    path = hidraw_path or find_hidraw()
    if path:
        try:
            return HidrawDevice(path)
        except OSError as e:
            print(f"[!] cannot open {path}: {e}", file=sys.stderr)
    print(f"[!] Cannot open HID {VID:#06x}:{PID:#06x}.", file=sys.stderr)
    print("    Check `lsusb`, and the udev rule in PROTOCOL-csm.md (or run as root).", file=sys.stderr)
    return None


# ---------------------------------------------------------------------------
# Probe mode — send test frames so you can watch the screen react
# ---------------------------------------------------------------------------
def probe(dev, protocol):
    print("Probe: sending test frames. Watch the LCD. Ctrl-C to stop.")
    print("  vevor: full 33-value frame   |   csm: 0x40 header + temp value")
    try:
        i = 0
        while True:
            if protocol == PROTOCOL_CSM:
                # cycle a known value so you can see it change
                val = (i % 100)
                buf = bytearray(65)
                buf[0] = REPORT_ID
                buf[1] = 0x40
                buf[4] = val & 0xFF
                buf[5] = (val >> 8) & 0xFF
                dev.write(bytes(buf))
            else:
                # vevor: send a frame with a recognizable CPU temp = 42.00
                data = [0x00, 0x01, 0x02] + [0] * 33
                data[4 + 0] = 42        # CPU temp int
                data[4 + 1] = 0         # CPU temp frac
                data[4 + 3] = i % 100   # CPU usage (cycling)
                data += [0] * (REPORT_LEN - len(data))
                dev.write(bytes([REPORT_ID]) + bytes(data[:REPORT_LEN]))
            print(f"  sent frame {i} ({protocol})", end="\r", flush=True)
            i += 1
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            # just stop sending — the LCD's watchdog blanks the screen
            dev.close()
        except Exception:
            pass
        print("\nProbe stopped (screen will blank via the LCD watchdog).")


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="CSM heatsink LCD driver (OpenWrt-ready)")
    ap.add_argument("--protocol", choices=[PROTOCOL_VEVOR, PROTOCOL_CSM],
                    default=PROTOCOL_VEVOR, help="wire protocol (default: vevor)")
    ap.add_argument("--hidraw", default=None, help="force a specific /dev/hidrawN")
    ap.add_argument("--refresh", type=float, default=REFRESH_S, help="refresh seconds")
    ap.add_argument("--csm-scale", type=float, default=1.0,
                    help="CSM temp-byte scaling (default 1 = show raw °C; "
                         "the LCD displays byte[2] directly)")
    ap.add_argument("--fahrenheit", action="store_true", help="report in Fahrenheit")
    ap.add_argument("--probe", action="store_true", help="send test frames and exit loop")
    ap.add_argument("--print", action="store_true", help="print values to console")
    ap.add_argument("--no-blank", action="store_true",
                    help="on exit, send a shutdown frame (shows 0) instead of "
                         "letting the LCD's watchdog blank the screen")
    args = ap.parse_args()

    global USE_FAHRENHEIT
    USE_FAHRENHEIT = args.fahrenheit

    print(f"Opening cooler LCD {VID:#06x}:{PID:#06x} (protocol={args.protocol}) ...")
    dev = open_device(args.hidraw)
    if not dev:
        sys.exit(1)
    print("Connected.")

    if args.probe:
        probe(dev, args.protocol)
        return

    sensors = Sensors()
    running = {"on": True}

    def stop(*_):
        running["on"] = False
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    try:
        while running["on"]:
            try:
                if args.protocol == PROTOCOL_CSM:
                    t = sensors.cpu_temp()
                    frame = build_frame_csm(sensors, scale=args.csm_scale)
                    if args.print:
                        print(f"CPU {t:.1f}C -> LCD byte[2]={frame[2]}",
                              end="\r", flush=True)
                else:
                    frame = build_frame_vevor(sensors)
                    if args.print:
                        v = build_value_bytes(sensors)
                        print(f"CPU {v[0]}.{v[1]:02d}C {v[3]}%  "
                              f"{v[31]*100+v[4]}.{v[5]:02d}W  "
                              f"{v[6]*100+v[7]}MHz | "
                              f"GPU {v[10]}.{v[11]:02d}C {v[13]}%  "
                              f"{v[32]*100+v[14]}W  {v[16]*100+v[17]}MHz | "
                              f"fan {v[18]*100+v[19]} | RAM {v[30]}%",
                              end="\r", flush=True)
                dev.write(frame)
            except OSError:
                print("[!] Write failed, reconnecting...", file=sys.stderr)
                try:
                    dev.close()
                except Exception:
                    pass
                # The device disappears for the whole suspend period, so keep
                # retrying until it comes back (or we're asked to stop) rather
                # than giving up and exiting.
                dev = None
                while running["on"]:
                    time.sleep(2.0)
                    dev = open_device(args.hidraw)
                    if dev:
                        print("[+] Reconnected.", file=sys.stderr)
                        break
                if not running["on"] or not dev:
                    break
                continue
            time.sleep(args.refresh)
    finally:
        try:
            if args.no_blank:
                # explicitly show a value on exit instead of blanking
                dev.write(build_shutdown_csm() if args.protocol == PROTOCOL_CSM
                          else build_shutdown_vevor())
            # default: just stop sending — the LCD has a watchdog that blanks
            # the screen when frames stop arriving (no explicit off command)
            dev.close()
        except Exception:
            pass
        print("\nStopped." +
              (" Screen will blank via the LCD watchdog." if not args.no_blank
               else " Showing 0."))


if __name__ == "__main__":
    main()
