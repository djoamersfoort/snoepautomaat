# Snoepautomaat web interface

A touch screen on the vending machine that shows every slot with its product, price and
picture. Tapping a product presses its keys on the machine through the Arduino relay
ladder (`arduino/snoep_keypad`) over USB serial. A password-protected admin portal is
used to manage the products.

```
kiosk screen  ──port 8080──┐
                           ├──>  server/app.py  ──USB serial 115200──>  Arduino  ──>  AP 110 keypad
admin portal  ──port 80────┘     (login required on port 80)
```

| Port | What | Who |
|---|---|---|
| **8080** | Kiosk: the slot grid in the machine's layout. Only filled slots can be picked. | Shown full screen on the machine, no login |
| **80** | Admin portal: name, price, picture and *sold out* per slot, screen settings, plus the raw keypad and serial log | Username + password |

## Install on Ubuntu Server (22.04 / 24.04)

Copy this folder to the machine, plug in the Arduino and a screen, then:

```bash
sudo ./install.sh
```

The script:

- installs `python3-aiohttp`, `python3-serial`, `python3-pil` and `python3-paho-mqtt` from apt (no pip, no venv)
- copies `server/` to `/opt/snoep` and runs it as the `snoep` systemd service
- keeps products, pictures and the login in `/var/lib/snoep`
- asks you to choose the admin username and password
- installs **Ubuntu Frame** and **wpe-webkit-mir-kiosk**, which show `http://localhost:8080` full screen at boot

Options: `--no-kiosk` (web server only), `--show-cursor` (keep the mouse pointer on the kiosk
screen; it is hidden by default because the screen is a touchscreen).

Then open `http://<ip-of-the-machine>` in a browser on your network to manage the products.

Settings are in `/etc/default/snoep` (ports, bind addresses, serial device). Restart after
editing: `sudo systemctl restart snoep`. Logs: `journalctl -u snoep -f`.

**Change the admin password** (this logs everyone out):

```bash
sudo snoep-set-password
```

## Update

```bash
sudo ./update.sh
```

- If this folder is a git checkout, it runs `git pull` first. Otherwise, copy the new version
  over this folder first (scp, rsync or a USB stick).
- It backs up `/var/lib/snoep` to `/var/backups/snoep/` (keeps the last 10).
- It reinstalls the code and restarts the service and kiosk. Products, login, settings and
  screen rotation are kept.
- It flashes the Arduino with `avrdude` when the firmware changed (see below).
- `sudo ./update.sh --system` also runs `apt upgrade` and `snap refresh`.

### Arduino firmware

The Ubuntu machine doesn't compile the sketch itself. Instead:

1. After changing `arduino/snoep_keypad/snoep_keypad.ino`, run `./arduino/build.sh` on a
   computer with [arduino-cli](https://arduino.github.io/arduino-cli/). It builds
   `arduino/firmware/snoep_keypad.hex` (installing the AVR core and OneWire if needed).
   Commit `arduino/firmware/`.
2. `sudo ./update.sh` on the machine flashes that `.hex` with `avrdude` (installed
   automatically). It only does that when the `.hex` changed since the last flash
   (remembered in `/var/lib/snoep/firmware.flashed`). It stops the server while flashing.

- It tries 115200 baud (new Nano/Uno bootloader), then 57600 (old Nano bootloader).
- If the sketch is newer than the `.hex`, it refuses and tells you to run `build.sh`.
- `--no-firmware` leaves the Arduino alone; `--force-firmware` flashes even if it is up to date.
- Other boards: set `SNOEP_AVR_MCU` (default `atmega328p`), `SNOEP_AVR_PROGRAMMER`
  (`arduino`) or `SNOEP_AVR_BAUD` (`"115200 57600"`) in `/etc/default/snoep`.
- The Arduino resets while flashing, so the power relay may click briefly.

## Settings (Beheer → Instellingen)

- **Thema:** *Automatisch* uses the blue DJO theme and logo while the DJO space state
  (`bitlair/state/djo` on `mqtt.bitlair.nl`) is `open`, and the orange Bitlair theme and logo
  otherwise. You can also force DJO or Bitlair. The page shows the current space state. The
  broker is set with `SNOEP_MQTT` in `/etc/default/snoep`; leave it empty to turn MQTT off.
- **Marge links:** pixels on the left of the kiosk that are hidden behind the machine's frame.
  The screen updates while you slide.
- **Breedte vakken in rij D en E:** minimum width of the slots in the two 8-slot rows. When
  the screen is too narrow for that, rows D and E can be swiped sideways, each on its own.

Settings are stored in `/var/lib/snoep/settings.json`.

## Screen rotation

```bash
sudo ./rotate-screen.sh            # menu: try a rotation; it reverts after 15 s unless you confirm
sudo ./rotate-screen.sh cycle      # show all four for 5 s each
sudo ./rotate-screen.sh left       # set directly: normal | left | inverted | right
```

The choice is kept after a reboot. Check touch input after rotating.

## Slots and keys

The layout is fixed in `server/app.py` (`ROWS`):

```
A1  A3  A5  A7
B1  B3  B5  B7
C1  C3  C5  C7
D1 D2 D3 D4 D5 D6 D7 D8
E1 E2 E3 E4 E5 E6 E7 E8
F1  F3  F5  F7
```

When a customer picks a slot, the server presses the slot code as keys: `A1` presses
**A** then **1**. If a slot needs a different sequence, set it under *Geavanceerd: toetsen*
in the slot's editor, for example `2ND E8`. The **Test** button in the editor presses a slot's
keys straight away, even when the slot is empty.

A slot shows as empty (block icon, can't be tapped) when it has no product name or when
*Uitverkocht* is ticked. Uploaded pictures are shrunk to 800 px. Transparent PNGs keep
their transparency.

## iButton reader

The sketch also reads iButtons (AR0448 reader, green wire on pin 7 with a 4.7k pull-up to
5V). It needs the **OneWire** library (Arduino IDE → Library Manager → "OneWire").

There is no function for it yet, but every iButton automatically gets a fixed number so
identities can be tested: the first key ever scanned is **#1**, the next new one **#2**, and
so on. The same key always gets the same number, also after a restart (stored in
`/var/lib/snoep/ibuttons.json`, with first/last scan time and scan count). Delete that file
to start counting from #1 again.

When someone touches an iButton:

- the kiosk shows a small notification at the bottom: "iButton #3 gescand", or
  "Nieuwe iButton: #4" the first time. It never shows the raw ID.
- admin pages show the same, plus the raw ID; the Toetsenbord log shows the raw line
- a bad read shows "iButton niet goed gelezen, probeer opnieuw"
- the server logs each scan with number and ID in `journalctl -u snoep`

The server works with both the old sketch (prompt `Send keys:`) and the iButton sketch
(prompt `Send keys (or touch an iButton):`).

## Power relay (D13)

A relay on **D13** switches the whole snoepautomaat (pin **HIGH = off, LOW = on**), so it
doesn't use power while nobody is buying anything:

- **Idle:** off. Also off right after the Arduino starts.
- **A selection comes in** (any key command): the Arduino switches the machine on, waits
  for it to start up (the **opstarttijd**, default 5 s), then presses the keys.
- **After dispensing** it stays on for `POWER_COOLDOWN_MS` (2 minutes) after the last key
  press, then switches off. Every new selection restarts the 2 minutes and doesn't need to
  wait for start-up again.

Set the start-up wait under **Beheer → Instellingen → Opstarttijd automaat** (0–60 s, in
half seconds). If the first selection after a quiet period is ignored, make it longer. The
server sends it to the Arduino whenever they differ (on connect and when you change it), and
the Arduino keeps it in EEPROM, so it survives resets. The settings page shows the value the
Arduino actually uses. The 2 minutes is `POWER_COOLDOWN_MS` in the sketch.

What you see:

- **Kiosk:** works as normal. Customers can always pick. **Tapping a product already
  switches the machine on** (and restarts the 2-minute cooldown), so it starts up while the
  customer looks at the confirm dialog. When they press **Kies**, the keys are pressed as
  soon as start-up is done, so most or all of the start-up time is hidden. If it still has
  to wait, the button says "Automaat wordt aangezet…".
- **Admin header:** a button shows **⏻ Aan** or **⏻ Slaapstand**, and forces it:
  - while asleep, click to switch the machine on now. It waits for the start-up time and
    then stays on for the usual 2 minutes before switching off by itself.
  - while on, click to switch it off now (asks for confirmation, since a sale that is still
    dispensing could stop). The next sale switches it on again as normal.
- **Serial / Toetsenbord command box** (for testing and service): `POWER` shows the state
  (`power: on, off in 95 s` or `power: off`), `POWER ON` switches on for 2 minutes,
  `POWER OFF` switches off now, `POWER BOOT` shows the start-up wait. The Arduino also
  prints `power: on` / `power: off` whenever it switches.
- With older firmware (no relay) the label stays hidden and everything works as before.

> **Warning about D13:** on an Uno or Nano, D13 is also the onboard LED pin. For about a
> second after every reset, while the bootloader runs, the sketch doesn't control the pin
> yet: the bootloader blinks the LED on it, which can click the relay (and the machine) on
> for a moment. The Arduino resets every time the server opens the serial port (server
> start, restart, `update.sh`, USB replug). If that is a problem, move the relay to a free
> pin (8 is already used; 9–12 are free) and change `POWER_PIN`, or disable auto-reset
> (10 µF capacitor between RESET and GND; remove it again to upload a new sketch).

## Payment with RevBank

Prices come from RevBank and customers pay with their RevBank account, over ssh to
`bank@bank.bitlair.nl` (its login shell is RevBank itself).

**Setup.** `install.sh` adds to `/etc/default/snoep`:

```
SNOEP_REVBANK=bank@bank.bitlair.nl      # empty = off: manual prices, no payment
SNOEP_REVBANK_PORT=22
SNOEP_REVBANK_KEY=/var/lib/snoep/.ssh/id_ed25519
```

The service runs as `snoep` and can't read other users' `~/.ssh`, so `install.sh` copies the
`id_ed25519` it finds (your own, via sudo, or root's) to `/var/lib/snoep/.ssh/`. Point it at
another one with `--revbank-key=/path/to/id_ed25519`. It then checks the connection once
and stores RevBank's host key in `/var/lib/snoep/revbank_known_hosts`.

**Products.** Each product needs a barcode (or QR code). In the slot editor, **Scan** opens
the phone camera; the server reads the code from the photo and RevBank fills in the price
(and the name, for a new product). The price can't be edited while RevBank is on.
Live camera scanning would need HTTPS; a photo works over plain HTTP. Typing the code
also works.
Products without a barcode, or with one RevBank doesn't know, are "niet beschikbaar" on
the kiosk until that is fixed; the admin grid says why. Prices refresh every 15 minutes, on
every save, and with **Prijzen vernieuwen**.

**Buying.** Tap a product, **Betalen**, type your RevBank name on the on-screen keyboard
(matching names appear as you type) and **Betaal**. The server:

1. checks the machine is connected; if not, nothing is charged
2. charges in RevBank: `ssh … -- '<barcode>; <name>'`
3. presses the slot's keys on the machine
4. if that fails, refunds with `undo <transaction ID>` and tells the customer. When the
   Arduino timed out, the server first reopens the serial port, which restarts the Arduino
   (Uno, Nano), so a refunded sale can't still be dispensed late.

Every step is logged in `/var/lib/snoep/sales.jsonl` and in the Toetsenbord log. If a refund
itself fails, admin pages show a red notice with the transaction ID to undo by hand.
The kiosk can no longer dispense without paying; the admin **Test** button still can.

**Verkopen** (admin tab) lists the latest 25 kiosk sales with their status. **Terugdraaien**
undoes one in RevBank (`undo <transaction ID>`) after a confirmation; handy for test
purchases and mistakes. It only accepts transactions the kiosk made itself, never other
RevBank transactions, and each only once. The product is not taken back.

**User names.** RevBank has no plain list of accounts. The server opens an interactive
session and types `log` (or `give` if that is missing). Their "Username" / "Beneficiary"
prompt completes user names only. For each starting character it asks readline for the
completions, then aborts. Nothing is booked. When a letter has too many names,
bank.bitlair.nl answers "(51 candidates; type more to narrow the list)" instead of a list; the
server then tries one character more (`sa`, `sb`, …) until RevBank lists them, and checks the
result against that count. This takes a few hundred queries (about 20 s) and runs in the
background: the kiosk keeps using the previous list meanwhile. The dev RevBank in `dev/revbank`
behaves the same way (more than 30 matches gives the count).

**How often:** prices every 15 minutes, on every save and with **Prijzen vernieuwen**. User
names when someone opens the payment step, kept for 10 minutes, also refreshed every 15
minutes and with **Prijzen vernieuwen** (its message shows how many names RevBank gave).

If the kiosk says the names couldn't be loaded, check from the server:

```bash
sudo -u snoep bash -c 'set -a; . /etc/default/snoep; python3 /opt/snoep/app.py revbank-users'
sudo -u snoep bash -c 'set -a; . /etc/default/snoep; python3 /opt/snoep/app.py revbank-users --debug'
```

The first prints how many names it found; `--debug` also prints the whole RevBank session.
The reason also appears in `journalctl -u snoep` ("Could not read RevBank users").

## Paying with an iButton

With RevBank on, customers can also pay by holding their iButton against the reader
(bottom right, below the screen). Scanning while a product is open pays straight away,
without **Betalen** or typing a name. The kiosk shows where the reader is.

The server looks the iButton up in Bitlair's LDAP, like

```bash
ldapsearch -H $URL -x -D "$ADMIN_DN" -w "$PASSWORD" -b "$SEARCH_BASE" "(iButtonID=33801c2a050000ba)"
```

and pays with the entry's `revbank` account. The iButton id is the Arduino's 8 bytes as
lowercase hex (`33 80 1C 2A 05 00 00 BA` → `33801c2a050000ba`).

**Shared DJO iButtons.** When `revbank` is `djo`, the iButton is shared by several people.
The first purchase asks "Wie ben jij?" and pairs that iButton with the chosen RevBank
account; after that the iButton alone is enough. Pairings are in
`/var/lib/snoep/ibutton_pairings.json` and listed under **Instellingen → iButtons**, where
**Ontkoppelen** removes one (the next purchase asks again).

**Configuration** in `/etc/snoep/ldap.env` (created by `install.sh`, readable only by root and
the service), then `sudo systemctl restart snoep`:

```
BITLAIR_LDAP_URL=ldaps://…
BITLAIR_LDAP_ADMIN_DN=cn=…,dc=bitlair,dc=nl
BITLAIR_LDAP_ADMIN_PASSWORD=…
BITLAIR_LDAP_SEARCH_BASE=dc=bitlair,dc=nl
# BITLAIR_LDAP_TLS_VERIFY=no   # only for a self-signed ldaps:// certificate
```

Check an iButton from the server:

```bash
sudo -u snoep python3 /opt/snoep/app.py ldap-lookup 33801c2a050000ba
```

The kiosk never gets the iButton id: after a scan the server sends it a one-time token
(valid 2 minutes, one purchase), so nobody can pay "as an iButton" without scanning one.

## Security notes

- The admin portal uses plain HTTP. Use it on a trusted network only.
- Wrong logins are slowed down and logged in `journalctl -u snoep`. Sessions last 12 hours.
- The kiosk port can only select filled slots. Raw keys (service menu and so on) can only
  be sent from the admin portal.
- To keep the kiosk page off the network, set `SNOEP_HOST=127.0.0.1`.

## API

Kiosk (8080): `GET /api/products`, `GET /api/status` (includes `power`: true, false or null if unknown), `GET /api/display`,
`POST /api/select {"slot":"A1"}` (not with RevBank), `POST /api/wake` (switch on early, returns at once),
`GET /api/users` (RevBank names), `POST /api/buy {"slot":"A1","user":"alice"}` (pay, then dispense), `GET /ws`.

Admin (80, needs the session cookie from `/login`):

| | |
|---|---|
| `PUT /api/slots/A1` `{"name","price" (cents),"soldout","keys"}` | Update a slot |
| `POST /api/slots/A1/image` (multipart field `image`) / `DELETE` | Set or remove the picture |
| `DELETE /api/slots/A1` | Clear the slot |
| `PUT /api/settings` `{"theme": "auto"\|"djo"\|"bitlair", "padding_left", "slot_min_width", "power_boot_ms"}` | Settings |
| `POST /api/send` `{"keys":"2ND 11C"}` | Press any keys (also `POWER` / `POWER ON` / `POWER OFF`) |
| `POST /api/power` `{"on": true}` | Force the machine on (then off after 2 minutes) or off now |
| `POST /api/barcode/decode` (multipart field `image`) | Barcodes / QR codes found in a photo |
| `GET /api/revbank/lookup?barcode=…` | RevBank's price and name for a barcode |
| `POST /api/revbank/refresh` | Refresh all prices and the user list |
| `PUT /api/slots/A1` `{"barcode": "…"}` | Set a product's barcode (looks up the price) |
| `GET /api/sales` | The latest 25 kiosk sales with status |
| `POST /api/sales/undo` `{"transaction_id": "23"}` | Undo a kiosk sale in RevBank |
| `POST /api/select`, `GET /api/products`, `GET /api/status`, `GET /ws` | As on the kiosk, plus the serial log |

Both WebSockets send `{"type": "ibutton", "ok": true, "number": 3, "new": false, "scans": 7}`
when an iButton is scanned, or `"ok": false` with an `error` for a bad read. Only the admin
one includes the raw `id` (`"01 9B 51 21 44 EB 77 78"`).

## Developing without the hardware

```bash
pip install aiohttp pyserial pillow paho-mqtt
python3 tools/fake_arduino.py                      # prints: Fake Arduino on /dev/ttys012 (pid 1234)
python3 server/app.py set-password                 # stored in server/data/
SNOEP_SERIAL=/dev/ttys012 SNOEP_ADMIN_PORT=8081 python3 server/app.py
# kiosk: http://localhost:8080   admin: http://localhost:8081

kill -USR1 1234    # pretend an iButton was touched (3 fake keys, in turn)
kill -USR2 1234    # pretend a bad iButton read
python3 tools/fake_arduino.py --no-power           # behave like firmware without the power relay
FAKE_BOOT_S=1 FAKE_COOLDOWN_S=10 python3 tools/fake_arduino.py   # shorter power timings for testing
```

A local RevBank in Docker (never test against the real bank: paying books real money):

```bash
./dev/revbank/up.sh            # RevBank on 127.0.0.1:2222 with test users and products
./dev/revbank/up.sh --reset    # start again from the seed data
SNOEP_REVBANK=bank@127.0.0.1 SNOEP_REVBANK_PORT=2222 SNOEP_REVBANK_KEY=dev/revbank/keys/id_ed25519 \
  SNOEP_SERIAL=/dev/ttys012 SNOEP_ADMIN_PORT=8081 python3 server/app.py
ssh -i dev/revbank/keys/id_ed25519 -p 2222 bank@127.0.0.1 -- 3124480200488   # look up by hand
```

Test users: `alice`, `bob`, `Charlie` (negative balance), `dave`, `eve`, `lid001`…`lid150`.

A local LDAP with test iButtons (`dev/ldap/seed.ldif`):

```bash
./dev/ldap/up.sh                          # OpenLDAP on 127.0.0.1:3389
SNOEP_LDAP_CONFIG=dev/ldap/ldap.env …   python3 server/app.py
```

The fake Arduino's keys (`kill -USR1`, in turn): key 1 is alice's own iButton, key 2 a shared
DJO iButton (asks who it is once), key 3 is not in LDAP.
Test barcodes are in `dev/revbank/data/products`. Reading photos needs `pip install pyzbar`
(plus libzbar) or `pip install zxing-cpp`.
