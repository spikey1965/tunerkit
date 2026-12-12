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
