// copy buttons, select-all, confirm prompts, live sessions on the dashboard (no inline scripts: CSP)
document.addEventListener("click", e => {
  const c = e.target.closest("[data-copy]");
  if (c) { navigator.clipboard.writeText(c.dataset.copy).then(() => { const t = c.textContent; c.textContent = "Copied"; setTimeout(() => c.textContent = t, 1200); }); }
});
document.addEventListener("submit", e => {
  const m = e.submitter && e.submitter.dataset.confirm || e.target.dataset.confirm;
  if (m && !confirm(m)) e.preventDefault();
});
document.addEventListener("change", e => {
  if (e.target.id === "all") document.querySelectorAll("input[name=ids]").forEach(b => b.checked = e.target.checked);
});
const live = document.getElementById("sessions");
if (live) setInterval(async () => {
  try {
    const r = await fetch("/api/sessions"); if (!r.ok) return;
    const d = await r.json();
    live.replaceChildren(...(d.sessions.length ? d.sessions.map(s => {
      const tr = document.createElement("tr");
      [s.channel, s.source + " · " + s.stream, s.mode, s.viewers.join(", "), Math.round(s.seconds / 60) + " min", s.kbps + " kbit/s"]
        .forEach(v => { const td = document.createElement("td"); td.textContent = v; tr.appendChild(td); });
      const act = document.createElement("td");
      if (s.mode === "Plex share") {
        const f = document.createElement("form"); f.method = "post"; f.action = "/sessions/share-stop"; f.className = "inline";
        for (const [n, v] of [["source_id", s.source_id], ["item", s.item]]) {
          const i = document.createElement("input"); i.type = "hidden"; i.name = n; i.value = v; f.appendChild(i);
        }
        const b = document.createElement("button"); b.textContent = "Stop"; b.title = "Free this connection now"; f.appendChild(b);
        act.appendChild(f);
      }
      tr.appendChild(act);
      return tr;
    }) : [(() => { const tr = document.createElement("tr"); const td = document.createElement("td"); td.colSpan = 7; td.className = "mut"; td.textContent = "Nothing playing."; tr.appendChild(td); return tr; })()]));
  } catch (_) {}
}, 5000);

// browser player
const player = document.getElementById("player");
if (player) {
  const msg = document.getElementById("player-msg");
  const say = (t, bad) => { msg.textContent = t; msg.className = "small " + (bad ? "bad" : "mut"); };
  player.addEventListener("playing", () => say(""));
  player.addEventListener("waiting", () => say("Buffering…"));
  player.addEventListener("error", () => say("This channel didn't play in the browser. Its stream may be down, or its video (often HEVC/H.265) isn't supported by this browser.", true));
  // audio language: the browser's choice is remembered; the list appears when the channel has more than one track
  const box = document.getElementById("audio-box"), pick = document.getElementById("audio-pick");
  const start = q => { player.src = player.dataset.src + q; player.play().catch(() => { player.muted = true; player.play().catch(() => say("Press play to start.")); }); };
  let saved = ""; try { saved = localStorage.getItem("tk_audio") || ""; } catch (e) { /* private mode */ }
  start(saved ? "?lang=" + encodeURIComponent(saved) : "");
  let asked = false;
  player.addEventListener("playing", () => {
    if (asked) return; asked = true;
    setTimeout(() => fetch(player.dataset.audio, { credentials: "same-origin" }).then(r => r.json()).then(d => {
      if (!d.tracks || d.tracks.length < 2) return;
      pick.innerHTML = "";
      let sel = 0;
      d.tracks.forEach(t => { const o = document.createElement("option"); o.value = t.i; o.textContent = t.label; o.dataset.code = t.code; pick.appendChild(o); });
      const i = d.tracks.findIndex(t => t.code && t.code === saved);
      if (i >= 0) sel = i;
      pick.value = String(sel);
      box.hidden = false;
    }).catch(() => {}), 1500);
  });
  if (pick) pick.addEventListener("change", () => {
    const o = pick.options[pick.selectedIndex];
    try { if (o.dataset.code) localStorage.setItem("tk_audio", o.dataset.code); } catch (e) { /* private mode */ }
    say("Switching audio…");
    start("?a=" + pick.value);
  });
  const jump = document.getElementById("jump-to");
  if (jump) jump.addEventListener("change", () => { location.href = "/watch/" + jump.value; });
  document.addEventListener("keydown", e => {
    if (e.target.closest("input,select,textarea")) return;
    const a = document.querySelector(e.key === "ArrowLeft" ? "a[title='Previous channel']" : e.key === "ArrowRight" ? "a[title='Next channel']" : null);
    if (a) location.href = a.href;
  });
}

// Add source: Xtream-only fields show only when Xtream is picked
(function () {
  var kind = document.getElementById("src-kind");
  if (!kind) return;
  function sync() {
    document.querySelectorAll(".xt-only").forEach(function (el) { el.hidden = kind.value !== "xtream"; });
  }
  kind.addEventListener("change", sync); sync();
})();

// Tidy names: choose the first suggestion for every row, or clear all choices
(function () {
  function setAll(fn) { document.querySelectorAll("select.name-pick").forEach(fn); }
  var first = document.getElementById("names-first"), skip = document.getElementById("names-skip");
  if (first) first.addEventListener("click", function () {
    setAll(function (s) { s.selectedIndex = 1; });
  });
  if (skip) skip.addEventListener("click", function () { setAll(function (s) { s.selectedIndex = 0; }); });
})();

// Films and series player: say so when the browser can't play the file; go to the next episode at the end
(function () {
  var v = document.getElementById("vod-video");
  if (!v) return;
  var err = document.getElementById("vod-error");
  v.addEventListener("error", function () { if (err) err.hidden = false; });
  if (v.dataset.next) v.addEventListener("ended", function () { location.href = v.dataset.next; });
})();

// reorder channels: drag and drop, arrow buttons, quick sorts (no inline scripts: CSP)
const roList = document.getElementById("reorder-list");
if (roList) {
  const field = document.getElementById("reorder-order"), status = document.getElementById("reorder-status");
  const start = field.value;
  const sync = () => {
    field.value = [...roList.children].map(li => li.dataset.id).join(",");
    status.textContent = field.value === start ? "" : "Not saved yet.";
  };
  const put = items => { roList.replaceChildren(...items); sync(); };
  roList.addEventListener("click", e => {
    const b = e.target.closest("button[data-move]"); if (!b) return;
    const li = b.closest("li"), m = b.dataset.move;
    if (m === "up" && li.previousElementSibling) roList.insertBefore(li, li.previousElementSibling);
    else if (m === "down" && li.nextElementSibling) roList.insertBefore(li.nextElementSibling, li);
    else if (m === "top") roList.prepend(li);
    else if (m === "bottom") roList.append(li);
    li.classList.add("ro-moved"); setTimeout(() => li.classList.remove("ro-moved"), 600);
    b.focus(); sync();
  });
  let dragged = null;
  roList.addEventListener("dragstart", e => { dragged = e.target.closest("li"); dragged.classList.add("ro-drag"); e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", dragged.dataset.id); });
  roList.addEventListener("dragend", () => { if (dragged) dragged.classList.remove("ro-drag"); dragged = null; sync(); });
  roList.addEventListener("dragover", e => {
    e.preventDefault(); const over = e.target.closest("li"); if (!dragged || !over || over === dragged) return;
    const r = over.getBoundingClientRect();
    roList.insertBefore(dragged, e.clientY > r.top + r.height / 2 ? over.nextElementSibling : over);
  });
  roList.addEventListener("drop", e => e.preventDefault());
  document.querySelectorAll("button[data-sort]").forEach(b => b.addEventListener("click", () => {
    const items = [...roList.children], s = b.dataset.sort;
    if (s === "az") items.sort((a, c) => a.dataset.name.localeCompare(c.dataset.name, undefined, {numeric: true}));
    else if (s === "za") items.sort((a, c) => c.dataset.name.localeCompare(a.dataset.name, undefined, {numeric: true}));
    else if (s === "fav") items.sort((a, c) => c.dataset.fav - a.dataset.fav);
    else items.sort((a, c) => a.dataset.pos - c.dataset.pos);
    put(items);
  }));
  window.addEventListener("beforeunload", e => { if (field.value !== start && !roList.closest("form").dataset.saving) { e.preventDefault(); e.returnValue = ""; } });
  roList.closest("form").addEventListener("submit", e => { e.currentTarget.dataset.saving = "1"; });
}

// quick setup: show the fields for the chosen kind, filter the group list
document.querySelectorAll(".wiz-form").forEach(f => {
  const sets = f.querySelectorAll("fieldset[data-kind]");
  const show = () => {
    const k = (f.querySelector("input[name=kind]:checked") || {}).value;
    sets.forEach(s => { s.hidden = s.dataset.kind !== k; });
  };
  f.querySelectorAll("input[name=kind]").forEach(r => r.addEventListener("change", show));
  show();
});
const wizFilter = document.getElementById("wiz-filter");
if (wizFilter) wizFilter.addEventListener("input", () => {
  const q = wizFilter.value.trim().toLowerCase();
  document.querySelectorAll(".wiz-groups label[data-g]").forEach(l => { l.hidden = q && !l.dataset.g.includes(q); });
});

// line-ups: show the chosen country's postcode format
document.querySelectorAll("select.country-pick").forEach(sel => sel.addEventListener("change", () => {
  const box = sel.form && sel.form.querySelector(".postcode-pick");
  if (box) { box.placeholder = sel.selectedOptions[0].dataset.example || "postcode"; box.value = ""; }
}));

// info bubbles: tap ⓘ to open, tap anywhere else or press Escape to close; kept on screen
(function () {
  function closeAll(except) {
    document.querySelectorAll(".tip-btn[aria-expanded='true']").forEach(function (b) {
      if (b === except) return;
      b.setAttribute("aria-expanded", "false");
      var box = b.parentNode.querySelector(".tip-box"); if (box) box.hidden = true;
    });
  }
  document.addEventListener("click", function (e) {
    var b = e.target.closest && e.target.closest(".tip-btn");
    if (!b) { if (!(e.target.closest && e.target.closest(".tip-box"))) closeAll(); return; }
    e.preventDefault(); e.stopPropagation();
    var box = b.parentNode.querySelector(".tip-box"); if (!box) return;
    var open = b.getAttribute("aria-expanded") !== "true";
    closeAll(b);
    b.setAttribute("aria-expanded", open ? "true" : "false");
    box.hidden = !open;
    if (open) place(b, box);
  });
  // placed on screen next to the ⓘ, moved left or above when there's no room
  function place(b, box) {
    var r = b.getBoundingClientRect(), w = box.offsetWidth, h = box.offsetHeight, vw = document.documentElement.clientWidth;
    var left = Math.max(8, Math.min(r.left - 10, vw - w - 8)), top = r.bottom + 8;
    var up = top + h > window.innerHeight - 8 && r.top - h - 8 > 0;
    if (up) top = r.top - h - 8;
    box.classList.toggle("up", up);
    box.style.left = left + "px"; box.style.top = top + "px";
    box.style.setProperty("--ax", Math.max(10, Math.min(w - 10, r.left + r.width / 2 - left)) + "px");
  }
  window.addEventListener("scroll", function () { closeAll(); }, { passive: true });
  window.addEventListener("resize", function () { closeAll(); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeAll(); });
})();

// 0.5.1 home screen app: service worker (offline page only) + "Get the app" with the steps for this device
if ("serviceWorker" in navigator && isSecureContext) navigator.serviceWorker.register("/sw.js").catch(() => {});
(() => {
  const btn = document.getElementById("getApp"), dlg = document.getElementById("appDlg"), box = document.getElementById("appDlgB");
  if (!btn || !dlg || !dlg.showModal) return;
  const ua = navigator.userAgent, ios = /iPhone|iPad|iPod/.test(ua) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const android = /Android/.test(ua), mac = /Macintosh/.test(ua) && !ios;
  const safari = /Safari/.test(ua) && !/Chrome|Chromium|CriOS|Edg|FxiOS|Firefox/.test(ua);
  const firefox = /Firefox|FxiOS/.test(ua), edge = /Edg\//.test(ua);
  const inApp = matchMedia("(display-mode: standalone)").matches || matchMedia("(display-mode: window-controls-overlay)").matches || navigator.standalone === true;
  if (inApp) return;                         // already opened as the app: no button
  let prompt = null;
  btn.hidden = false;
  addEventListener("beforeinstallprompt", e => { e.preventDefault(); prompt = e; });
  addEventListener("appinstalled", () => { btn.hidden = true; prompt = null; if (dlg.open) dlg.close(); });
  const SHARE = '<svg viewBox="0 0 24 24" aria-hidden="true" width="18" height="18" style="vertical-align:-3px"><path d="M12 3v12M8 7l4-4 4 4" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><path d="M6 11H5v10h14V11h-1" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/></svg>';
  const head = '<h2 id="appDlgT"><img src="/static/pwa/icon-192.png" alt="">Tunerkit as an app</h2><p>Put it on your home screen or desktop. It opens full screen in its own window, with its own icon, straight to the TV Guide.</p>';
  const foot = '<p class="note">It works wherever this page works: at home, or away through your VPN. Signed out? Sign in once inside the app.</p><div class="acts"><button type="button" id="appClose">Close</button></div>';
  function body() {
    if (prompt) return head + '<div class="acts"><button type="button" class="primary" id="appGo">Install Tunerkit</button></div>' + foot;
    if (ios) return head + `<ol><li>Tap <b>Share</b> ${SHARE} (at the bottom on an iPhone, at the top on an iPad).</li><li>Scroll down and tap <b>Add to Home Screen</b>.</li><li>Tap <b>Add</b>.</li></ol>` +
      (safari ? "" : '<p class="note">In Chrome or another browser on iPhone, the Share button is in the address bar or the menu.</p>') + foot;
    if (!isSecureContext) return head + '<p>Your browser only installs apps from an <b>https://</b> address, and this page is plain http.</p><ul>' +
      '<li><b>Chrome or Edge:</b> menu <b>⋮</b> → <b>Cast, save and share</b> → <b>Create shortcut</b> (Edge: <b>Apps</b> → <b>Install this site as an app</b>), and tick <b>Open as window</b>.</li>' +
      '<li><b>iPhone and iPad</b> can add it to the home screen from http too: Share → Add to Home Screen.</li>' +
      '<li>For the full app everywhere, open Tunerkit through HTTPS, for example behind a reverse proxy.</li></ul>' + foot;
    if (android) return head + '<ol><li>Open the browser menu <b>⋮</b>.</li><li>Tap <b>Install app</b> or <b>Add to Home screen</b>.</li></ol>' + foot;
    if (mac && safari) return head + '<ol><li>In Safari, open the <b>File</b> menu.</li><li>Choose <b>Add to Dock</b>.</li></ol>' + foot;
    if (firefox) return head + '<p>Firefox on a computer can’t install web apps. Open Tunerkit in <b>Chrome</b> or <b>Edge</b> and press this button again.</p>' + foot;
    return head + (edge ? '<ol><li>Click the <b>app icon</b> at the right of the address bar,</li><li>or open the menu <b>…</b> → <b>Apps</b> → <b>Install this site as an app</b>.</li></ol>'
                        : '<ol><li>Click the <b>install icon</b> at the right of the address bar,</li><li>or open the menu <b>⋮</b> → <b>Cast, save and share</b> → <b>Install page as app</b>.</li></ol>') + foot;
  }
  btn.addEventListener("click", () => {
    box.innerHTML = body();
    const go = document.getElementById("appGo");
    if (go) go.addEventListener("click", async () => {
      const p = prompt; prompt = null; dlg.close();
      try { await p.prompt(); const r = await p.userChoice; if (r && r.outcome === "accepted") btn.hidden = true; } catch (e) { /* closed */ }
    });
    document.getElementById("appClose").addEventListener("click", () => dlg.close());
    dlg.showModal();
  });
  dlg.addEventListener("click", e => { if (e.target === dlg) dlg.close(); });
})();

// 0.5.1 catch-up player: past shows from the provider's archive
(() => {
  const v = document.getElementById("cu-player");
  if (!v) return;
  const msg = document.getElementById("cu-msg"), pos = document.getElementById("cu-pos");
  const say = (t, bad) => { msg.textContent = t; msg.className = "small " + (bad ? "bad" : "mut"); };
  v.addEventListener("playing", () => say(""));
  v.addEventListener("waiting", () => say("Buffering…"));
  v.addEventListener("error", () => say("Your provider didn't send this show. It may be older than its catch-up keeps, or this channel isn't archived after all.", true));
  const o = +(pos && pos.dataset.o || 0), len = +(pos && pos.dataset.len || 0);
  v.addEventListener("timeupdate", () => { if (pos) pos.textContent = `${o + Math.floor(v.currentTime / 60)} of ${len} min`; });
  v.src = v.dataset.src;
  v.play().catch(() => { v.muted = true; v.play().catch(() => say("Press play to start.")); });
})();
