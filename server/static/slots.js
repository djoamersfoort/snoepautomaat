// Shared by the kiosk and the admin portal: slot grid, toasts, dialogs, live updates.
// Needs icons.js.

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
 * Render all slots into `container`, in the machine's layout.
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
      const b = el("button", "slot" + (wide ? " wide" : "") + (s.empty ? " empty" : "") + (s.soldout ? " soldout" : "")
        + (s.unavailable ? " unavailable" : ""));
      b.type = "button";
      b.dataset.code = code;
      b.append(el("span", "code", code));

      const pic = el("span", "pic");
      const showPicture = s.image && (admin || !s.empty);
      if (showPicture) {
        const img = el("img");
        img.src = s.image;
        img.alt = "";
        img.loading = "lazy";
        pic.append(img);
      }
      if (s.soldout && showPicture) {
        const o = el("span", "overlay");
        o.innerHTML = icon("ban");
        pic.append(o);
      } else if (s.empty && !showPicture) {
        pic.innerHTML = icon(admin && !s.name ? "plus" : "ban");
      } else if (!showPicture) {
        pic.append(el("span", "placeholder", (s.name || "?").slice(0, 1).toUpperCase()));
      }
      b.append(pic);

      if (s.name && (!s.empty || admin)) b.append(el("span", "name", s.name));
      const priceText = s.soldout ? "Uitverkocht" : !s.name ? "Leeg"
        : s.unavailable ? (admin ? s.unavailable : "Niet beschikbaar") : formatPrice(s.price);
      const price = el("span", "price");
      if (s.unavailable && admin) price.innerHTML = icon("triangle-alert");
      price.append(priceText);
      b.append(price);

      b.setAttribute("aria-label", s.name
        ? `${code}: ${s.name}, ${s.soldout ? "uitverkocht" : s.unavailable ? "niet beschikbaar: " + s.unavailable : formatPrice(s.price) || "geen prijs"}`
        : `${code}: leeg`);
      if (s.empty && !admin) b.disabled = true;
      else b.onclick = () => onClick(s, b);
      rowEl.append(b);
    }
    container.append(rowEl);
  }
  container.querySelectorAll(".row").forEach((r, i) => { r.scrollLeft = keepScroll[i] || 0; });
}

// ---- toast: kind false/"error" (red), true/"good" (green), "info" (neutral) ----
let toastTimer;
function toast(msg, kind = "error", iconName) {
  const t = document.getElementById("toast");
  if (!t) return;
  const k = kind === true ? "good" : kind === false ? "error" : kind;
  t.setAttribute("role", k === "error" ? "alert" : "status");
  t.innerHTML = icon(iconName || { error: "triangle-alert", good: "check", info: "key-round" }[k] || "check");
  t.append(el("span", "", msg));
  t.className = "show " + k;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.className = ""), k === "error" ? 6000 : 3000);
}

// iButton scanned on the reader. No function yet: show which one (#number) so
// identities can be tested. Admin pages also get the raw id.
function ibuttonToast(ev) {
  if (!ev.ok) return toast("iButton niet goed gelezen. Houd hem opnieuw tegen de lezer.", "error", "key-round");
  const who = ev.number ? `#${ev.number}` : "";
  let msg = ev.new ? `Nieuwe iButton ${who}` : `iButton ${who} gescand`;
  if (ev.id) msg += ` · ${ev.id}`;
  toast(msg.replace(/\s+/g, " "), "info", "key-round");
}

// ---- machine status: dot + word ----
function statusText(s) {
  if (!s.connected) return "Automaat niet verbonden";
  if (!s.ready) return "Automaat start op";
  if (s.busy) return "Bezig";
  return "Klaar";
}

function showState(s) {
  const dot = document.getElementById("dot");
  if (dot) dot.className = "dot" + (s.busy || (s.connected && !s.ready) ? " busy" : s.connected ? " ready" : "");
  const txt = document.getElementById("statustext");
  if (txt) txt.textContent = statusText(s);
  setOffline(false);
  if (typeof updatePowerState === "function") updatePowerState(s);
}

// Banner for errors not tied to a field: the server itself is unreachable.
function setOffline(off) {
  const b = document.getElementById("offline");
  if (b) b.hidden = !off;
  if (off && typeof updatePowerState === "function") updatePowerState({ connected: false });
}

/** WebSocket with automatic reconnect. handlers: {state, products, display, line, history, ibutton, close} */
function connectLive(handlers) {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  ws.onmessage = (m) => {
    const ev = JSON.parse(m.data);
    const h = handlers[ev.type];
    if (h) h(ev);
  };
  ws.onclose = async () => {
    // A closed socket is either the server being away, or (admin) an expired session.
    try {
      const r = await fetch("/api/status", { cache: "no-store" });
      if (r.status === 401) { location.href = "/login"; return; }
    } catch (e) { /* server unreachable */ }
    setOffline(true);
    if (handlers.close) handlers.close();
    setTimeout(() => connectLive(handlers), 2000);
  };
}

// ---- dialogs: focus trap, Escape closes, focus returns to the opener ----
function makeModal(backdrop, onClose) {
  let opener = null;
  const focusables = () => [...backdrop.querySelectorAll(
    'button, [href], input:not([type=hidden]), select, textarea, summary, [tabindex]:not([tabindex="-1"])')]
    .filter((e) => !e.disabled && e.offsetParent !== null);
  function onKey(e) {
    if (e.key === "Escape") { e.preventDefault(); close(); return; }
    if (e.key !== "Tab") return;
    const f = focusables();
    if (!f.length) return;
    if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
    else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
  }
  function open(focusEl) {
    opener = document.activeElement;
    backdrop.classList.add("open");
    document.addEventListener("keydown", onKey);
    (focusEl || focusables()[0])?.focus();
  }
  function close() {
    if (!backdrop.classList.contains("open")) return;
    backdrop.classList.remove("open");
    document.removeEventListener("keydown", onKey);
    if (opener && opener.focus) opener.focus();
    if (onClose) onClose();
  }
  backdrop.addEventListener("click", (e) => { if (e.target === backdrop) close(); });
  return { open, close, isOpen: () => backdrop.classList.contains("open") };
}

// Styled replacement for confirm(): resolves true when confirmed.
function confirmDialog({ title, body, confirmLabel, cancelLabel = "Annuleren", danger = true }) {
  let root = document.getElementById("confirm");
  if (!root) {
    root = el("div", "backdrop");
    root.id = "confirm";
    root.innerHTML = `
      <div class="dialog confirm" role="alertdialog" aria-modal="true" aria-labelledby="confirm-title" aria-describedby="confirm-body">
        <h2 id="confirm-title"></h2>
        <p id="confirm-body"></p>
        <div class="actions">
          <span class="grow"></span>
          <button type="button" class="btn" id="confirm-no"></button>
          <button type="button" class="btn" id="confirm-yes"></button>
        </div>
      </div>`;
    document.body.append(root);
  }
  if (!root.modal) {   // created once; each call swaps in its own resolver
    root.modal = makeModal(root, () => root.resolve && root.resolve(root.answer));
  }
  root.querySelector("#confirm-title").textContent = title;
  root.querySelector("#confirm-body").textContent = body;
  const yes = root.querySelector("#confirm-yes"), no = root.querySelector("#confirm-no");
  yes.textContent = confirmLabel;
  yes.className = "btn " + (danger ? "danger filled" : "primary");
  no.textContent = cancelLabel;
  return new Promise((resolve) => {
    root.answer = false;
    root.resolve = resolve;
    yes.onclick = () => { root.answer = true; root.modal.close(); };
    no.onclick = () => root.modal.close();
    root.modal.open(no);   // safe choice focused first
  });
}

// Busy state for a button: keeps its width, shows a spinner and a progress label.
function setBusy(btn, busy, label) {
  if (busy) {
    btn.dataset.idle = btn.innerHTML;
    btn.style.minWidth = `${btn.offsetWidth}px`;
    btn.innerHTML = icon("loader-circle");
    btn.append(el("span", "", label));
    btn.classList.add("busy");
    btn.disabled = true;
  } else if (btn.dataset.idle != null) {
    btn.innerHTML = btn.dataset.idle;
    delete btn.dataset.idle;
    btn.classList.remove("busy");
    btn.disabled = false;
  }
}
