"use strict";
document.addEventListener("submit", e => {
  const q = e.target.dataset.confirm;
  if (q && !confirm(q)) e.preventDefault();
});
document.addEventListener("change", e => { if (e.target.dataset.go !== undefined && e.target.value) location = e.target.value; });

// Warn before losing a long paste.
for (const f of document.querySelectorAll("form[data-guard]")) {
  let dirty = false;
  f.addEventListener("input", () => { dirty = true; });
  f.addEventListener("submit", () => { dirty = false; });
  addEventListener("beforeunload", e => { if (dirty) e.preventDefault(); });
}
document.addEventListener("change", async e => {
  const id = e.target.dataset.fill;
  if (!id || !e.target.files.length) return;
  const box = document.getElementById(id), text = await e.target.files[0].text();
  box.value = box.value ? box.value + "\n\n" + text : text;
  e.target.value = "";
});
document.addEventListener("click", e => {
  const player = document.getElementById("player");
  if (e.target.dataset.seek && player) { player.currentTime = +e.target.dataset.seek; player.play(); }
});

document.addEventListener("click", e => {
  const form = document.getElementById("wrong");
  if (!e.target.dataset.line || !form) return;
  form.line.value = e.target.dataset.line;
  form.hidden = false;
  e.target.closest("p").after(form);
  form.speaker.focus();
});

const drop = document.getElementById("drop");
if (drop) {
  const input = drop.querySelector("input"), chosen = document.getElementById("chosen");
  const show = () => { chosen.textContent = [...input.files].map(f => f.name).join(", ") || "You can pick several at once."; };
  input.addEventListener("change", show);
  for (const t of ["dragenter", "dragover"]) drop.addEventListener(t, e => { e.preventDefault(); drop.classList.add("over"); });
  for (const t of ["dragleave", "drop"]) drop.addEventListener(t, () => drop.classList.remove("over"));
  drop.addEventListener("drop", e => { e.preventDefault(); input.files = e.dataTransfer.files; show(); });
}

const queue = document.getElementById("queue");
if (queue) {
  const labels = {waiting: "Waiting", working: "Working", complete: "Complete", needs_review: "Needs review", failed: "Failed", cancelled: "Cancelled"};
  const style = {complete: "ok", needs_review: "warn", failed: "bad"};
  const base = queue.dataset.base, body = queue.querySelector("tbody");
  let wasBusy = false, last = "";
  const el = (tag, text, cls) => { const n = document.createElement(tag); if (text) n.textContent = text; if (cls) n.className = cls; return n; };
  const act = (job, name, label) => {
    const f = el("form"); f.method = "post"; f.action = `${base}job/${job.id}/${name}`; f.append(el("button", label)); return f;
  };
  const poll = async () => {
    let busy = wasBusy;
    try {
      const jobs = await (await fetch(queue.dataset.status)).json(), now = JSON.stringify(jobs);
      busy = jobs.some(j => j.state === "waiting" || j.state === "working");
      queue.hidden = !jobs.length;
      if (now !== last) {
        last = now;
        body.replaceChildren(...jobs.map(j => {
          const tr = el("tr"), st = el("td"), what = el("td"), acts = el("td");
          st.append(el("span", labels[j.state], "badge " + (style[j.state] || "")));
          what.textContent = j.state === "working" && j.total ? `Page ${j.done} of ${j.total}` : j.message;
          if (j.package) { const a = el("a", "Review"); a.href = `${base}package/${encodeURIComponent(j.package)}`; acts.append(a); }
          else if (j.state === "waiting" || j.state === "working") acts.append(act(j, "cancel", "Cancel"));
          else acts.append(act(j, "retry", "Try again"));
          tr.append(el("td", j.name), st, what, acts); return tr;
        }));
      }
      if (wasBusy && !busy) { location.reload(); return; }   // refresh the package list
      wasBusy = busy;
    } catch { /* the app may be restarting; keep trying */ }
    setTimeout(poll, busy ? 1000 : 4000);
  };
  poll();
}

const recs = document.getElementById("recordings");
if (recs) {
  const poll = async () => {
    try {
      const s = await (await fetch(recs.dataset.status)).json(), box = document.getElementById("installing");
      if (!!box !== !!s.installing) { location.reload(); return; }
      if (box) box.textContent = s.installing;
      for (const r of s.rows) {
        const tr = recs.querySelector(`tr[data-id="${r.id}"]`);
        if (!tr || tr.dataset.state !== r.state || tr.dataset.step !== r.step) { location.reload(); return; }
        if (r.state !== "done") tr.querySelector(".progress").textContent = r.text;
      }
      if (!s.installing && !s.rows.some(r => r.state === "waiting" || r.state === "working")) return;
    } catch { /* the app may be restarting; keep trying */ }
    setTimeout(poll, 2000);
  };
  poll();
}
