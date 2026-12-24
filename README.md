# EZVIZ RS2 Local Control (Zero Cloud)

[![Validate](https://github.com/Rinascimento-Digitale/ezviz-rs2-local/actions/workflows/validate.yml/badge.svg)](https://github.com/Rinascimento-Digitale/ezviz-rs2-local/actions/workflows/validate.yml)
[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Rinascimento-Digitale&repository=ezviz-rs2-local&category=integration)

Run an EZVIZ RS2 robot vacuum (`CS-RS2-TWT2`) **100% locally on your LAN**,
with internet access completely blocked at the router, and integrate it into
**Home Assistant** via native MQTT Discovery — including live map rendering,
room cleaning, and rectangular zone cleaning.

This is an **unofficial, independent interoperability project** for hardware
you own, not affiliated with, endorsed by, or sponsored by EZVIZ or Hikvision.
All trademarks belong to their respective owners. It uses only the serial
number and 6-letter verification code printed on the label underneath your own
robot — no EZVIZ account, password, or cloud token is ever used.

> **Security note:** Because the robot's original protocol uses a fixed AES-GCM
> nonce and fixed AES-CBC IV, run this server **only on a trusted/isolated
> local network** and never expose ports `8666` or `8820` to the internet.

## Features

- **Zero-cloud LBS + DAS/MQTT server** (`ezviz_local/server.py`): completes the
  full `secp384r1` ECDH + AES-128-GCM handshake locally, issues its own session
  key, and handles the encrypted MQTT 3.1.1 link.
- **Home Assistant MQTT Discovery bridge** (`ezviz_local/ha_bridge.py`):
  - `vacuum` entity: `start`, `pause`, `stop`, `return_to_base`, `fan_speed`,
    and `send_command` (`app_segment_clean` / `app_zoned_clean` for Lovelace
    map cards)
  - `camera` entities:
    - **Live Map**: live PNG map (`ezviz_local/map_render.py`) with room
      polygons, cleaning path, charger, robot heading, and `calibration_points`
      compatible with **Xiaomi Vacuum Map Card**
    - **Front Camera**: live HEVC video stream and on-demand JPEG snapshots
      directly from the robot's local HCNetSDK port (`TCP 8000`) using only
      `admin` + verification code (zero cloud)
  - `select` entities: cleaning mode (`sweep`, `mop`, `sweepAndMop`,
    `sweepThenMop`) and water level (`low`, `middle`, `high`)
  - `switch` entities: station child lock, carpet detection, carpet boost,
    pet mode, do not disturb
  - `number` entities: voice volume, cleaning passes (1–3), mop wash interval,
    mop drying time
  - `button` entities: wash mop / stop mop wash, dry mop / stop mop dry, plus
    dynamic per-room clean buttons as rooms are reported by the robot
  - `sensor` & `binary_sensor` entities: battery, current task, mop status,
    human-readable last error, task duration, total mop washes/loads/unloads,
    Wi-Fi signal, eMMC health, consumables remaining %, on base station, charging
- **Docker Compose ready**: [Dockerfile](Dockerfile),
  [compose.example.yaml](compose.example.yaml), [.env.example](.env.example).

## How the protocol works

On boot, the RS2 queries hard-coded DNS **`223.5.5.5`** for
`litedev.eu.ezvizlife.com`, connects to **LBS** on TCP **8666**, and is
redirected to **DAS** (encrypted MQTT 3.1.1) on TCP **8820**.

```text
legacy_sharekey = MD5_UPPER(MD5_UPPER(MD5_UPPER(vcode + serial) + "www.88075998.com"))
ecdh_sharekey   = PBKDF2_SHA256(legacy_sharekey, "www.88075998.com", iterations=3, dklen=32)
                  -> uppercase hex[10:26]  (16 ASCII bytes)
master_key      = MD5_UPPER(ECDH_secp384r1(our_priv, robot_pub))[:16]
session_key     = 16 ASCII uppercase hex chars issued by the local LBS
```

- **ECDH_Req (`0x1A`) / ECDH_Rsp (`0x2A`)**: 97-byte uncompressed `secp384r1`
  public key encrypted with **AES-128-GCM** (`ecdh_sharekey`, fixed 12-byte
  nonce `"012345" + 6 NULs`, wire layout `tag[16] + ct[97]`).
- **ECDH Renewal (`0x42` / `0x62`)**: 32-byte `DevID` + 16-byte `session_key`
  wrapped with `AES-128-GCM(master_key)`, authenticated with 48-byte
  `HMAC-SHA384(master_key, SHA384(serial))`.
- **DAS Redirect (`0xA0` / `0xB0`) & MQTT payloads**: AES-128-CBC
  (`session_key`, fixed IV `"01234567" + 8 NULs`).
- **IoT topics**:
  - Shadow reports / writes: `/iot/<serial>/global/0-SweepingRobot/basic/shadow/{report,set}`
  - Service calls: `/iot/<serial>/global/0-SweepingRobot/model/service/operate/<domain>/<identifier>`
    with `{"method": "operate", "data": {...}}`
  - Live map pushes: `/iot/<serial>/global/0-SweepingRobot/model/service/query/SweeperMapMgr/{ReportMap,ReportPath,ReportRoomOutline}`

## Installation

### Option 1: Home Assistant Marketplace / HACS (recommended)

1. Open **Settings → Marketplace** (or **HACS → Integrations** on older HA versions).
2. Choose **Add from link / Custom repository** and paste:
   `https://github.com/Rinascimento-Digitale/ezviz-rs2-local` (category: **Integration**).
3. Install **EZVIZ RS2 Local** and restart Home Assistant.
4. Go to **Settings → Devices & services → Add integration → EZVIZ RS2 Local** and enter:
   - Your robot's **Serial** (9 characters) and **Verification code** (6 characters) from the label underneath the robot
   - Your **Home Assistant LAN IP** (the integration runs the local LBS + DAS server on TCP `8666` and `8820` directly inside Home Assistant — no external MQTT broker or extra container needed)
5. Add the router DNS/firewall rules below pointing `litedev.eu.ezvizlife.com` to your Home Assistant IP.

Services registered in Home Assistant:
- `ezviz_rs2_local.clean_rooms` (`room_ids: [64, 75]`)
- `ezviz_rs2_local.clean_zones` (`zones: [[x1, y1, x2, y2]]`, `fan_mode`, `water_quantity`, `clean_times`)
- `ezviz_rs2_local.clean_spot` (`point_x`, `point_y`, `radius`, `fan_mode`, `water_quantity`, `clean_times`)

### Option 2: Standalone Docker Compose + MQTT Discovery

```bash
cp .env.example .env
cp compose.example.yaml compose.yaml
# Edit .env with your robot's serial, verification code, LAN IP, and MQTT broker
docker compose up -d --build
```

## Router setup (example: MikroTik RouterOS)

Because the robot hard-codes DNS `223.5.5.5`, intercept its DNS queries on the
router, resolve `litedev.eu.ezvizlife.com` to your local server IP, and drop
all WAN traffic from the robot:

```rsc
/ip dns static add name=litedev.eu.ezvizlife.com address=<SERVER_IP> comment=rs2-dns
/ip firewall nat add chain=dstnat src-address=<ROBOT_IP> protocol=udp dst-port=53 \
    action=redirect to-ports=53 comment=rs2-dns-nat
/ip firewall filter add chain=forward place-before=0 src-address=<ROBOT_IP> \
    out-interface-list=WAN action=drop comment=rs2-block-wan
```

Undo (instant return to cloud):
```rsc
/ip firewall filter remove [find comment~"rs2-"]
/ip firewall nat remove [find comment~"rs2-"]
/ip dns static remove [find comment~"rs2-"]
```

## Room & Zone cleaning via MQTT

- **Clean rooms**: publish `[64, 67]` (or `"64,67"`) to `ezviz_rs2/<SERIAL>/clean_rooms`
- **Clean zones**: publish `[[x1, y1, x2, y2]]` (or `{"zones": [[x1,y1,x2,y2]], "fan_mode": "strong", "water_quantity": "high", "clean_times": 2}`) to `ezviz_rs2/<SERIAL>/clean_zones`
- **Xiaomi Vacuum Map Card**: point the card at `vacuum.ezviz_rs2_<serial>` and `camera.ezviz_rs2_<serial>_live_map` (which exposes `calibration_points` and `rooms`).

## Tests

```bash
python3 -m pytest -v
```

## License

MIT — see [LICENSE](LICENSE).
