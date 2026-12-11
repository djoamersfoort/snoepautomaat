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
  const btn = document.getElementById("powerstate");
  if (!btn) return;
  btn.hidden = !(s.connected && s.power != null);   // unknown or old firmware: hidden
  if (btn.hidden || powerBusy) return;
  btn.className = "btn powerstate" + (s.power ? " on" : "");
  btn.innerHTML = icon("power") + `<span>${s.power ? "Automaat aan" : "Slaapstand"}</span>`;
  btn.dataset.power = s.power ? "1" : "0";
  btn.title = s.power
    ? "Gaat 2 minuten na de laatste keuze vanzelf uit. Klik om nu uit te zetten."
    : "Gaat vanzelf aan bij een keuze. Klik om nu aan te zetten (2 minuten).";
}

function setupPowerButton() {
  const btn = document.getElementById("powerstate");
  if (!btn) return;
  btn.onclick = async () => {
    const turnOn = btn.dataset.power !== "1";
    if (!turnOn && !(await confirmDialog({
      title: "Automaat uitzetten?",
      body: "De stroom gaat er nu af. Een keuze die nog wordt uitgegeven, stopt dan halverwege. De volgende keuze zet hem weer aan.",
      confirmLabel: "Nu uitzetten",
    }))) return;
    powerBusy = true;
    setBusy(btn, true, turnOn ? "Aanzetten…" : "Uitzetten…");
    try {
      const res = await fetch("/api/power", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ on: turnOn }),
      });
      if (res.status === 401) { location.href = "/login"; return; }
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`);
      btn.dataset.power = data.power ? "1" : "0";
      toast(data.power ? "Automaat staat aan, 2 minuten" : "Automaat staat uit", "good", "power");
    } catch (e) {
      toast(`${turnOn ? "Aanzetten" : "Uitzetten"} lukte niet: ${e.message}`, "error");
    } finally {
      powerBusy = false;
      setBusy(btn, false);
      updatePowerState({ connected: true, power: btn.dataset.power === "1" });
    }
  };
}

// Pages without a WebSocket (login) fetch it once.
function loadDisplay(opts) {
  return fetch("/api/display").then((r) => r.json()).then((d) => applyDisplay(d, opts)).catch(() => {});
}
