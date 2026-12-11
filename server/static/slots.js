// Shared by the kiosk and the admin portal: draws the slot grid in the machine's layout.

const BLOCK_ICON =
  '<svg class="block-icon" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2.2">' +
  '<circle cx="12" cy="12" r="9"/><path d="M5.6 5.6l12.8 12.8"/></svg>';

const priceFmt = new Intl.NumberFormat("nl-NL", { style: "currency", currency: "EUR" });
function formatPrice(cents) {
  return cents == null ? "" : priceFmt.format(cents / 100);
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

/**
 * Render all slots into `container`.
 * admin=false (kiosk): empty / sold-out slots show a block icon and cannot be tapped.
 * admin=true: every slot can be clicked; sold-out slots keep their picture under the icon.
 */
function renderMachine(container, data, onClick, admin = false) {
  // Keep each row's own scroll position when products update.
  const keepScroll = [...container.querySelectorAll(".row")].map((r) => r.scrollLeft);
  container.textContent = "";
  for (const row of data.rows) {
    const rowEl = el("div", "row" + (row.slots.length > 4 ? " long" : ""));
    const wide = row.slots.length <= 4;
    for (const code of row.slots) {
      const s = data.slots[code];
      const b = el("button", "slot" + (wide ? " wide" : "") + (s.empty ? " empty" : "") + (s.soldout ? " soldout" : ""));
      b.type = "button";
      b.dataset.code = code;
      b.append(el("span", "code", code));

      const pic = el("span", "pic");
      const showPicture = s.image && (admin || !s.empty);
      if (showPicture) {
        const img = el("img");
        img.src = s.image;
        img.alt = s.name;
        img.loading = "lazy";
        pic.append(img);
      }
      if (s.empty && (!admin || s.soldout || !s.name)) {
        if (showPicture) {
          const o = el("span", "overlay");
          o.innerHTML = BLOCK_ICON;
          pic.append(o);
        } else {
          pic.insertAdjacentHTML("beforeend", BLOCK_ICON);
        }
      } else if (!showPicture) {
        pic.append(el("span", "placeholder", (s.name || "?").slice(0, 1).toUpperCase()));
      }
      b.append(pic);

      if (!s.empty || admin) b.append(el("span", "name", s.name || (admin ? "— leeg —" : "")));
      const priceText = s.soldout ? "Uitverkocht" : !s.name ? "Leeg" : formatPrice(s.price);
      b.append(el("span", "price", priceText));

      if (s.empty && !admin) b.disabled = true;
      else b.onclick = () => onClick(s, b);
      rowEl.append(b);
    }
    container.append(rowEl);
  }
  container.querySelectorAll(".row").forEach((r, i) => { r.scrollLeft = keepScroll[i] || 0; });
}

let toastTimer;
// kind: false = error (red), true / "good" = green, "info" = neutral
function toast(msg, kind = false) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.className = "show" + (kind === true || kind === "good" ? " good" : kind === "info" ? " info" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.className = ""), 3000);
}

// iButton scanned on the reader. No function yet: show which one (#number) so
// identities can be tested. Admin pages also get the raw id.
function ibuttonToast(ev) {
  if (!ev.ok) return toast("iButton niet goed gelezen, probeer opnieuw", "info");
  const who = ev.number ? `#${ev.number}` : "";
  let msg = ev.new ? `Nieuwe iButton: ${who}` : `iButton ${who} gescand`;
  if (ev.id) msg += ` (${ev.id})`;
  toast(msg.replace(/\s+/g, " "), "info");
}

function statusText(s) {
  if (!s.connected) return "Automaat niet verbonden";
  if (!s.ready) return "Automaat start op…";
  if (s.busy) return "Bezig…";
  return "Klaar";
}

function showState(s) {
  const dot = document.getElementById("dot");
  if (dot) dot.className = "dot" + (s.busy ? " busy" : s.connected && s.ready ? " ready" : "");
  const txt = document.getElementById("statustext");
  if (txt) txt.textContent = statusText(s);
  if (typeof updatePowerState === "function") updatePowerState(s);
}

/** WebSocket with automatic reconnect. handlers: {state, products, line, history, close} */
function connectLive(handlers) {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  ws.onmessage = (m) => {
    const ev = JSON.parse(m.data);
    const h = handlers[ev.type];
    if (h) h(ev);
  };
  ws.onclose = () => {
    if (handlers.close) handlers.close();
    setTimeout(() => connectLive(handlers), 2000);
  };
}
