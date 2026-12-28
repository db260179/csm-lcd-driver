# CSM.exe — Reverse-Engineering Findings

What we learned by disassembling `app/CSM.exe` (32-bit PE, imagebase `0x400000`,
`.text` at VA `0x401000`, raw size `0x139000`). This is the Windows app that
ships with the CSM heatsink LCD. It targets the **same USB device** as the Vevor
driver (VID `0x5131`, PID `0x2007`, 65-byte HID output reports) but uses a
**different report encoding**.

## ✅ CONFIRMED on hardware (Fedora 44, 2026-12-28)

The CSM LCD is a **temperature-only display**. It reads **`report[2]`** as a
single temperature byte and shows it directly in °C. Verified live:

| sent `report[2]` | LCD showed |
|------------------|------------|
| `0x01` (1)       | `1`        |
| `0x00` (0)       | `0`        |
| `43`             | `43C`      |

Working frame (65 bytes):

```
byte[0] = 0x00   # report ID
byte[1] = 0x40   # CSM header
byte[2] = <°C>   # temperature, single byte 0..255, shown directly
byte[3..64] = 0  # ignored by the display
```

Send it repeatedly (the Windows app loops every 1000 ms). The Vevor
`0x00/0x01/0x02` frame is *also* accepted by this display, but it only shows the
byte at `report[2]` — so the Vevor 33-value layout is effectively ignored and
the display just shows whatever happens to be in `report[2]`.

The driver's `--protocol csm` mode now emits exactly this frame with
`--csm-scale 1` (default), so the LCD tracks the live CPU temperature.

## App structure

- MFC app (`CMultiDocTemplate`, `CMFCAutoHideBar`) with a `CScreenWnd` (the LCD).
- Links `hidapi.dll` (`hid_open`, `hid_write`, `hid_exit`) for USB HID.
- Links `cpuidsdk.dll` / `cpuidsdk64.dll` (CPUID SDK) to read CPU/GPU temps,
  fan speeds, voltages — the same sensor data the Vevor app shows.
- A worker thread loops every **1000 ms** (`Sleep(0x3e8)`), guarded by a
  critical section, reading sensor floats, converting them, and sending a report.

## Key functions (VA)

| VA        | Role |
|-----------|------|
| `0x40bea0` | HID send function (builds + writes the 65-byte report) |
| `0x40bf40` | Report-builder state machine (cycles 12 channels) |
| `0x40ae53` | Caller loop (reads 10 sensor floats, converts, sends, sleeps 1 s) |
| `0x40c0b0` | Per-channel data builder (called by the state machine) |
| `0x513f10` | float → int converter (`cvttsd2si` or `fistp`) |
| `0x510960` | MSVC `memset` |

## The send function (`0x40bea0`) — confirmed from raw bytes

Verified byte-for-byte at `0x40bee4..0x40bf21`:

```
push 0x3f ; push 0 ; lea eax,[esp+9] ; call memset   ; zero report[1..63]
mov  byte [esp+0x10], 0                            ; report[2] = 0
mov  cl, [esp+0x58]  ; mov [esp+0x12], cl          ; report[8] = cl
mov  dl, [esp+0x5c]  ; mov [esp+0x1f], dl          ; report[3] = dl
push 0x41 ; lea ecx,[esp+0x14]                      ; data ptr = report[0], len = 65
mov  eax, ebx ; sar eax, 8                          ; report[4] = ebx >> 8
push ecx ; push esi                                 ; hid_write(handle, report, 0x41)
mov  byte [esp+0x1d], 0x40                          ; report[1] = 0x40
mov  [esp+0x20], al ; mov [esp+0x21], bl            ; report[4] = al, report[5] = bl
call hid_write
```

So the send function itself sets:

| byte | value |
|------|-------|
| `report[0]`  | `0x00` (report ID) |
| `report[1]`  | `0x40` (header — the CSM opcode) |
| `report[2]`  | `0x00` |
| `report[3]`  | a status/flag byte (passed in from the caller) |
| `report[4..5]`| a 16-bit value, little-endian (from `ebx`) |
| `report[6]`  | `0x00` |
| `report[8]`  | a status/flag byte (passed in from the caller) |
| `report[21..64]` | `0x00` (zeroed by memset) |

`report[7]` and `report[9..20]` are **not** written by the send function — the
buffer sits at `caller_esp - 0x50`, i.e. it overlaps the *caller's* stack frame,
so those bytes carry the caller's local data (the state machine's output).

## Temperature conversion

Constants in `.rdata`: `0x565a18 = 1.8`, `0x565a10 = 32.0`. A helper does
`fmul [1.8]` then `fadd [32.0]` → **`F = C × 1.8 + 32`**. The app converts
temperatures between °C and °F before sending.

## Differences from the Vevor protocol

| | Vevor (`PC Monitoring.exe`) | CSM (`CSM.exe`) |
|---|---|---|
| header `report[1]` | `0x00` | `0x40` |
| opcode `report[2]`  | `0x01` | `0x00` |
| sub-opcode `report[3]` | `0x02` | status byte |
| values | 33 decimal-split bytes at `report[4..36]` | 16-bit value at `report[4..5]` + status bytes |
| cadence | 200 ms | 1000 ms |
| structure | single flat frame | state machine cycling 12 channels |

The CSM LCD appears to be a **simpler display** (fewer fields, one 16-bit value
per report, cycled over time) than the Vevor all-in-one monitor.

## What's verified vs. unverified

**Verified** (from disassembly + raw bytes + live hardware test):
- Same device: VID `0x5131`, PID `0x2007`, 65-byte reports.
- `report[1] = 0x40` (CSM header), 1000 ms loop cadence.
- **`report[2]` is the temperature byte, shown directly in °C (0..255).**
- The display is temperature-only; other report bytes are not rendered.
- The Vevor `0x00/0x01/0x02` frame is also accepted (the display reads
  `report[2]` regardless of the header).

**Unverified / working hypotheses** (from disassembly only, not confirmed on HW):
- The exact meaning of `report[3]` / `report[8]` (data-valid? device-ready?).
- The role of the 16-bit value at `report[4..5]` (the display ignores it).
- The full role of `report[7]` and `report[9..20]` (caller stack data).

## Run it (Fedora 44 / any Linux)

1. Plug in the LCD, confirm `lsusb` shows `5131:2007`.
2. Find the hidraw node (this machine: `/dev/hidraw7`):
   `grep -l 5131 /sys/class/hidraw/*/device/uevent` → the node is
   `/dev/hidraw<that number>`.
3. Run the CSM protocol (the confirmed one):
   `python3 csm_heatsink_lcd.py --protocol csm --hidraw /dev/hidraw7`
   (add `--print` to watch the values in the console).
4. The LCD shows the live CPU temperature in °C. `--csm-scale 1` is the default
   (raw °C); only change it if you want a different unit.
5. To see the HID descriptor: `lsusb -v -d 5131:2007`.

## udev rule (no-root access)

`/etc/udev/rules.d/99-cooler-lcd.rules`:
```
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="5131", ATTRS{idProduct}=="2007", MODE="0666", TAG+="uaccess"
KERNEL=="hidraw*", ATTRS{idVendor}=="5131", ATTRS{idProduct}=="2007", MODE="0666"
```
On OpenWrt (no udev), ensure the `hidraw` node is world-writable, e.g. in
`/etc/rc.local` or a hotplug script:
```sh
chmod 666 /dev/hidraw*
```
then run the driver with `--hidraw /dev/hidrawN` (pick N from
`ls -l /sys/class/hidraw/`).
