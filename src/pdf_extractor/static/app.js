"use strict";
document.addEventListener("submit", e => {
  const q = e.target.dataset.confirm;
  if (q && !confirm(q)) e.preventDefault();
});
document.addEventListener("change", e => { if (e.target.dataset.go !== undefined && e.target.value) location = e.target.value; });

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
