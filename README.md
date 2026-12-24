# Smart Cabinet – Modbus TCP Lock Control

Control layer for an equipment cabinet with electrically locked shelves. A user picks a camera, the matching shelf unlocks over Modbus TCP, and stock is reduced only after the door sensor confirms the door has closed.

It runs without hardware: the repository includes a Modbus TCP PLC simulator written with plain sockets.

> The code, comments and log messages are in Turkish.

## How it works

```
UI ──> checkout flow (SQLite) ──> DolapKontrol ──Modbus TCP──> PLC ──> lock relays
       demo_akis.py               modbus_dolap.py                 <── door sensors
```

The database and the physical door cannot be updated atomically, so each checkout goes through a pending state:

1. A `PENDING` record is written. Stock does not change yet.
2. The lock relay is pulsed (0.4 s, so the coil does not overheat) and the door sensor must report *open*.
3. The door sensor must then report *closed*.
4. The stock decrement and the `TAMAMLANDI` (completed) status are committed in one transaction.

| What goes wrong | Record | Stock |
|---|---|---|
| Emergency stop pressed, door already open, or door never opens | `IPTAL` (cancelled) | unchanged |
| Door left open, or connection lost during the checkout | stays `PENDING` | unchanged, listed at next start for a manual count |

## Address map (0-based)

| Table | Address | Purpose |
|---|---|---|
| Coils | 0–15 | Lock relays, shelves 1–16 |
| Discrete inputs | 0–15 | Door sensors, 1 = open |
| Discrete inputs | 100 | Emergency stop |
| Holding registers | 10 | Heartbeat counter |
| Input registers | 0 | Firmware version (101 = v1.01) |

## Run it

Python 3.10+.

```bash
cd python
pip install -r requirements.txt
python plc_simulator.py      # terminal 1, listens on 127.0.0.1:5020
python demo_akis.py          # terminal 2
```

The demo starts with two cameras in stock and takes one per run. Delete `python/stok.db` to reset it.

## Tests

```bash
cd python
python -m unittest discover -s tests -v
```

The tests talk to the simulator over real TCP and cover a normal checkout, emergency stop, a door that never opens, a door left open, a lost connection, and raw Modbus exception replies.

## Layout

| File | Content |
|---|---|
| `python/modbus_dolap.py` | Lock control client (pymodbus) |
| `python/plc_simulator.py` | Modbus TCP server: function codes 01–06, 0F, 10 |
| `python/demo_akis.py` | Checkout flow and SQLite schema |
| `java/DolapKontrol.java` | Java port of the client, for j2mod 3.2.1 |

## Limitations

- Tested against the simulator only, not a real PLC or lock.
- The Java port has not been compiled or run against j2mod, and has no automated tests.
- The client can send a heartbeat, but the demo does not, and the simulator has no watchdog. On real hardware the PLC should release all locks when the heartbeat stops.
- Door sensors cannot count items, so a shelf should hold one item, or users have to be trusted to take one.
- Modbus has no authentication or encryption. Keep the PLC on an isolated network.

## License

MIT
