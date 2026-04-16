"""Constants for the Dyson Lightcycle BLE integration.

Sourced from the reverse-engineered protocol; see the repo's `protocol/`
directory for the full spec. This v0.1 integration only exposes the
standard light surface (power / brightness / colour temp) plus a lumens
sensor. The command-bus RPC layer and the three auto-mode toggles
(Lightcycle / Motion / Ambient) are intentionally omitted to keep the
integration simple; users can still control those via the lamp's physical
buttons or MyDyson.
"""

from __future__ import annotations

DOMAIN = "dyson_lamps"

# --- Cloud ---
API_AUTH_CODE = "80541406"  # Hardcoded in MyDyson APK (class C35406s8)
HKDF_INFO = b"USER_AUTH_AES\x00\x00\x00"
AES_KEY_LEN = 16

# --- BLE service + characteristic UUIDs (format-built at runtime by Dyson) ---
DYSON_UUID_BASE = "2dd1{suffix}-1c37-452d-8979-d1b4a787d0a4"


def _uuid(suffix: str) -> str:
    return DYSON_UUID_BASE.format(suffix=suffix)


SERVICE_AUTH = _uuid("0010")
CHAR_AUTH = _uuid("0011")
CHAR_AUTH_STATUS = _uuid("0013")
CHAR_CMD_BUS = _uuid("0021")

SERVICE_STATE_552 = _uuid("fff0")
CHAR_BRIGHTNESS_OUTPUT = _uuid("1000")
CHAR_COLOUR_TEMP = _uuid("1001")
CHAR_PRODUCT_ON = _uuid("1005")
CHAR_BRIGHTNESS_LUMENS = _uuid("1009")

# --- Auth-channel message types ---
MSG_REQUEST_IDENTITY = 0x0A
MSG_IDENTITY_RESPONSE = 0x0B
MSG_PAYLOAD_A = 0x06
MSG_PAYLOAD_B = 0x07
MSG_PAYLOAD_C = 0x08
MSG_AUTH_COMPLETE = 0x26

# --- Colour-temp range (clamped by the lamp firmware) ---
MIN_KELVIN = 2700
MAX_KELVIN = 6500

# --- Brightness: we expose HA 0–255 but the lamp expects 0–100 ---
MAX_BRIGHTNESS_PCT = 100
MAX_BRIGHTNESS_HA = 255

# --- Config entry keys ---
CONF_EMAIL = "email"
CONF_COUNTRY = "country"
CONF_ACCOUNT_UUID = "account_uuid"
CONF_LAMPS = "lamps"  # list of {serial, name, model, ltk_hex, aes_key_hex}

# --- Poll cadence ---
# Connect-on-demand design: we only poll when something might have changed.
# Under normal use, state updates come from user commands via HA itself.
STATE_POLL_INTERVAL_SECONDS = 120
