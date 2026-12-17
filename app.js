const view = document.getElementById("view");
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const p2 = n => String(n).padStart(2, "0");
const fmt = s => {
  if (s == null) return "";
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
  return h ? `${h}:${p2(m)}:${p2(x)}` : `${m}:${p2(x)}`;
};
const tc = s => {
  const ms = Math.round(s * 1000), h = Math.floor(ms / 3600000), m = Math.floor(ms % 3600000 / 60000),
    x = Math.floor(ms % 60000 / 1000);
  return `${p2(h)}:${p2(m)}:${p2(x)}.${String(ms % 1000).padStart(3, "0")}`;
};
const STATUS = { received: "Received", validating: "Validating", waiting_for_transcript: "Waiting for transcript",
  queued: "Queued", transcribing: "Transcribing", analysing: "Analysing", completed: "Completed", failed: "Failed" };
const ACTIVE = ["received", "validating", "queued", "transcribing", "analysing"];
const SOON = {
  discover: ["Discover", "Search topics, creators and videos worth investigating."],
  multi: ["Multi-video research", "Find related, contrasting and building moments across sources."],
  collections: ["Collections", "Order moments from several videos into a compilation."],
  export: ["Export centre", "CapCut editing briefs, timestamp sheets and subtitles."],
};

let sb, pollTimer = null, AI = false;
const stopPolling = () => { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } };
const poll = fn => { stopPolling(); pollTimer = setInterval(fn, 4000); };

async function api(path, init = {}) {
  const { data } = await sb.auth.getSession();
  const headers = new Headers(init.headers || {});
  if (data.session) headers.set("Authorization", "Bearer " + data.session.access_token);
  if (typeof init.body === "string") headers.set("Content-Type", "application/json");
  let res;
  try { res = await fetch(path, { ...init, headers }); }
  catch { throw new Error("Can't reach the server. Check your connection and try again."); }
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || `Request failed (${res.status})`);
  }
  return res.json();
}

const ytAt = (v, s) => `https://youtu.be/${encodeURIComponent(v.youtube_id)}?t=${Math.floor(s)}`;

function clipCard(c, video) {
  const dims = Object.entries(c.dimensions || {}).map(([k, v]) => `${esc(k)} ${Math.round(v)}`).join(" · ");
  const weak = (c.weaknesses || []).map(w => esc(w.replace(/_/g, " "))).join(", ");
  const copy = `${c.title}\nStart ${tc(c.start)}\nEnd   ${tc(c.end)}\nLength ${c.duration.toFixed(1)}s\n${ytAt(video, c.start)}`;
  return `<div class="item ${c.decision === "selected" ? "ready" : ""}" data-clip="${esc(c.id)}" data-dec="${esc(c.decision || "")}">
    <strong>${esc(c.title)}</strong>
    ${c.near_miss ? `<span class="badge missing">Below the quality bar: shown only because nothing scored higher</span>` : ""}
    <span><code>${tc(c.start)} → ${tc(c.end)}</code> · ${c.duration.toFixed(1)}s · score <b>${Math.round(c.total)}</b>/100</span>
    ${c.hook ? `<span class="muted">Hook (optional suggestion): ${esc(c.hook)}</span>` : ""}
    <span class="muted">Opens: “${esc(c.first_words)}…” · Ends: “…${esc(c.last_words)}”</span>
    ${c.rationale ? `<span>${esc(c.rationale)}</span>` : ""}
    <span class="muted">${esc(dims)}</span>
    ${weak ? `<span class="badge missing">${weak}</span>` : ""}
    <span class="muted">Timestamps: ${esc(c.confidence)} · ${esc(c.confidence_note)}</span>
    <div class="row" style="margin-top:.4rem">
      <a class="btn" href="${ytAt(video, c.start)}" target="_blank" rel="noopener">▶ Check start</a>
      <a class="btn secondary" href="${ytAt(video, Math.max(0, c.end - 8))}" target="_blank" rel="noopener">⏮ Check end</a>
      <button class="secondary copy" data-t="${esc(copy)}">Copy timestamps</button>
      <button class="secondary dec" data-d="selected">${c.decision === "selected" ? "Selected ✓" : "Select"}</button>
      <button class="secondary dec" data-d="rejected">${c.decision === "rejected" ? "Rejected ✓" : "Reject"}</button>
    </div></div>`;
}

function wireClips(root, reload, errEl) {
  root.querySelectorAll(".copy").forEach(b => b.onclick = async () => {
    try { await navigator.clipboard.writeText(b.dataset.t); b.textContent = "Copied ✓"; }
    catch { b.textContent = "Copy failed"; }
  });
  root.querySelectorAll(".dec").forEach(b => b.onclick = async () => {
    const card = b.closest("[data-clip]"), want = b.dataset.d;
    b.disabled = true;
    try {
      await api(`/clips/${card.dataset.clip}/decision`, { method: "POST", body: JSON.stringify({ decision: card.dataset.dec === want ? "none" : want }) });
      reload();
    } catch (e) { errEl.textContent = e.message; b.disabled = false; }
  });
}

async function libraryPage() {
  if (!(await signedIn())) return needSignIn();
  view.innerHTML = `<h1>Clip library</h1><p class="muted">Cuts you selected. Check each start with the ▶ link before you edit.</p>
    <p class="err" id="err"></p><div id="list"><p class="muted">Loading…</p></div>`;
  const err = view.querySelector("#err");
  const load = async () => {
    try {
      const items = await api("/clips?decision=selected");
      const box = view.querySelector("#list");
      box.innerHTML = items.length ? items.map(c => `<p class="muted" style="margin:.8rem 0 .2rem">${esc(c.video.title || "Untitled video")}</p>` + clipCard(c, c.video)).join("")
        : `<p class="muted">Nothing selected yet. Open a finished analysis and tap Select on the cuts you want.</p>`;
      wireClips(box, load, err);
    } catch (e) { err.textContent = e.message; view.querySelector("#list").innerHTML = ""; }
  };
  load();
}

async function signedIn() { return !!(await sb.auth.getSession()).data.session; }

async function refreshWho() {
  const { data } = await sb.auth.getSession();
  const who = document.getElementById("who");
  if (data.session) {
    who.innerHTML = `${esc(data.session.user.email || "Signed in")} · <a href="#" id="out">Sign out</a>`;
    document.getElementById("out").onclick = async e => { e.preventDefault(); await sb.auth.signOut(); location.hash = "#/login"; route(); };
  } else who.innerHTML = `<a href="#/login">Sign in</a>`;
}

const needSignIn = () => (view.innerHTML = `<h1>Sign in</h1><p class="muted">Sign in to see your research.</p><a class="btn" href="#/login">Sign in</a>`);

function login() {
  view.innerHTML = `
    <h1>Sign in</h1>
    <p class="muted">Your research stays private to your account.</p>
    <div class="col">
      <input id="email" type="email" placeholder="Email" autocomplete="email">
      <input id="pw" type="password" placeholder="Password" autocomplete="current-password">
      <p id="msg"></p>
      <div class="row"><button id="in">Sign in</button><button id="up" class="secondary">Create account</button></div>
    </div>`;
  const msg = (t, cls = "err") => (view.querySelector("#msg").className = cls, view.querySelector("#msg").textContent = t);
  const go = async mode => {
    const creds = { email: view.querySelector("#email").value.trim(), password: view.querySelector("#pw").value };
    if (!creds.email || !creds.password) return msg("Enter your email and password.");
    const r = mode === "in" ? await sb.auth.signInWithPassword(creds) : await sb.auth.signUp(creds);
    if (r.error) return msg(r.error.message);
    if (!r.data.session) return msg("Account created. Check your email to confirm it, then come back and sign in.", "ok");
    await refreshWho();
    if (location.hash === "#/" || location.hash === "") route(); else location.hash = "#/";
  };
  view.querySelector("#in").onclick = () => go("in");
  view.querySelector("#up").onclick = () => go("up");
}

async function dashboard() {
  if (!(await signedIn())) return needSignIn();
  view.innerHTML = `
    <h1>Research projects</h1>
    <p class="muted">One project holds the videos you are investigating.</p>
    <div class="col" style="margin-bottom:1rem">
      <input id="name" placeholder="Project name, e.g. The psychology of money">
      <input id="topic" placeholder="Topic (optional)">
      <div><button id="create" disabled>Create project</button></div>
    </div>
    <p class="err" id="err"></p>
    <div id="list"><p class="muted">Loading…</p></div>
    <h2>Telegram</h2>
    <p class="muted">Use the same projects and results from Telegram.</p>
    <button id="tg" class="secondary">Link Telegram</button>
    <div id="tgbox"></div>
    <h2>Your data</h2>
    <p class="muted">Download everything you’ve stored, or erase it all. Erasing can’t be undone.</p>
    <div class="row"><button id="export" class="secondary">Download my data</button><button id="erase" class="secondary">Erase all my data</button></div>
    <p class="err" id="dataerr"></p>`;
  const name = view.querySelector("#name"), btn = view.querySelector("#create"), err = view.querySelector("#err");
  name.oninput = () => (btn.disabled = !name.value.trim());
  const load = async () => {
    try {
      const rows = await api("/projects");
      view.querySelector("#list").innerHTML = rows.length
        ? rows.map(p => `<a class="item" href="#/project/${esc(p.id)}"><strong>${esc(p.name)}</strong><span class="muted">${esc(p.topic || "No topic set")}</span></a>`).join("")
        : `<p class="muted">No projects yet. Create one above, then add YouTube links.</p>`;
    } catch (e) { view.querySelector("#list").innerHTML = ""; err.textContent = e.message; }
  };
  btn.onclick = async () => {
    btn.disabled = true; err.textContent = "";
    try {
      await api("/projects", { method: "POST", body: JSON.stringify({ name: name.value, topic: view.querySelector("#topic").value || null }) });
      name.value = ""; view.querySelector("#topic").value = "";
    } catch (e) { err.textContent = e.message; btn.disabled = false; return; }
    load();
  };
  view.querySelector("#export").onclick = async () => {
    const de = view.querySelector("#dataerr"); de.textContent = "";
    try {
      const { data } = await sb.auth.getSession();
      const res = await fetch("/me/export", { headers: { Authorization: "Bearer " + data.session.access_token } });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `Request failed (${res.status})`);
      const a = document.createElement("a");
      a.href = URL.createObjectURL(await res.blob()); a.download = "clip-intelligence-export.json";
      document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    } catch (e) { de.textContent = e.message; }
  };
  view.querySelector("#erase").onclick = async () => {
    const de = view.querySelector("#dataerr"); de.textContent = "";
    if (window.prompt("This erases ALL your projects, transcripts and cuts, and your login. Type DELETE to confirm.") !== "DELETE") return;
    try { await api("/me?confirm=DELETE", { method: "DELETE" }); await sb.auth.signOut(); location.hash = "#/login"; route(); }
    catch (e) { de.textContent = e.message; }
  };
  view.querySelector("#tg").onclick = async () => {
    const box = view.querySelector("#tgbox");
    try {
      const t = await api("/telegram/link-token", { method: "POST" });
      box.innerHTML = (t.deep_link ? `<p><a class="btn" href="${esc(t.deep_link)}" target="_blank" rel="noopener">Open Telegram and link</a></p>` : "") +
        `<p class="muted">Or send this to the bot (valid 10 minutes, single use):</p><p><code>/link ${esc(t.token)}</code></p>`;
    } catch (e) { box.innerHTML = `<p class="err">${esc(e.message)}</p>`; }
  };
  load();
}

async function project(id) {
  if (!(await signedIn())) return needSignIn();
  view.innerHTML = `
    <h1>Add videos</h1>
    <p class="muted">Paste one or more YouTube links. Optional title: <code>link | My title</code> (marked unverified).</p>
    <textarea id="urls" placeholder="https://www.youtube.com/watch?v=…"></textarea>
    ${AI ? `<label class="muted"><input type="checkbox" id="auto" checked style="width:auto"> Start automatically: AI transcribes and finds clips (public videos only)</label>` : `<p class="muted">AI isn’t set up on this server, so you’ll add transcripts by hand.</p>`}
    <div class="row" style="margin:.75rem 0"><button id="add" disabled>Add videos</button><button id="all" class="secondary">Analyse all ready</button><button id="delproj" class="secondary">Delete project</button></div>
    <p class="err" id="err"></p><div id="results"></div>
    <h2>Videos in this project</h2><div id="videos"></div>`;
  const urls = view.querySelector("#urls"), add = view.querySelector("#add"), err = view.querySelector("#err");
  urls.oninput = () => (add.disabled = !urls.value.trim());

  async function load() {
    try {
      const vids = await api(`/projects/${id}/videos`);
      const box = view.querySelector("#videos");
      box.innerHTML = vids.length ? vids.map(v => {
        const ready = v.status !== "needs_transcript", job = v.latest_job, st = job && job.status;
        const running = st && ACTIVE.includes(st);
        return `<div class="item ${running ? "running" : ready ? "ready" : "missing"}">
          <strong>${esc(v.title || "Untitled video")}</strong>
          <span class="muted">${esc(v.channel_name || "")}${v.duration_seconds ? " · " + fmt(v.duration_seconds) : ""}</span>
          ${v.metadata_source === "manual" ? `<span class="badge missing">Unverified title (entered manually)</span>` : ""}
          <div class="badge ${running ? "" : ready ? "ready" : "missing"}">${running ? "Working: " + esc(STATUS[st]) + "…" : ready ? "Transcript ready" : "Can’t analyse yet: no transcript"}</div>
          ${st ? `<div class="muted">Analysis: ${esc(STATUS[st] || st)}${(st === "failed" || st === "waiting_for_transcript") && job.error ? " · " + esc(job.error) : ""}</div>` : ""}
          <div class="row" style="margin-top:.4rem">
          <button class="delvid secondary" data-id="${esc(v.id)}">Delete</button>
          ${st === "completed" ? `<a class="btn" href="#/job/${esc(job.id)}">View report</a>` : ""}
          ${ready && !running ? `<button class="analyse secondary" data-id="${esc(v.id)}">${st === "completed" ? "Re-run audit" : "Analyse"}</button>` : ""}
          </div>
          ${ready || running ? "" : `<details data-id="${esc(v.id)}"><summary>Add transcript</summary>
            <p class="muted">Upload an .srt, .vtt or .txt file, or paste the transcript. Files with timings give the most accurate timestamps.</p>
            <input type="file" accept=".srt,.vtt,.txt">
            <textarea placeholder="Or paste transcript text" style="margin-top:.5rem"></textarea>
            <div style="margin-top:.5rem"><button class="save">Save transcript</button></div></details>`}
        </div>`;
      }).join("") : `<p class="muted">No videos yet.</p>`;

      if (vids.some(v => v.latest_job && ACTIVE.includes(v.latest_job.status))) poll(load); else stopPolling();

      box.querySelectorAll(".delvid").forEach(b => b.onclick = async () => {
        if (!window.confirm("Delete this reel and your transcript, cuts and decisions for it?")) return;
        try { await api(`/videos/${b.dataset.id}`, { method: "DELETE" }); load(); }
        catch (e) { err.textContent = e.message; }
      });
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
      const res = await api(`/projects/${id}/videos`, { method: "POST", body: JSON.stringify({ urls: [urls.value], auto: AI && view.querySelector("#auto").checked }) });
      view.querySelector("#results").innerHTML =
        res.filter(r => !r.ok).map(r => `<p class="err">${esc(r.url)}: ${esc(r.reason)}</p>`).join("") +
        (res.some(r => r.reused) ? `<p class="muted">Some videos were already researched, so their saved data was reused.</p>` : "");
      urls.value = ""; load();
    } catch (e) { err.textContent = e.message; }
    add.textContent = "Add videos"; add.disabled = !urls.value.trim();
  };
  view.querySelector("#delproj").onclick = async () => {
    if (!window.confirm("Delete this project and your analysis of reels that are only in it? This can’t be undone.")) return;
    try { await api(`/projects/${id}`, { method: "DELETE" }); location.hash = "#/"; }
    catch (e) { err.textContent = e.message; }
  };
  view.querySelector("#all").onclick = async () => {
    err.textContent = "";
    try {
      const r = await api(`/projects/${id}/analyze`, { method: "POST" });
      view.querySelector("#results").innerHTML = `<p class="muted">${r.jobs.length ? r.jobs.length + " queued." : "Nothing to analyse: every video with a transcript is already running or done."}</p>`;
      load();
    } catch (e) { err.textContent = e.message; }
  };
  load();
}

async function analysisPage() {
  if (!(await signedIn())) return needSignIn();
  view.innerHTML = `<h1>Video analysis</h1>
    <p class="muted">Transcript audits for your videos: timing, coverage and issues. Finding clips automatically is not available yet.</p>
    <p class="err" id="err"></p><div id="list"><p class="muted">Loading…</p></div>`;
  const load = async () => {
    try {
      const jobs = await api("/jobs");
      view.querySelector("#list").innerHTML = jobs.length ? jobs.map(j => {
        const title = esc((j.video && j.video.title) || "Untitled video"), running = ACTIVE.includes(j.status);
        const href = j.status === "completed" ? `#/job/${esc(j.id)}` : (j.project_id ? `#/project/${esc(j.project_id)}` : "#/");
        return `<a class="item ${running ? "running" : j.status === "completed" ? "ready" : "missing"}" href="${href}">
          <strong>${title}</strong><span class="badge">${esc(STATUS[j.status] || j.status)}</span>
          <span class="muted">${j.status === "completed" ? "Open report" : j.status === "waiting_for_transcript" ? "Add a transcript in the project" : ""}</span></a>`;
      }).join("") : `<p class="muted">No analyses yet. Open a project, add a transcript, then tap Analyse.</p>`;
      if (jobs.some(j => ACTIVE.includes(j.status))) poll(load); else stopPolling();
    } catch (e) { view.querySelector("#err").textContent = e.message; }
  };
  load();
}

async function jobPage(id) {
  if (!(await signedIn())) return needSignIn();
  view.innerHTML = `<p class="err" id="err"></p><div id="body"><p class="muted">Loading…</p></div>`;
  const load = async () => {
    try {
      const { job, video, result, clips } = await api(`/jobs/${id}`);
      const title = esc(video.title || "Untitled video");
      if (!result) {
        view.querySelector("#body").innerHTML = `<h1>${title}</h1><p class="badge">${esc(STATUS[job.status] || job.status)}</p>` +
          (job.status === "failed" ? `<p class="err">${esc(job.error || "Unknown error")}</p>` : `<p class="muted">The report appears here when the audit finishes.</p>`) +
          (job.project_id ? `<a class="btn" href="#/project/${esc(job.project_id)}">Back to project</a>` : "");
        if (ACTIVE.includes(job.status)) poll(load); else stopPolling();
        return;
      }
      stopPolling();
      const p = result.payload, timed = p.timing === "segment";
      view.querySelector("#body").innerHTML = `
        <h1>Analysis report</h1><p class="muted">${title}</p>
        <div class="item ${p.timestamp_ready ? "ready" : "missing"}">
          <strong>Script: ${timed ? "timed (caption level)" : "untimed (no timestamps)"}</strong>
          <span>${p.segments} segments · ${Number(p.words).toLocaleString()} words</span>
          ${timed && p.first_start != null ? `<span><code>${tc(p.first_start)} → ${tc(p.last_end)}</code></span>` : ""}
          <div class="badge ${p.timestamp_ready ? "ready" : "missing"}">${p.timestamp_ready ? "Timestamps look consistent" : "Timestamps not usable yet"}</div>
        </div>
        ${p.issues.length ? `<h2>Findings</h2>` + p.issues.map(i => `<p>${i.level === "error" ? "✖" : "▫️"} ${esc(i.message)}</p>`).join("") : ""}
        ${p.transcript && p.transcript.approximate ? `<p class="badge missing">Transcript made by AI: wording and timestamps are approximate.</p>` : ""}
        ${((p.transcript && p.transcript.notes) || []).map(n => `<p class="muted">▫️ ${esc(n)}</p>`).join("")}
        ${p.agent_stats ? `<p class="muted">Funnel: proposed ${p.agent_stats.proposed} → valid ${p.agent_stats.valid} → scored ${p.agent_stats.judged - p.agent_stats.unscored} → shown ${p.agent_stats.kept}</p>` : ""}
        ${p.near_miss ? `<p class="badge missing">Nothing cleared the quality bar. The closest candidates are shown, marked.</p>` : ""}
        <h2>Cuts (${clips.length})</h2>
        ${clips.length ? clips.map(c => clipCard(c, video)).join("")
          : `<div class="stage">${{ ok: "No clip scored high enough to show." + (p.agent_stats && p.agent_stats.best_total != null ? ` Best candidate: ${Math.round(p.agent_stats.best_total)}.` : ""), needs_timed_transcript: "No clips: this transcript has no timestamps.",
              timestamps_unusable: "No clips: the timestamps failed the checks above." }[p.clip_engine] || "No clips were generated: AI isn’t set up on this server."}</div>`}
        <p class="muted">Timestamps are not frame-verified. Use the ▶ links to check each cut.</p>
        <p style="margin-top:1rem">${job.project_id ? `<a class="btn" href="#/project/${esc(job.project_id)}">Back to project</a>` : ""}</p>`;
      wireClips(view.querySelector("#body"), load, view.querySelector("#err"));
    } catch (e) { view.querySelector("#err").textContent = e.message; view.querySelector("#body").innerHTML = ""; }
  };
  load();
}

function route() {
  stopPolling();
  refreshWho();
  const hash = location.hash.replace(/^#\/?/, "");
  const section = hash.startsWith("project/") ? "" : hash.startsWith("job/") ? "analysis" : hash;
  document.querySelectorAll("#nav a").forEach(a => {
    const h = a.getAttribute("href").replace(/^#\/?/, "");
    h === section ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current");
  });
  if (hash === "login") return login();
  if (hash.startsWith("project/")) return project(hash.split("/")[1]);
  if (hash.startsWith("job/")) return jobPage(hash.split("/")[1]);
  if (hash === "analysis") return analysisPage();
  if (hash === "library") return libraryPage();
  if (SOON[hash]) {
    const [t, i] = SOON[hash];
    view.innerHTML = `<h1>${t}</h1><p>${i}</p><div class="stage">Not available yet. Planned for a later version.</div>`;
    return;
  }
  dashboard();
}

(async () => {
  try {
    const cfg = await (await fetch("/config")).json();
    sb = supabase.createClient(cfg.supabase_url, cfg.supabase_anon_key);
    AI = !!cfg.ai;
  } catch {
    view.innerHTML = `<h1>Can’t start</h1><p class="err">The app couldn’t load its configuration. Check the server is running and SUPABASE_URL / SUPABASE_ANON_KEY are set.</p>`;
    return;
  }
  window.addEventListener("hashchange", route);
  route();
})();
