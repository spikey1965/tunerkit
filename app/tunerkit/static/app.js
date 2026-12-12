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
  player.play().catch(() => { player.muted = true; player.play().catch(() => say("Press play to start.")); });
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
