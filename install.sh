#!/usr/bin/env bash
#
# install.sh — install / update / uninstall the CSM heatsink LCD driver
#              on Fedora / Ubuntu / Debian
#
# What it does:
#   1. Detects your distro (Fedora, Ubuntu, Debian)
#   2. Installs the Python + hidapi dependency
#   3. Finds the /dev/hidraw node for the LCD (USB 0x5131:0x2007)
#   4. Installs the driver to /usr/local/bin/csm-lcd
#   5. Installs a udev rule so the node is world-writable (no root needed at runtime)
#   6. Installs + enables + starts a systemd service
#
# Usage:
#   sudo ./install.sh [MODE] [OPTIONS]
#
# Modes:
#   install      Full install (default)
#   update       Re-install from current source (refreshes driver, udev rule, service)
#   uninstall    Remove driver, udev rule, and service
#
# Options:
#   --protocol P   Protocol: csm (default) or vevor
#   --no-service   Skip the systemd service
#   -h, --help     Show help
#
set -euo pipefail

# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------
MODE="install"
PROTOCOL="csm"
PROTOCOL_SET=0
INSTALL_SERVICE=1
VID_PID="5131:2007"
DRIVER_NAME="csm-lcd"
INSTALL_DIR="/usr/local/bin"
SERVICE_FILE="/etc/systemd/system/csm-lcd.service"
UDEV_RULE="/etc/udev/rules.d/99-cooler-lcd.rules"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DRIVER_SRC="$SRC_DIR/csm_heatsink_lcd.py"
UDEV_SRC="$SRC_DIR/99-cooler-lcd.rules"

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
log()  { printf '\033[1;32m[install]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[warn]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[error]\033[0m %s\n' "$*" >&2; exit 1; }
SUDO=""
[[ $EUID -ne 0 ]] && SUDO="sudo"

usage() {
  cat <<'EOF'
CSM heatsink LCD driver installer (Fedora / Ubuntu / Debian)

Usage:
  sudo ./install.sh [MODE] [OPTIONS]

Modes:
  install      Full install (default): deps + driver + udev rule + systemd service
  update       Re-install from current source (refreshes driver, udev rule, service)
  uninstall    Remove driver, udev rule, and service

Options:
  --protocol P   Protocol to use: csm (default) or vevor
  --no-service   Skip the systemd service (deps + driver + udev only)
  -h, --help     Show this help

Examples:
  sudo ./install.sh                     # install with defaults (csm)
  sudo ./install.sh update              # update an existing install
  sudo ./install.sh uninstall           # remove everything
  sudo ./install.sh --protocol vevor    # install using the Vevor protocol
EOF
  exit 0
}

# ---------------------------------------------------------------------------
# parse args
# ---------------------------------------------------------------------------
while [[ $# -gt 0 ]]; do
  case "$1" in
    install)       MODE="install"; shift ;;
    update)        MODE="update"; shift ;;
    uninstall)     MODE="uninstall"; shift ;;
    --uninstall)   MODE="uninstall"; shift ;;   # backward-compatible alias
    --protocol)    PROTOCOL="${2:?}"; PROTOCOL_SET=1; shift 2 ;;
    --no-service)  INSTALL_SERVICE=0; shift ;;
    -h|--help)     usage ;;
    -*)            die "unknown option: $1 (see --help)" ;;
    *)             die "unknown mode: $1 (expected install | update | uninstall; see --help)" ;;
  esac
done

# ---------------------------------------------------------------------------
# uninstall (no distro detection needed)
# ---------------------------------------------------------------------------
if [[ $MODE == "uninstall" ]]; then
  log "uninstalling..."
  $SUDO systemctl disable --now csm-lcd 2>/dev/null || true
  $SUDO rm -f "$SERVICE_FILE" "$INSTALL_DIR/$DRIVER_NAME" "$UDEV_RULE"
  $SUDO systemctl daemon-reload 2>/dev/null || true
  $SUDO udevadm control --reload 2>/dev/null || true
  log "done. (Python packages are left in place.)"
  exit 0
fi

# ---------------------------------------------------------------------------
# update: preserve the installed protocol unless the user overrode it
# ---------------------------------------------------------------------------
if [[ $MODE == "update" && $PROTOCOL_SET -eq 0 && -f "$SERVICE_FILE" ]]; then
  existing="$(grep -oE -- '--protocol [a-z]+' "$SERVICE_FILE" 2>/dev/null | awk '{print $2}' | head -1)"
  if [[ -n "$existing" ]]; then
    log "preserving installed protocol: $existing"
    PROTOCOL="$existing"
  fi
fi

ACTION="install"
[[ $MODE == "update" ]] && ACTION="update"

# ---------------------------------------------------------------------------
# distro detection
# ---------------------------------------------------------------------------
DISTRO=""
[[ -f /etc/os-release ]] && . /etc/os-release
DISTRO="${ID:-unknown}"
case "$DISTRO" in
  fedora)   PKG="dnf" ;;
  ubuntu)   PKG="apt" ;;
  debian)   PKG="apt" ;;
  *)        PKG="" ; warn "unrecognised distro '$DISTRO' — will rely on pip" ;;
esac
log "mode: $ACTION | distro: $DISTRO (package manager: ${PKG:-none})"

# ---------------------------------------------------------------------------
# sanity checks
# ---------------------------------------------------------------------------
[[ -f "$DRIVER_SRC" ]] || die "driver not found at $DRIVER_SRC"
command -v python3 >/dev/null || die "python3 not found — install it first"
log "python: $(python3 --version)"

# ---------------------------------------------------------------------------
# 1. install dependencies (python3 + hidapi)
# ---------------------------------------------------------------------------
install_deps() {
  # python3 is already checked above; install it via the distro pkg manager if missing
  if ! command -v python3 >/dev/null; then
    [[ -n "$PKG" ]] && $SUDO "$PKG" install -y python3
  fi

  # hidapi: prefer the distro package, fall back to pip
  if python3 -c "import hid" >/dev/null 2>&1; then
    log "hidapi already importable — skipping"
    return 0
  fi

  log "installing hidapi..."
  local ok=0
  if [[ "$PKG" == "dnf" ]]; then
    $SUDO dnf install -y python3-hidapi 2>/dev/null && ok=1
  elif [[ "$PKG" == "apt" ]]; then
    $SUDO apt-get update -y >/dev/null 2>&1 || true
    $SUDO apt-get install -y python3-hidapi 2>/dev/null && ok=1
  fi

  if [[ $ok -ne 1 ]]; then
    warn "distro package unavailable — trying pip"
    # PEP 668 (externally-managed) distros need the flag; try with it, then without
    $SUDO python3 -m pip install --break-system-packages hidapi 2>/dev/null \
      || $SUDO python3 -m pip install hidapi 2>/dev/null \
      || python3 -m pip install --user hidapi \
      || die "could not install hidapi (tried distro pkg + pip)"
  fi

  python3 -c "import hid" >/dev/null 2>&1 \
    && log "hidapi OK" \
    || die "hidapi still not importable after install"
}
install_deps

# ---------------------------------------------------------------------------
# 2. find the hidraw node for 0x5131:0x2007
# ---------------------------------------------------------------------------
find_node() {
  local node=""
  for dev in /sys/class/hidraw/hidraw*; do
    [[ -e "$dev" ]] || continue
    if grep -q "HID_ID=0003:0000${VID_PID}" "$dev/device/uevent" 2>/dev/null; then
      node="/dev/$(basename "$dev")"
      break
    fi
  done
  printf '%s' "$node"
}

HIDRAW_NODE="$(find_node)"
if [[ -n "$HIDRAW_NODE" ]]; then
  log "found LCD at $HIDRAW_NODE"
else
  warn "no /dev/hidraw node for $VID_PID found yet."
  warn "The driver will use hidapi auto-detect at runtime. Plug in the LCD and re-run if needed."
fi

# ---------------------------------------------------------------------------
# 3. install the driver
# ---------------------------------------------------------------------------
log "$ACTION-ing driver to $INSTALL_DIR/$DRIVER_NAME"
$SUDO install -m 0755 "$DRIVER_SRC" "$INSTALL_DIR/$DRIVER_NAME"

# ---------------------------------------------------------------------------
# 4. install the udev rule (world-writable node, no root at runtime)
# ---------------------------------------------------------------------------
if [[ -n "$PKG" && "$PKG" != "" ]] || [[ -d /etc/udev ]]; then
  if [[ -f "$UDEV_SRC" ]]; then
    log "installing udev rule -> $UDEV_RULE"
    $SUDO install -m 0644 "$UDEV_SRC" "$UDEV_RULE"
    $SUDO udevadm control --reload 2>/dev/null || true
    $SUDO udevadm trigger 2>/dev/null || true
  fi
fi

# ---------------------------------------------------------------------------
# 5. install + enable + start the systemd service
# ---------------------------------------------------------------------------
if [[ $INSTALL_SERVICE -eq 1 ]]; then
  log "installing systemd service -> $SERVICE_FILE"
  # pick the ExecStart line: use the detected node if we have one, else hidapi auto-detect
  if [[ -n "$HIDRAW_NODE" ]]; then
    EXEC_START="$INSTALL_DIR/$DRIVER_NAME --protocol $PROTOCOL --hidraw $HIDRAW_NODE --refresh 1"
  else
    EXEC_START="$INSTALL_DIR/$DRIVER_NAME --protocol $PROTOCOL --refresh 1"
  fi
  $SUDO tee "$SERVICE_FILE" >/dev/null <<EOF
[Unit]
Description=CSM heatsink LCD temperature driver
After=multi-user.target

[Service]
Type=simple
ExecStart=$EXEC_START
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
  $SUDO systemctl daemon-reload
  $SUDO systemctl enable csm-lcd
  $SUDO systemctl restart csm-lcd
  sleep 1
  if $SUDO systemctl is-active --quiet csm-lcd; then
    log "service is running"
  else
    warn "service failed to start — check: journalctl -u csm-lcd -n 30"
  fi
fi

# ---------------------------------------------------------------------------
# summary
# ---------------------------------------------------------------------------
echo
log "---- $ACTION done ----"
log "driver:    $INSTALL_DIR/$DRIVER_NAME"
[[ -n "$HIDRAW_NODE" ]] && log "device:    $HIDRAW_NODE"
[[ $INSTALL_SERVICE -eq 1 ]] && log "service:   csm-lcd (systemctl status csm-lcd)"
echo
log "Quick test (run in a terminal, Ctrl-C to stop):"
echo "    $INSTALL_DIR/$DRIVER_NAME --protocol $PROTOCOL --print"
[[ -n "$HIDRAW_NODE" ]] && echo "    $INSTALL_DIR/$DRIVER_NAME --protocol $PROTOCOL --hidraw $HIDRAW_NODE --print"
echo
log "The LCD should now show the live CPU temperature in °C."
