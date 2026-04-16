# Dyson Lamps — Home Assistant integration

Locally controls Dyson BLE-only lamps (Lightcycle Desk, Solarcycle Morph
Floor, and other type-552 products) without going through Dyson's cloud
for day-to-day operation. Cloud is only touched once, at setup time, to
retrieve each lamp's Long Term Key (LTK).

## Supported lamps

Any Dyson lamp that Dyson Cloud returns with `connection_category=lecOnly`
and `type=552`. Verified models:

- Solarcycle Morph Floor (model `CF06`)
- Lightcycle Desk (model `CD04`)

## Entities created per lamp

- **Light** — on/off, brightness (0–100%), colour temperature (2700–6500 K).
- **Sensor: Output** — current measured output in lumens (diagnostic).

Deliberately omitted (v0.1 scope): the three auto-mode toggles (Lightcycle /
Motion / Ambient). They live on the lamp's command-bus RPC layer and added
meaningful complexity. Users can still control those via the lamp's
physical buttons or MyDyson. A later release may add them back as switch
entities.

## Requirements

- Home Assistant 2024.4 or newer.
- A **Bluetooth adapter** on the HA host, OR one or more
  [ESPHome Bluetooth proxies](https://esphome.io/components/bluetooth_proxy.html)
  within range of each lamp. The integration uses HA's bluetooth abstraction
  so local + proxy BLE are interchangeable.
- A Dyson account with your lamps already paired. Pair via MyDyson first
  (NFC tap + flashing-button), then add them to HA here.

## Installation

### HACS (recommended)

1. Open HACS → **⋮** → **Custom repositories**.
2. Add `https://github.com/alax/ha-dyson-lamps` with category
   **Integration**.
3. Find "Dyson Lamps" in HACS and install it.
4. Restart Home Assistant.
5. **Settings → Devices & Services → Add Integration → "Dyson Lamps"**.
6. Enter your Dyson account email, password, and 2-letter country code.
7. Dyson will email you a one-time code — enter it on the next screen.
8. HA will fetch your lamps and set them up automatically.

### Manual

1. Copy `custom_components/dyson_lamps/` into your HA config directory at
   `config/custom_components/dyson_lamps/`.
2. Restart Home Assistant and follow steps 5–8 above.

## Design notes

- **Connect-on-demand.** The lamp's BLE stack only accepts one central at a
  time. If HA held the connection permanently, MyDyson would stop working.
  So this integration connects, auths, runs your command, reads state, and
  disconnects — all on each HA action. Polling cadence is gentle (2 min).
- **Manual writes cancel auto modes.** Writing brightness or colour temp
  directly implicitly disables any active Lightcycle/Motion/Ambient mode.
  This matches MyDyson's behavior. If you run a HA automation that sets
  brightness every N minutes, Lightcycle won't "stick" on your lamp.

## Known limitations

- **No auto-mode toggles yet** — see "Deliberately omitted" above.
- **No OTA/firmware update control.** Out of scope.
- **No push state sync.** State is polled every 2 min and refreshed
  immediately after any HA-initiated command. Changes made on the lamp
  itself or via MyDyson will take up to 2 min to reflect in HA.

## Disclaimer

This project is an independent, unofficial integration. It is not
affiliated with, endorsed by, or sponsored by Dyson Ltd. "Dyson" and the
Dyson wordmark are trademarks of Dyson Ltd., used here only to identify
the products this integration controls.
