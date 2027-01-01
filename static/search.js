// The console's Search tab: everything the wardriving Pis have scanned, from
// the scans database (/api/scans/*, scans_api.py). Also switches the tabs.
(() => {
  "use strict";

  const PAGE = 50, TYPING_MS = 300;
  const KINDS = { WIFI: ["info", "wi-fi"], BLE: ["idle", "ble"], BT: ["ok", "bluetooth"] };
  const $ = id => document.getElementById(id);
  const esc = value => String(value ?? "").replace(/[&<>"']/g, char => `&#${char.charCodeAt(0)};`);
  const num = value => value == null ? "—" : Number(value).toLocaleString();
  const plural = (count, word) => `${num(count)} ${word}${count === 1 ? "" : "s"}`;
  const when = at => at ? new Date(at * 1000).toLocaleString([], { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "—";
  const form = $("sr-form"), results = $("sr-results");
  let offset = 0, asking = null, typing = null, started = false;

  async function ask(path, options) {
    const res = await fetch(`/api/scans/${path}`, options);
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.error || `HTTP ${res.status}`);
    return body;
  }

  // A day picked in the form, as epoch seconds at its local midnight.
  const midnight = (day, plusDays = 0) => {
    if (!day) return "";
    const [year, month, date] = day.split("-").map(Number);
    return new Date(year, month - 1, date + plusDays).getTime() / 1000;
  };

  function wanted() {
    const field = new FormData(form);
    field.set("since", midnight(field.get("since")));
    field.set("until", midnight(field.get("until"), 1));
    field.set("limit", PAGE);
    field.set("offset", offset);
    return new URLSearchParams(field);
  }

  function kind(type) {
    const [look, label] = KINDS[type] || ["off", type];
    return `<span class="verdict ${look}">${esc(label)}</span>`;
  }

  function row(device) {
    return `<tr><td class="name"><button class="sr-open" type="button" data-device="${device.id}" aria-expanded="false">${
      device.name ? esc(device.name) : '<span class="sr-none">no name</span>'}</button></td>
      <td>${esc(device.mac)}</td><td>${kind(device.type)}</td><td class="num">${num(device.sightings)}</td>
      <td class="num">${num(device.drives)}</td><td class="num">${device.best_rssi == null ? "—" : `${device.best_rssi} dBm`}</td>
      <td>${when(device.first_seen)}</td><td>${when(device.last_seen)}</td></tr>`;
  }

  function show(found) {
    if (!found.devices.length) { results.innerHTML = '<div class="empty">Nothing matches.</div>'; return; }
    const last = offset + found.devices.length;
    results.innerHTML = `<div class="table-wrap"><table><thead><tr><th>Name</th><th>Address</th><th>Type</th>
      <th class="num">Sightings</th><th class="num">Drives</th><th class="num">Best signal</th><th>First heard</th><th>Last heard</th>
      </tr></thead><tbody>${found.devices.map(row).join("")}</tbody></table></div>
      <div class="sr-pages"><button class="toggle" type="button" data-page="-1" ${offset ? "" : "disabled"}>Previous page</button>
      <span>${num(offset + 1)}–${num(last)} of ${num(found.total)}</span>
      <button class="toggle" type="button" data-page="1" ${last < found.total ? "" : "disabled"}>Next page</button></div>`;
  }

  async function search() {
    clearTimeout(typing);
    if (asking) asking.abort();
    const mine = asking = new AbortController();
    results.setAttribute("aria-busy", "true");
    try {
      const found = await ask(`search?${wanted()}`, { signal: mine.signal });
      show(found);
      $("sr-meta").textContent = plural(found.total, "device");
    } catch (error) {
      if (error.name === "AbortError") return;  // a newer search took over
      $("sr-meta").textContent = "";
      results.innerHTML = `<div class="src-err">Search failed: ${esc(error.message)}</div>`;
    }
    results.removeAttribute("aria-busy");
  }
  const fromTheTop = () => { offset = 0; search(); };

  function place(heard) {
    if (heard.lat == null) return "no fix";
    const spot = `${heard.lat.toFixed(5)}, ${heard.lon.toFixed(5)}`;
    const map = `https://www.openstreetmap.org/?mlat=${heard.lat}&mlon=${heard.lon}#map=18/${heard.lat}/${heard.lon}`;
    return `<a href="${map}" target="_blank" rel="noopener noreferrer">${spot}</a>`;
  }

  function details(device) {
    const others = device.names.filter(name => name !== device.name);
    const shown = device.heard.length < device.sightings ? ` · the newest ${num(device.heard.length)} shown` : "";
    return `<div class="note">${esc(device.auth || "no security listed")} · ${plural(device.sightings, "sighting")} on ${
      plural(device.drives, "drive")}${shown}${others.length ? `<br>also called ${others.map(esc).join(", ")}` : ""}</div>
      <div class="sr-heard"><table><thead><tr><th>Heard</th><th>By</th><th>Where</th><th class="num">Signal</th><th class="num">Channel</th><th>Drive</th></tr></thead>
      <tbody>${device.heard.map(heard => `<tr><td>${when(heard.seen)}</td><td>${esc(heard.pi)}</td><td>${place(heard)}</td>
        <td class="num">${heard.rssi == null ? "—" : `${heard.rssi} dBm`}</td><td class="num">${heard.channel || "—"}</td><td>${esc(heard.file)}</td></tr>`).join("")}</tbody></table></div>`;
  }

  async function toggleDevice(button) {
    const line = button.closest("tr"), open = button.getAttribute("aria-expanded") === "true";
    button.setAttribute("aria-expanded", String(!open));
    if (open) { line.nextElementSibling.remove(); return; }
    line.insertAdjacentHTML("afterend", '<tr class="sr-detail"><td colspan="8"><div class="empty">Loading…</div></td></tr>');
    const cell = line.nextElementSibling.firstElementChild;
    try {
      cell.innerHTML = details(await ask(`devices/${button.dataset.device}`));
    } catch (error) {
      cell.innerHTML = `<div class="src-err">Couldn't load it: ${esc(error.message)}</div>`;
    }
  }

  async function summarize() {
    try {
      const held = await ask("summary");
      $("sr-held").textContent = `${plural(held.devices, "device")} · ${plural(held.sightings, "sighting")} · ${
        held.pis.map(pi => `${pi.pi} ${plural(pi.drives, "drive")}, last heard ${when(pi.last_heard)}`).join(" · ") || "no drives yet"}`;
      const picked = form.elements.pi.value;
      form.elements.pi.innerHTML = `<option value="">Both</option>${held.pis.map(pi => `<option>${esc(pi.pi)}</option>`).join("")}`;
      form.elements.pi.value = picked;
    } catch (error) {
      $("sr-held").textContent = "";  // the search itself says what's wrong
    }
  }

  form.addEventListener("submit", event => { event.preventDefault(); fromTheTop(); });
  form.addEventListener("reset", () => setTimeout(fromTheTop));  // once the fields are empty
  form.addEventListener("change", event => { if (event.target.name !== "text") fromTheTop(); });
  form.elements.text.addEventListener("input", () => { clearTimeout(typing); typing = setTimeout(fromTheTop, TYPING_MS); });
  results.addEventListener("click", event => {
    const device = event.target.closest("[data-device]"), page = event.target.closest("[data-page]");
    if (device) toggleDevice(device);
    if (page) { offset = Math.max(0, offset + Number(page.dataset.page) * PAGE); search(); }
  });

  // The tab is in the address (#search), so a reload or a bookmark keeps it.
  function showTab() {
    const searching = location.hash === "#search";
    $("tab-status").hidden = searching;
    $("tab-search").hidden = !searching;
    document.querySelectorAll(".tabs a").forEach(tab => {
      if ((tab.hash === "#search") === searching) tab.setAttribute("aria-current", "page");
      else tab.removeAttribute("aria-current");
    });
    if (searching) {
      if (!started) { started = true; summarize(); search(); }
      form.elements.text.focus({ preventScroll: true });
    }
    window.dispatchEvent(new Event("tabchange"));
  }
  window.addEventListener("hashchange", showTab);
  showTab();
})();
