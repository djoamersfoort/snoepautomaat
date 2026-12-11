#include <OneWire.h>
#include <EEPROM.h>

// AP 110 membrane keypad emulator + iButton reader + automatic power relay
// Ladder (all relays NO, each shorts its own resistor): 3k, 6k, 12k, 24k, 18k
// All relays off = 63k standby, also when the Arduino is unpowered.
const int pins[5] = {6, 5, 4, 3, 2};   // K1..K5 = 3k, 6k, 12k, 24k, 18k
const int IDLE_KOHM = 63;

// Relay that switches the whole snoepautomaat. HIGH = off, LOW = on.
// Off while idle so it does not use power. A key command switches it on, waits for
// the machine to start up, presses the keys, and keeps it on for POWER_COOLDOWN_MS
// after the last command (so it can finish dispensing). Every command restarts that.
// Note: on Uno/Nano the bootloader blinks D13 (the LED pin) on every reset. See README.
const int POWER_PIN = 13;
// Start-up time is set from the admin portal ("POWER BOOT <ms>") and kept in EEPROM.
const unsigned long POWER_BOOT_DEFAULT_MS = 5000;   // until it is set
const unsigned long POWER_BOOT_MAX_MS     = 60000;
const int POWER_BOOT_EEPROM_ADDR = 0;               // 4 bytes
unsigned long powerBootMs = POWER_BOOT_DEFAULT_MS;
const unsigned long POWER_COOLDOWN_MS = 120000UL; // stay on 2 minutes after the last command
bool powerOn = false;
unsigned long lastUseMs = 0;

const int IBUTTON_PIN = 7;             // AR0448 Green wire (with 4.7k pull-up to 5V)
OneWire ibutton(IBUTTON_PIN);
const unsigned long IBUTTON_COOLDOWN_MS = 1500;
unsigned long lastIButtonMs = 0;

const unsigned long PRESS_MS  = 200;       // how long a button is held
const unsigned long GAP_MS    = 300;       // standby time between presses
const unsigned long SETTLE_MS = 20;        // let relay contacts settle

const char LETTERS[] = "ABCDEFGHJK";       // A=3k ... K=30k (no I)

struct Alias { const char *name; const char *keys; };
const Alias ALIASES[] = {
  {"UP", "A"}, {"DOWN", "B"}, {"INSERT", "C"}, {"DELETE", "D"},
  {"DOW", "F"}, {"STEP1", "G"}, {"STEP2", "H"}, {"CLEAR", "J"},
  {"SERVICE", "K"}, {"2ND", "10"},
};
const int NUM_ALIASES = sizeof(ALIASES) / sizeof(ALIASES[0]);

const int MAX_KEYS = 32;
int  keyKohm[MAX_KEYS];
char keyLabel[MAX_KEYS][3];
int  keyCount;

// ---------- hardware ----------
// Relay pin LOW = relay off = contact open = resistor IN circuit.
void applyResistance(int kohm) {
  int steps = kohm / 3;                    // 0..21
  bool use18k = steps > 15;                // above 45k, add the 18k (6 steps)
  if (use18k) steps -= 6;
  for (int i = 0; i < 4; i++)              // K1..K4 = 3k, 6k, 12k, 24k
    digitalWrite(pins[i], (steps >> i) & 1 ? LOW : HIGH);
  digitalWrite(pins[4], use18k ? LOW : HIGH);   // K5 = 18k
  delay(SETTLE_MS);
}

void pressKey(int kohm, const char *label) {
  Serial.print("  press "); Serial.print(label);
  Serial.print("  (");      Serial.print(kohm); Serial.println("k)");
  applyResistance(kohm);
  delay(PRESS_MS);
  applyResistance(IDLE_KOHM);
  delay(GAP_MS);
}

// ---------- power relay ----------
void printPower() {
  Serial.print("power: ");
  if (!powerOn) { Serial.println("off"); return; }
  unsigned long left = (POWER_COOLDOWN_MS - (millis() - lastUseMs)) / 1000;
  Serial.print("on, off in "); Serial.print(left); Serial.println(" s");
}

void printPowerBoot() {
  Serial.print("power boot: "); Serial.print(powerBootMs); Serial.println(" ms");
}

void loadPowerBoot() {
  unsigned long v;
  EEPROM.get(POWER_BOOT_EEPROM_ADDR, v);
  powerBootMs = v <= POWER_BOOT_MAX_MS ? v : POWER_BOOT_DEFAULT_MS;  // new board: 0xFFFFFFFF
}

// "POWER BOOT 4500" -> wait 4.5 s after switching on before pressing keys.
bool setPowerBoot(const String &arg) {
  for (unsigned int i = 0; i < arg.length(); i++)
    if (arg[i] < '0' || arg[i] > '9') return false;
  unsigned long v = arg.toInt();
  if (arg.length() == 0 || arg.length() > 5 || v > POWER_BOOT_MAX_MS) return false;
  powerBootMs = v;
  EEPROM.put(POWER_BOOT_EEPROM_ADDR, powerBootMs);    // only writes bytes that change
  return true;
}

// Switch on (if needed) and restart the cooldown.
void powerUp() {
  lastUseMs = millis();
  if (powerOn) return;
  digitalWrite(POWER_PIN, LOW);
  powerOn = true;
  Serial.println("power: on");
  delay(powerBootMs);                      // let the machine start up
  lastUseMs = millis();
}

void powerDown() {
  digitalWrite(POWER_PIN, HIGH);
  powerOn = false;
  Serial.println("power: off");
}

void checkPowerTimeout() {
  if (powerOn && millis() - lastUseMs >= POWER_COOLDOWN_MS) powerDown();
}

// ---------- iButton ----------
void checkIButton() {
  if (millis() - lastIButtonMs < IBUTTON_COOLDOWN_MS) return;

  byte addr[8];
  if (!ibutton.search(addr)) {
    ibutton.reset_search();
    return;
  }

  if (OneWire::crc8(addr, 7) != addr[7]) {
    Serial.println("iButton: CRC error (try again)");
    ibutton.reset_search();
    return;
  }

  Serial.print("iButton: ");
  for (int i = 0; i < 8; i++) {
    if (addr[i] < 0x10) Serial.print('0');
    Serial.print(addr[i], HEX);
    if (i < 7) Serial.print(' ');
  }
  Serial.println();

  lastIButtonMs = millis();
  ibutton.reset_search();
}

// ---------- parsing ----------
bool addKey(int kohm, const char *label) {
  if (keyCount >= MAX_KEYS) { Serial.println("Too many keys in one line."); return false; }
  keyKohm[keyCount] = kohm;
  strncpy(keyLabel[keyCount], label, 2);
  keyLabel[keyCount][2] = '\0';
  keyCount++;
  return true;
}

// "A12", "11C", "110", "10" -> presses. "10" is always button 10 (no 0 key).
bool parseKeys(const String &s) {
  for (unsigned int i = 0; i < s.length(); i++) {
    char c = s[i];
    const char *p = strchr(LETTERS, c);
    if (c >= 'A' && c <= 'Z' && p) {
      char lbl[2] = {c, '\0'};
      if (!addKey((p - LETTERS + 1) * 3, lbl)) return false;
    } else if (c == '1' && i + 1 < s.length() && s[i + 1] == '0') {
      if (!addKey(60, "10")) return false;
      i++;
    } else if (c >= '1' && c <= '9') {
      char lbl[2] = {c, '\0'};
      if (!addKey(30 + 3 * (c - '0'), lbl)) return false;
    } else {
      Serial.print("Unknown key '"); Serial.print(c); Serial.println("' - nothing sent.");
      return false;
    }
  }
  return true;
}

bool parseToken(const String &tok) {
  for (int a = 0; a < NUM_ALIASES; a++)
    if (tok == ALIASES[a].name) return parseKeys(ALIASES[a].keys);
  return parseKeys(tok);
}

bool parseLine(String line) {
  keyCount = 0;
  line.replace(',', ' ');
  line.trim();
  int start = 0;
  while (start < (int)line.length()) {
    int end = line.indexOf(' ', start);
    if (end < 0) end = line.length();
    String tok = line.substring(start, end);
    tok.trim();
    if (tok.length() > 0 && !parseToken(tok)) return false;
    start = end + 1;
  }
  return true;
}

void printHelp() {
  Serial.println("Keys: A B C D E F G H J K, 1-9, 10");
  Serial.println("Words: UP DOWN INSERT DELETE DOW STEP1 STEP2 CLEAR SERVICE 2ND");
  Serial.println("Examples:  A  |  10 125  |  2ND 11C");
  Serial.println("Power: automatic. POWER (status) | POWER ON (on for 2 min) | POWER OFF");
  Serial.println("       POWER BOOT (start-up wait) | POWER BOOT <ms> (set, 0-60000)");
}

// ---------- main ----------
void setup() {
  digitalWrite(POWER_PIN, HIGH);           // machine off before enabling the output
  pinMode(POWER_PIN, OUTPUT);
  loadPowerBoot();

  for (int i = 0; i < 5; i++) {
    digitalWrite(pins[i], LOW);            // relays off before enabling outputs
    pinMode(pins[i], OUTPUT);
  }
  pinMode(8, OUTPUT);
  digitalWrite(8, HIGH);                   // pin 8 always HIGH
  applyResistance(IDLE_KOHM);              // 63k standby (all relays off)
  Serial.begin(115200);
  Serial.setTimeout(100);
  printHelp();
  printPower();
  printPowerBoot();
  Serial.println("Send keys (or touch an iButton):");
}

void loop() {
  checkIButton();
  checkPowerTimeout();

  if (Serial.available() > 0) {
    String line = Serial.readStringUntil('\n');
    line.toUpperCase();
    line.trim();
    if (line.length() == 0) return;
    if (line == "HELP" || line == "?") {
      printHelp();
    } else if (line == "POWER BOOT") {
      printPowerBoot();
    } else if (line.startsWith("POWER BOOT ")) {
      if (setPowerBoot(line.substring(11))) printPowerBoot();
      else Serial.println("POWER BOOT needs a number of milliseconds, 0 to 60000.");
    } else if (line == "POWER") {
      printPower();
    } else if (line == "POWER ON") {         // for testing / service: on for 2 minutes
      powerUp();
      printPower();
    } else if (line == "POWER OFF") {
      if (powerOn) powerDown(); else printPower();
    } else if (parseLine(line)) {
      powerUp();                             // waits for start-up if it was off
      Serial.print("> "); Serial.println(line);
      for (int k = 0; k < keyCount; k++) pressKey(keyKohm[k], keyLabel[k]);
      lastUseMs = millis();                  // cooldown counts from the last press
      Serial.println("done, back to standby (63k)");
    }
    Serial.println("Send keys (or touch an iButton):");
  }
}
