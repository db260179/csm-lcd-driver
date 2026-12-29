# CSM LCD Driver

A small Python driver for the **CSM heatsink LCD** — the USB temperature display
that clips onto a CPU cooler. It reads your CPU temperature on Linux and streams
it to the screen so you can watch your CPU temp at a glance.

The display is a USB HID device (`0x5131:0x2007`). It is a **temperature-only**
screen: it shows a single °C value and nothing else. This driver was built by
reverse-engineering the Windows `CSM.exe` app that ships with the hardware and
adapting the open-source [Vevor cooler-lcd-linux](https://github.com/ChaseKeller/cooler-lcd-linux)
driver (kept under [`reference/`](reference/cooler-lcd-linux/)).

**Confirmed working on Fedora 44** with the **Walrus Assassin 90** cooler —
and any modern Linux with a `hidraw` node.

```
 ┌─────────────────────────────┐
 │        4 3 °C               │   ← live CPU temperature
 └─────────────────────────────┘
```

---

## How it works

The LCD reads **byte 2** of a 65-byte HID output report as a single temperature
byte (0–255) and displays it directly in °C. The driver sends:

```
byte[0] = 0x00   # report ID
byte[1] = 0x40   # CSM protocol header
byte[2] = <°C>   # CPU temperature, shown directly
byte[3..64] = 0
```

repeatedly (default: every 1 s). Full reverse-engineering notes are in
[`PROTOCOL-csm.md`](PROTOCOL-csm.md).

---

## Project layout

| File | What it is |
|------|-----------|
| `csm_heatsink_lcd.py` | The driver (Vevor + CSM protocols, probe mode) |
| `install.sh` | One-shot installer for Fedora / Ubuntu / Debian |
| `csm-lcd.service` | systemd unit (template — `install.sh` generates the real one) |
| `99-cooler-lcd.rules` | udev rule so the HID node is world-writable (no root at runtime) |
| `csm-lcd.init` | Optional OpenWrt `/etc/init.d` service (procd) |
| `PROTOCOL-csm.md` | CSM.exe reverse-engineering + the confirmed protocol |
| `reference/cooler-lcd-linux/` | The original Vevor driver this was based on |

---

## Requirements

| Dependency | Purpose | Needed? |
|-----------|---------|---------|
| `python3` | runs the driver | **yes** |
| `hidapi` (Python) | opens the HID device | yes — *or* skip it with `--hidraw` |
| `psutil` | nicer CPU stats | optional (falls back to `/proc`+`/sys`) |
| `pynvml` | NVIDIA GPU temps | optional, only if you have an NVIDIA GPU |

The driver only **reads** `/proc` and `/sys` — no `root` needed to read sensors.
Access to the HID node is handled by the udev rule (or `--hidraw`).

### Packages by distro

**Fedora**
```sh
sudo dnf install python3 python3-hidapi
# if python3-hidapi is not in your repos:
sudo python3 -m pip install --break-system-packages hidapi
```

**Ubuntu / Debian**
```sh
sudo apt-get update
sudo apt-get install python3 python3-hidapi
# if python3-hidapi is not in your repos:
sudo python3 -m pip install --break-system-packages hidapi
```

`install.sh` does all of the above automatically.

---

## Install (recommended)

```sh
git clone git@github.com:db260179/csm-lcd-driver.git
cd csm-lcd-driver
sudo ./install.sh
```

`install.sh` will:
1. Detect your distro and install `python3` + `hidapi`.
2. Find the LCD's `/dev/hidraw` node (USB `0x5131:0x2007`).
3. Install the driver to `/usr/local/bin/csm-lcd`.
4. Install the udev rule (world-writable node → no `sudo` at runtime).
5. Install, enable and start the `csm-lcd` systemd service.

After it finishes, the LCD should show your live CPU temperature.

The script takes a **mode** as its first argument — `install` (default),
`update`, or `uninstall` — plus a few options:

```sh
sudo ./install.sh                 # install (default)
sudo ./install.sh update          # update an existing install from current source
sudo ./install.sh uninstall       # remove driver, udev rule and service

sudo ./install.sh --protocol vevor   # use the Vevor protocol instead of CSM
sudo ./install.sh --no-service       # deps + driver only, no systemd
```

`update` re-copies the driver, udev rule and service from the current source and
restarts the service — and preserves the protocol you originally installed with
unless you override it with `--protocol`.

---

## Manual install (no script)

```sh
# 1. install the dependency
sudo dnf install python3-hidapi        # Fedora
sudo apt-get install python3-hidapi    # Ubuntu/Debian

# 2. find the HID node
grep -l 5131 /sys/class/hidraw/*/device/uevent   # e.g. -> /dev/hidraw7

# 3. run it
python3 csm_heatsink_lcd.py --protocol csm --hidraw /dev/hidraw7 --print
```

The `--print` flag echoes the values to your terminal so you can confirm the
right temperature is being sent.

---

## Usage

```
csm-lcd [options]

  --protocol {vevor,csm}   wire protocol (default: vevor; use csm for this LCD)
  --hidraw /dev/hidrawN    force a specific hidraw node (skips hidapi)
  --refresh SECONDS        poll interval (default 0.2)
  --csm-scale N            CSM temp-byte scaling (default 1 = raw °C)
  --fahrenheit             report temperatures in °F
  --probe                  send a few test frames and exit
  --print                  also print values to the console
```

Run it in the foreground (Ctrl-C to stop):
```sh
csm-lcd --protocol csm --print
```

---

## Service management (systemd)

```sh
systemctl status csm-lcd          # is it running?
systemctl restart csm-lcd         # restart
journalctl -u csm-lcd -f          # watch its log
systemctl disable --now csm-lcd   # stop and disable
```

### Suspend / resume

The LCD's USB device is powered off while the machine is suspended. The
`csm-lcd` service survives suspend (it's just frozen), but when the machine
wakes the driver can be left holding a stale device handle and the screen stays
blank. Two things recover this automatically:

- A **udev rule** (installed by `install.sh`) restarts `csm-lcd` the moment the
  LCD re-enumerates on resume, so the display comes back on its own.
- The driver now **retries forever** if a write fails, instead of giving up and
  exiting, so it also recovers from brief device dropouts.

If the screen is still blank after a resume, `sudo systemctl restart csm-lcd`
brings it back immediately.

---

## Troubleshooting

- **`No HID device found`** — the LCD isn't plugged in, or hidapi can't see it.
  Check `lsusb | grep 5131`, then run with an explicit node:
  `csm-lcd --protocol csm --hidraw /dev/hidraw7`.
- **Screen shows `0`** — the driver isn't sending. Confirm the node is writable
  (`ls -l /dev/hidraw*`) and that the service is running.
- **Wrong temperature** — the CSM byte is raw °C by default. If you changed
  `--csm-scale`, set it back to `1`.
- **Permission denied** — install the udev rule (`sudo ./install.sh`) or run
  with `sudo`.
- **Re-plugging changes the node number** — re-run `sudo ./install.sh` to
  regenerate the service with the new node, or rely on hidapi auto-detect.
- **Blank after suspend/resume** — the udev rule should restart the service
  automatically; if not, `sudo systemctl restart csm-lcd`. Make sure you're on a
  version with the resume hook (`sudo ./install.sh update` to get it).

---

## OpenWrt

The driver also runs on OpenWrt (the original target). Copy
`csm_heatsink_lcd.py` and `csm-lcd.init`, then:
```sh
opkg install python3 python3-pip
python3 -m pip install hidapi
cp csm_heatsink_lcd.py /usr/bin/
cp csm-lcd.init /etc/init.d/csm-lcd && chmod +x /etc/init.d/csm-lcd
/etc/init.d/csm-lcd enable && /etc/init.d/csm-lcd start
```
See the comments in `csm-lcd.init` for the `uci` config options.

---

## License

MIT — see [LICENSE](LICENSE).
