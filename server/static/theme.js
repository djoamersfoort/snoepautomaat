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

// ---- power state (admin pages): the Arduino switches the machine on for a sale
// and off again 2 minutes after the last one. Read-only. ----
function updatePowerState(s) {
  const el = document.getElementById("powerstate");
  if (!el) return;
  el.hidden = !(s.connected && s.power != null);   // unknown or old firmware: hidden
  if (el.hidden) return;
  el.className = "powerstate " + (s.power ? "on" : "off");
  el.textContent = s.power ? "⏻ Aan" : "⏻ Slaapstand";
  el.title = s.power
    ? "De automaat staat aan en gaat 2 minuten na de laatste keuze vanzelf uit"
    : "De automaat staat uit en gaat vanzelf aan zodra er iets gekozen wordt";
}

// Pages without a WebSocket (login) fetch it once.
function loadDisplay(opts) {
  return fetch("/api/display").then((r) => r.json()).then((d) => applyDisplay(d, opts)).catch(() => {});
}
