const view = document.getElementById("view");
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = s => {
  if (s == null) return "";
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60, p = n => String(n).padStart(2, "0");
  return h ? `${h}:${p(m)}:${p(x)}` : `${m}:${p(x)}`;
};

let sb;

async function api(path, init = {}) {
  const { data } = await sb.auth.getSession();
  const headers = new Headers(init.headers || {});
  if (data.session) headers.set("Authorization", "Bearer " + data.session.access_token);
  if (typeof init.body === "string") headers.set("Content-Type", "application/json");
  const res = await fetch(path, { ...init, headers });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || `Request failed (${res.status})`);
  }
  return res.json();
}

const STAGES = {
  discover: ["Discover", "Search topics, creators and videos worth investigating.", "a later version"],
  analysis: ["Video analysis", "Moments, context and editorial evaluation for one video.", "v0.2"],
  multi: ["Multi-video research", "Find related, contrasting and building moments across sources.", "v0.4"],
  library: ["Clip library", "Selected moments with source and timestamps.", "v0.6"],
  collections: ["Collections", "Order moments from several videos into a compilation.", "v0.4"],
  export: ["Export centre", "CapCut editing briefs, timestamp sheets and subtitles.", "v0.6"],
};

function login() {
  view.innerHTML = `
    <h1>Sign in</h1>
    <p class="muted">Your research stays private to your account.</p>
    <div class="col">
      <input id="email" type="email" placeholder="Email" autocomplete="email">
      <input id="pw" type="password" placeholder="Password" autocomplete="current-password">
      <p class="err" id="err"></p>
      <div class="row"><button id="in">Sign in</button><button id="up" class="secondary">Create account</button></div>
    </div>`;
  const go = async mode => {
    const creds = { email: view.querySelector("#email").value, password: view.querySelector("#pw").value };
    const { error } = mode === "in" ? await sb.auth.signInWithPassword(creds) : await sb.auth.signUp(creds);
    if (error) view.querySelector("#err").textContent = error.message;
    else location.hash = "#/";
  };
  view.querySelector("#in").onclick = () => go("in");
  view.querySelector("#up").onclick = () => go("up");
}

async function dashboard() {
  view.innerHTML = `
    <h1>Research projects</h1>
    <p class="muted">One project holds the videos you are investigating for a clip or compilation.</p>
    <div class="col" style="margin-bottom:1rem">
      <input id="name" placeholder="Project name, e.g. The psychology of money">
      <input id="topic" placeholder="Topic (optional)">
      <div><button id="create" disabled>Create project</button></div>
    </div>
    <p class="err" id="err"></p>
    <div id="list"></div>
    <h2>Telegram</h2>
    <p class="muted">Run Clip Intelligence from Telegram with the same projects and results.</p>
    <button id="tg" class="secondary">Link Telegram</button>
    <div id="tgbox"></div>`;
  const name = view.querySelector("#name"), btn = view.querySelector("#create");
  name.oninput = () => (btn.disabled = !name.value.trim());
  const load = async () => {
    try {
      const rows = await api("/projects");
      view.querySelector("#list").innerHTML = rows.length
        ? rows.map(p => `<a class="item" href="#/project/${esc(p.id)}"><strong>${esc(p.name)}</strong><span class="muted">${esc(p.topic || "No topic set")}</span></a>`).join("")
        : `<p class="muted">No projects yet. Create one above, then add YouTube links.</p>`;
    } catch (e) {
      view.querySelector("#err").innerHTML = esc(e.message) + (e.message.includes("Sign in") ? ` <a href="#/login">Go to sign in</a>` : "");
    }
  };
  btn.onclick = async () => {
    try {
      await api("/projects", { method: "POST", body: JSON.stringify({ name: name.value, topic: view.querySelector("#topic").value || null }) });
      name.value = ""; view.querySelector("#topic").value = ""; btn.disabled = true; load();
    } catch (e) { view.querySelector("#err").textContent = e.message; }
  };
  load();
  view.querySelector("#tg").onclick = async () => {
    const box = view.querySelector("#tgbox");
    try {
      const t = await api("/telegram/link-token", { method: "POST" });
      box.innerHTML = (t.deep_link ? `<p><a class="btn" href="${esc(t.deep_link)}" target="_blank" rel="noopener">Open Telegram and link</a></p>` : "") +
        `<p class="muted">Or send this to the bot (valid 10 minutes, single use):</p><p><code>/link ${esc(t.token)}</code></p>`;
    } catch (e) { box.innerHTML = `<p class="err">${esc(e.message)}</p>`; }
  };
}

async function project(id) {
  view.innerHTML = `
    <h1>Add videos</h1>
    <p class="muted">Paste one or more YouTube links. Optional title: <code>link | My title</code> (marked unverified).</p>
    <textarea id="urls" placeholder="https://www.youtube.com/watch?v=…"></textarea>
    <div style="margin:.75rem 0"><button id="add" disabled>Add videos</button></div>
    <p class="err" id="err"></p><div id="results"></div>
    <h2>Videos in this project</h2><div id="videos"></div>`;
  const urls = view.querySelector("#urls"), add = view.querySelector("#add"), err = view.querySelector("#err");
  urls.oninput = () => (add.disabled = !urls.value.trim());

  async function load() {
    try {
      const vids = await api(`/projects/${id}/videos`);
      const box = view.querySelector("#videos");
      box.innerHTML = vids.length ? vids.map(v => {
        const ready = v.status !== "needs_transcript";
        return `<div class="item ${ready ? "ready" : "missing"}">
          <strong>${esc(v.title)}</strong>
          <span class="muted">${esc(v.channel_name || "")}${v.duration_seconds ? " · " + fmt(v.duration_seconds) : ""}</span>
          ${v.metadata_source === "manual" ? `<span class="badge missing">Unverified title (entered manually)</span>` : ""}
          <div class="badge ${ready ? "ready" : "missing"}">${ready ? "Transcript ready" : "Can’t analyse yet: no transcript"}</div>
          ${v.latest_job ? `<div class="muted">Analysis: ${esc(v.latest_job.status.replace(/_/g, " "))}</div>` : ""}
          ${ready && !(v.latest_job && ["queued","analysing","validating","received"].includes(v.latest_job.status)) ? `<button class="analyse secondary" data-id="${esc(v.id)}">Analyse</button>` : ""}
          ${ready ? "" : `<details data-id="${esc(v.id)}"><summary>Add transcript</summary>
            <p class="muted">Upload an .srt, .vtt or .txt file, or paste the transcript. Files with timings give the most accurate timestamps.</p>
            <input type="file" accept=".srt,.vtt,.txt">
            <textarea placeholder="Or paste transcript text" style="margin-top:.5rem"></textarea>
            <div style="margin-top:.5rem"><button class="save">Save transcript</button></div></details>`}
        </div>`;
      }).join("") : `<p class="muted">No videos yet.</p>`;

      box.querySelectorAll(".analyse").forEach(b => b.onclick = async () => {
        b.disabled = true; err.textContent = "";
        try { await api(`/videos/${b.dataset.id}/analyze`, { method: "POST" }); load(); }
        catch (e) { err.textContent = e.message; b.disabled = false; }
      });
      box.querySelectorAll("details").forEach(d => {
        const send = async body => {
          err.textContent = "";
          try { await api(`/videos/${d.dataset.id}/transcript`, { method: "POST", body }); load(); }
          catch (e) { err.textContent = e.message; }
        };
        d.querySelector("input[type=file]").onchange = e => {
          if (!e.target.files[0]) return;
          const f = new FormData(); f.append("file", e.target.files[0]); send(f);
        };
        d.querySelector(".save").onclick = () => {
          const t = d.querySelector("textarea").value.trim();
          if (!t) return;
          const f = new FormData(); f.append("text", t); send(f);
        };
      });
    } catch (e) { err.textContent = e.message; }
  }

  add.onclick = async () => {
    add.disabled = true; add.textContent = "Checking…"; err.textContent = "";
    try {
      const res = await api(`/projects/${id}/videos`, {
        method: "POST", body: JSON.stringify({ urls: [urls.value] }),
      });
      view.querySelector("#results").innerHTML =
        res.filter(r => !r.ok).map(r => `<p class="err">${esc(r.url)}: ${esc(r.reason)}</p>`).join("") +
        (res.some(r => r.reused) ? `<p class="muted">Some videos were already researched, so their saved data was reused.</p>` : "");
      urls.value = ""; load();
    } catch (e) { err.textContent = e.message; }
    add.textContent = "Add videos"; add.disabled = !urls.value.trim();
  };
  load();
}

function route() {
  const hash = location.hash.replace(/^#\/?/, "");
  document.querySelectorAll("#nav a").forEach(a => {
    const h = a.getAttribute("href").replace(/^#\/?/, "");
    const on = h === hash || (h === "" && hash.startsWith("project"));
    on ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current");
  });
  if (hash === "login") return login();
  if (hash.startsWith("project/")) return project(hash.split("/")[1]);
  if (STAGES[hash]) {
    const [t, i, a] = STAGES[hash];
    view.innerHTML = `<h1>${t}</h1><p>${i}</p><div class="stage">Arrives in ${a}.</div>`;
    return;
  }
  dashboard();
}

(async () => {
  const cfg = await (await fetch("/config")).json();
  sb = supabase.createClient(cfg.supabase_url, cfg.supabase_anon_key);
  window.addEventListener("hashchange", route);
  if ("serviceWorker" in navigator) { /* offline support arrives in a later version */ }
  route();
})();
