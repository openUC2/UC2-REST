<p align="center">
  <img src="https://raw.githubusercontent.com/bionanoimaging/UC2-GIT/master/IMAGES/UC2_logo_text.png" width="320" alt="UC2 logo">
</p>

# UC2‑Python Client

Python interface to the **UC2 REST** micro‑controller firmware — control motors, lasers, LED matrices, galvos and more over a USB cable.

## Highlights

- **One board, or a whole microscope**: a CAN master passes the commands on to the boards behind it.
- **Rich device model**: every hardware block is a Python object with high‑level helpers (e.g. `motor.move`, `led.setPattern`, `laser.set_laser`).
- **No guessing**: every command returns after the board has answered, a move tells how it ended, and what the board refuses is an exception that says why.
- **Callbacks** for what happens at the microscope: gamepad, emergency stop, camera triggers. An `asyncio` client is in `uc2rest.aio`.
- **LGPL‑3.0‑or‑later** license – use it in academic and commercial projects.

## Installation

```bash
pip install uc2-rest          # latest release
# or for the bleeding‑edge version
pip install git+https://github.com/openUC2/UC2-REST.git
```

Dependencies (`numpy`, `pyserial`) are resolved automatically.

## Quick start

```python
import uc2rest

esp = uc2rest.UC2Client(serialport="/dev/ttyUSB0", baudrate=921600)    # Windows: "COM3"

# LED matrix: switch all pixels on at half intensity
esp.led.setAll(True, intensity=(128, 128, 128))

# X and Y together to a place in µm, then Z up by 5 µm
esp.motor.setup_motor("X", stepSize=0.3125)                 # µm per step
esp.motor.setup_motor("Y", stepSize=0.3125, direction=-1)   # this one is wired the other way round
esp.motor.setup_motor("Z", stepSize=0.3125)
esp.motor.move({"X": 1000, "Y": 500}, speed=20000)          # steps/s; waits for the end
move = esp.motor.move({"Z": 5}, absolute=False, wait=False)
print(esp.motor.state("Z"))                                 # where it is now
print(move.wait())                                          # "reached", "stopped", "limit", ...
esp.motor.stop()                                            # from any thread, at any time

# Turn the green laser on
esp.laser.set_laser(channel="G", value=255)
```

## Connecting

`UC2Client` returns connected, or raises:

| It finds | It does |
|---|---|
| the named port cannot be opened, or nothing answers there within 5 s | `NoAnswer`. It never takes another port instead |
| no port was named (`None` or `"auto"`) | takes the first USB serial port with a UC2 board. `device_id="..."` picks one by its USB serial number, `requireMaster=True` only a CAN master |
| a board with firmware that speaks another protocol | `FirmwareMismatch`: the text says what is on the board and how to flash the firmware that fits |
| a board on the CAN bus with such firmware | connects and lists it in `esp.outdated_nodes`; its motors do not run until `esp.canota` or ImSwitch has updated it |

The baud rate is 921600 for a FRAME master and the CAN HAT, 115200 for most other boards.

Commands raise `Refused` when the board does not do it (`.error` is one word such as `busy` or `limit`)
and `NoAnswer` when it does not answer. What goes over the cable is described in
`DOCS/SERIAL_PROTOCOL.md` of the firmware, <https://github.com/youseetoo/uc2-esp32>.

Without a board: `UC2Client(serialport="mock")` talks to a simulated one. Tests set one up and look into
it, see `uc2rest/simulated.py` and `tests/`.

## Testing a board

Plug in a CAN HAT or a UC2 v4 board (with or without its CAN firmware), close ImSwitch, and run

```bash
python -m unittest -v uc2rest.boardtest
```

It finds the board and compares its replies with the expected ones: who it is, what it refuses, moves,
Stop, a scan, LEDs, lasers, inputs, the CAN bus and a restart, in under a minute. Every motor goes 32
steps there and back; lasers stay off. To flash an image first (`pip install esptool`), and to turn
each motor once on the bench:

```bash
UC2_FLASH=esp32_UC2_4_merged.bin UC2_STEPS=3200 python -m unittest -v uc2rest.boardtest
```

All settings are at the top of `uc2rest/boardtest.py`.

## Supported modules (automatically attached to `UC2Client`)

| Object          | Purpose                               | Example method(s)                    |
|-----------------|---------------------------------------|--------------------------------------|
| `motor`         | Stage, focus, filter wheel            | `move`, `jog`, `stop`, `home`, `scan`, `state` |
| `led`           | 8×8 RGB LED matrix                    | `setPattern`, `send_LEDMatrix_rings` |
| `get_led(node)` | further LED boards on the CAN bus     | as `led`, e.g. `get_led(31, Nx=41, Ny=1)` |
| `laser`         | 3‑channel RGB or IR lasers            | `set_laser`, `set_servo`             |
| `galvo`         | Analogue DAC & 2‑axis scanner         | `set_galvo_scan`, `set_circle`       |
| `gripper`       | Micro‑gripper (servo)                 | `open`, `close`                      |
| `objective`     | Piezo objective positioner            | `move`, `calibrate`                  |
| `temperature`   | NTC digital temperature sensor        | `get_temperature`                    |
| `can`           | Boards on the CAN bus                 | `scan`, `reboot_remote`              |
| `canota`        | Their firmware updates                | `start_can_streaming_ota`            |
| `state`         | Firmware, power, emergency stop       | `get_state`, `get_estop`             |
| `analog`        | Analogue inputs                       | `get_analog`                         |
| `digitalout`    | GPIO (TTL) outputs                    | `set_digitalout`, `sendTrigger`      |
| `message`       | Generic key‑value messaging/trigger   | `register_callback`, `trigger_message` |

## Design philosophy

UC2 REST splits interaction into two JSON commands per device:

```
/*_act   → perform an action   (e.g. move)
/*_get   → query state         (e.g. position)
```

The Python client wraps them so you rarely deal with raw JSON.


## Documentation & examples

* Guides and the reference of every command: <https://docs.openuc2.com>
* The firmware and its serial protocol: <https://github.com/youseetoo/uc2-esp32>, `DOCS/SERIAL_PROTOCOL.md`

## Troubleshooting

| Symptom                      | Fix |
|------------------------------|-----|
| `NoAnswer: Could not open ...` | Check the port name, that no other program uses it, and the permissions (`sudo adduser $USER dialout`) |
| `NoAnswer: No UC2 board answers ...` | Check the baud rate; it depends on the board, see above |
| `FirmwareMismatch`           | Flash the firmware that belongs to this version of UC2-REST |

## Contributing

1. Fork the repo and create a feature branch.  
2. Follow the `pre‑commit` checks (`black`, `isort`, `flake8`).  
3. Create pull requests against `develop`.

Please open issues for bugs or feature requests.

## License

MIT — see `LICENSE` for details.

---

Made with 💚 by the OpenUC2 community.