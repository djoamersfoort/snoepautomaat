// Applies the theme (and on the kiosk, the left padding) sent by the server as a
// {"type": "display", ...} message. Used by every page.

const THEME_LOGOS = { djo: "/static/logos/djo.png", bitlair: "/static/logos/bitlair.svg" };
const THEME_NAMES = { djo: "DJO", bitlair: "Bitlair" };

function applyDisplay(d, { kiosk = false } = {}) {
  document.body.dataset.theme = d.theme;
  for (const img of document.querySelectorAll("img.logo")) {
    if (img.getAttribute("src") !== THEME_LOGOS[d.theme]) img.src = THEME_LOGOS[d.theme];
    img.alt = THEME_NAMES[d.theme];
  }
  if (kiosk) {
    const root = document.documentElement.style;
    root.setProperty("--pad-left", `${d.padding_left || 0}px`);
    root.setProperty("--slot-min", `${d.slot_min_width || 140}px`);
  }
}

// ---- power button (admin pages) ----
// The Arduino switches the machine on for a sale and off 2 minutes after the last one.
// This button forces it: on = on now, and off again after the same 2 minutes;
// off = off now (the next sale switches it on again).
let powerBusy = false;

function updatePowerState(s) {
  const el = document.getElementById("powerstate");
  if (!el) return;
  el.hidden = !(s.connected && s.power != null);   // unknown or old firmware: hidden
  if (el.hidden || powerBusy) return;
  el.className = "powerstate " + (s.power ? "on" : "off");
  el.textContent = s.power ? "⏻ Aan" : "⏻ Slaapstand";
  el.dataset.power = s.power ? "1" : "0";
  el.title = s.power
    ? "Staat aan, gaat 2 minuten na de laatste keuze vanzelf uit. Klik om nu uit te zetten."
    : "Staat uit, gaat vanzelf aan bij een keuze. Klik om nu aan te zetten (2 minuten)."
}

function setupPowerButton() {
  const el = document.getElementById("powerstate");
  if (!el) return;
  el.onclick = async () => {
    const turnOn = el.dataset.power !== "1";
    if (!turnOn && !confirm("Snoepautomaat nu uitzetten? Een keuze die nog wordt uitgegeven kan dan stoppen.")) return;
    powerBusy = true;
    el.disabled = true;
    el.textContent = turnOn ? "⏻ Aanzetten…" : "⏻ Uitzetten…";
    try {
      const res = await fetch("/api/power", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ on: turnOn }),
      });
      if (res.status === 401) { location.href = "/login"; return; }
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
      el.dataset.power = data.power ? "1" : "0";
    } catch (e) {
      typeof toast === "function" ? toast(e.message) : alert(e.message);
    } finally {
      powerBusy = false;
      el.disabled = false;
      const on = el.dataset.power === "1";
      updatePowerState({ connected: true, power: on });
    }
  };
}

// Pages without a WebSocket (login) fetch it once.
function loadDisplay(opts) {
  return fetch("/api/display").then((r) => r.json()).then((d) => applyDisplay(d, opts)).catch(() => {});
}
