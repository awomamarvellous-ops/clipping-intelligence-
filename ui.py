"""Cinematic Telegram screens. Pure functions: each returns (html_text, inline_keyboard).
No network, no database: that keeps them easy to test and easy to restyle in one place.

Callback data map (all <= 64 bytes):
  m home | pl:<page> projects | pn new project | p:<pid> open project | pv:<pid>:<page> videos
  av:<pid> add videos | v:<vid> video | tx:<vid> add transcript | tf:<vid> attach pending file
  am:<pid> analyse menu | an:<vid> analyse | aa:<pid> analyse all ready | j:<jid> job status | jr:<jid> report
  h:<page> history | st settings | sn toggle notify | sl:<s|m|l> clip length
  us / uc unlink ask / confirm | hp help | x cancel | noop"""
from html import escape
from urllib.parse import urlparse

RULE = "▬" * 15
BRAND = "🎬 <b>C L I P   I N T E L L I G E N C E</b>"
PAGE = 6
STEPS = ["received", "validating", "queued", "transcribing", "analysing", "completed"]
STATUS = {
    "received": ("🎞", "Received", "Slated"),
    "validating": ("🔍", "Validating", "Checking the reel"),
    "waiting_for_transcript": ("📝", "Waiting for transcript", "Waiting on the script"),
    "queued": ("⏳", "Queued", "Next in the can"),
    "transcribing": ("🎙", "Transcribing", "Cutting the script"),
    "analysing": ("🎬", "Analysing", "Rolling"),
    "completed": ("✅", "Completed", "That’s a wrap"),
    "failed": ("⚠️", "Failed", "Cut — something went wrong"),
}
WEAK_LABELS = {"weak_opening": "Weak opening", "needs_context": "Needs context", "repetitive": "Repetitive",
               "incomplete": "Incomplete thought", "poor_audio": "Poor audio", "unclear_reference": "Unclear reference",
               "misleading": "Misleading when isolated"}
LENGTHS = {"s": ("Short", "15–30s"), "m": ("Medium", "30–60s"), "l": ("Long", "60–90s")}


def safe_url(url):
    """Telegram only accepts public https URL buttons (no localhost, no private addresses)."""
    try:
        p = urlparse(url or "")
    except ValueError:
        return False
    host = (p.hostname or "").lower()
    private = host in ("localhost", "0.0.0.0") or host.startswith(("127.", "10.", "192.168.")) or host.endswith(".local")
    return p.scheme == "https" and bool(host) and "." in host and not private


def e(s):
    return escape(str(s if s is not None else ""), quote=False)


def short(s, n=44):
    s = str(s or "")
    return s if len(s) <= n else s[: n - 1] + "…"


def B(text, data):
    return {"text": text, "callback_data": data}


def U(text, url):
    return {"text": text, "url": url}


def yt_at(video, sec):
    """Link that opens the video at a moment: the quick way to check a cut on a phone."""
    return f"https://youtu.be/{video['youtube_id']}?t={max(0, int(sec))}"


def tc(sec):
    """Seconds -> 00:18:42.300"""
    ms = round(float(sec) * 1000)
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def strip(status):
    if status == "failed":
        return "▱▱▱▱▱▱ ✖"
    if status == "waiting_for_transcript":
        return "▰▰▰▱▱▱ ⏸"
    n = STEPS.index(status) + 1 if status in STEPS else 0
    return "▰" * n + "▱" * (6 - n)




def status_line(status):
    icon, plain, cine = STATUS.get(status, ("•", status, ""))
    return f"{icon} <b>{plain.upper()}</b> · <i>{cine}</i>"


def head(title):
    return f"{BRAND}\n{RULE}\n{title}\n"


def title_of(v):
    return v.get("title") or "Untitled video"


def nav(*extra, back=None):
    row = [B("◀ Back", back)] if back else []
    return [*([extra] if extra else []), row + [B("🏠 Home", "m")]]


def pager(page, total, prefix):
    pages = max(1, -(-total // PAGE))
    if pages == 1:
        return []
    return [[B("◀" if page > 0 else "·", f"{prefix}:{page - 1}" if page > 0 else "noop"),
             B(f"{page + 1} / {pages}", "noop"),
             B("▶" if page < pages - 1 else "·", f"{prefix}:{page + 1}" if page < pages - 1 else "noop")]]


def chunk(items, page):
    page = max(0, min(page, max(0, (len(items) - 1) // PAGE)))
    return items[page * PAGE : (page + 1) * PAGE], page


# ---------- entry ----------
def welcome(ai=False):
    what = ("Send me a YouTube link. I transcribe it, find the strongest clip candidates and give you exact "
            "timestamps to cut in CapCut. <i>Timestamps from AI transcripts are approximate, so every cut comes with a "
            "link that opens the video at that moment.</i>") if ai else \
           ("I keep your video research organised and check your transcripts so their timestamps can be trusted. "
            "<i>Automatic moment detection is not available yet.</i>")
    t = (head("<i>Every great edit starts with the right moment.</i>") + "\n" + what + "\n\n"
         "🔐 <b>First, link your account</b>\n"
         "1. Sign in on the website\n2. Tap <b>Link Telegram</b> on the dashboard\n"
         "3. Come back here and tap the link it gives you\n\n"
         "<i>Or send</i> <code>/link YOURCODE</code>")
    return t, [[B("❓ How it works", "hp")]]




def linked_ok():
    return head("🔗 <b>ACCOUNT LINKED</b>\n<i>Lights up. We’re ready to roll.</i>") + "\nYour projects and results now sync with the website.", None


def home(stats, active, web_url=""):
    lines = [f"🎞 {stats['projects']} projects  ·  🎥 {stats['videos']} reels  ·  📊 {stats['reports']} reports"
             f"  ·  ✂️ {stats.get('selected', 0)} kept"]
    lines.append(f"🎯 Active project: <b>{e(short(active['name']))}</b>" if active
                 else "🎯 No active project yet — create one or just paste a YouTube link")
    t = head("<i>Find the moment. Cut the story.</i>") + "\n" + "\n".join(lines) + \
        "\n\n<i>Tip: paste any YouTube link and I’ll add it to your active project.</i>"
    rows = [[B("🎞 Projects", "pl:0"), B("➕ New project", "pn")],
            [B("🔗 Add videos", f"av:{active['id']}") if active else B("🔗 Add videos", "pl:0"),
             B("🎬 Analyse", f"am:{active['id']}") if active else B("🎬 Analyse", "pl:0")],
            [B("✂️ Library", "lib:0"), B("🗂 History", "h:0"), B("⚙️ Settings", "st")]]
    if safe_url(web_url):
        rows.append([U("🌐 Open dashboard", web_url)])
    return t, rows




def help_screen(ai=False):
    if ai:
        steps = ("<b>1 · Slate</b> — paste YouTube links (public videos; many at once is fine)\n"
                 "<b>2 · Roll</b> — I transcribe, find clips and message you when done. No upload needed\n"
                 "<b>3 · Cut</b> — open each cut at its start, select the keepers, copy the timestamps\n\n")
        tail = ("<i>AI transcripts and their timestamps are approximate; always check a cut with the ▶ link. "
                "Private or unlisted videos can’t be read: upload a transcript instead.</i>")
    else:
        steps = ("<b>1 · Slate</b> — paste YouTube links (many at once is fine)\n"
                 "<b>2 · Script</b> — upload an .srt / .vtt / .txt transcript or paste the text\n"
                 "<b>3 · Audit</b> — tap Analyse to check the transcript’s timing and quality\n\n")
        tail = ("<i>Timed files (.srt/.vtt) give real timestamps. Plain text has none, and I never invent them.\n"
                "Finding clips automatically is not available yet.</i>")
    t = (head("❓ <b>HOW IT WORKS</b>") + "\n" + steps +
         "<code>/projects</code> · <code>/newproject</code> · <code>/addvideo</code> · <code>/analyze</code>\n"
         "<code>/clips</code> · <code>/history</code> · <code>/settings</code> · <code>/cancel</code>\n\n" + tail)
    return t, [[B("🏠 Home", "m")]]




def error(msg):
    return head(f"⚠️ <b>CUT!</b>\n{e(msg)}"), [[B("🏠 Home", "m")]]


def rate_limited():
    return "⏱ Easy there, director — give me a few seconds."


# ---------- projects ----------
def projects(items, page, active_id):
    rows_items, page = chunk(items, page)
    t = head("🎞 <b>PROJECTS</b> · <i>your productions</i>")
    t += "\n" + ("Pick one to open it." if items else "<i>Nothing in production yet.</i>")
    rows = [[B(("🎯 " if p["id"] == active_id else "🎬 ") + short(p["name"], 34), f"p:{p['id']}")] for p in rows_items]
    rows += pager(page, len(items), "pl")
    rows.append([B("➕ New project", "pn"), B("🏠 Home", "m")])
    return t, rows


def new_project_prompt():
    return head("➕ <b>NEW PROJECT</b>\n\nWhat’s this production called?\n<i>Send the name as a message.</i>"), [[B("✖ Cancel", "x")]]


def project(p, videos):
    ready = sum(1 for v in videos if v["status"] == "transcript_ready")
    t = head(f"🎯 <b>{e(short(p['name'], 50))}</b>")
    if p.get("topic"):
        t += f"<i>{e(short(p['topic'], 80))}</i>\n"
    t += f"\n🎥 {len(videos)} reels  ·  📝 {ready} with transcript"
    rows = [[B("🔗 Add videos", f"av:{p['id']}"), B(f"🎥 Reels ({len(videos)})", f"pv:{p['id']}:0")],
            [B(f"🎬 Analyse all ready ({ready})", f"aa:{p['id']}")] if ready else [],
            [B("◀ Projects", "pl:0"), B("🗑 Delete", f"dp:{p['id']}"), B("🏠 Home", "m")]]
    return t, [r for r in rows if r]


def add_videos_prompt(p):
    return (head(f"🔗 <b>ADD VIDEOS</b> → {e(short(p['name'], 40))}\n\n"
                 "Paste one or many YouTube links.\n"
                 "<i>Optional title:</i> <code>link | My title</code>\n"
                 "<i>(titles you type are marked unverified)</i>"),
            [[B("✖ Cancel", f"p:{p['id']}")]])


def videos_list(p, videos, page):
    chosen, page = chunk(videos, page)
    t = head(f"🎥 <b>REELS</b> · {e(short(p['name'], 40))}") + ("\nTap a reel to open it." if videos else "\n<i>No reels yet.</i>")
    icon = lambda v: "✅" if (v.get("latest_job") or {}).get("status") == "completed" else ("📝" if v["status"] == "transcript_ready" else "⬜")
    rows = [[B(f"{icon(v)} {short(title_of(v), 38)}", f"v:{v['id']}")] for v in chosen]
    rows += pager(page, len(videos), f"pv:{p['id']}")
    rows.append([B("🔗 Add videos", f"av:{p['id']}")])
    rows.append([B("◀ Back", f"p:{p['id']}"), B("🏠 Home", "m")])
    return t, rows


def add_report(p, results, auto=0, ai=False):
    ok = [r for r in results if r["ok"] and r.get("video") and not r.get("duplicate")]
    t = head(f"🎞 <b>SLATED</b> → {e(short(p['name'], 40))}\n")
    for r in results:
        if not r["ok"]:
            t += f"✖ <code>{e(short(r['url'], 34))}</code>\n   <i>{e(r['reason'])}</i>\n"
        elif r.get("duplicate"):
            t += f"↺ {e(short(title_of(r['video']), 40))} <i>(duplicate in this message)</i>\n"
        else:
            v = r["video"]
            flag = "" if r.get("verified") else " ⚠️ <i>unverified</i>"
            reuse = " ♻️ <i>already researched</i>" if r.get("reused") else ""
            t += f"✔ {e(short(title_of(v), 40))}{flag}{reuse}\n"
    t += f"\n<b>{len(ok)}</b> added  ·  <b>{sum(1 for r in results if not r['ok'])}</b> rejected"
    if any(r["ok"] and not r.get("verified", True) for r in results):
        t += "\n<i>Unverified = I couldn’t confirm the title with YouTube, so I haven’t made anything up.</i>"
    skipped = [r for r in results if r.get("skipped")]
    if skipped:
        t += f"\n\n⏸ <b>{len(skipped)}</b> not started: <i>{e(short(skipped[0]['skipped'], 140))}</i>"
    if auto:
        t += (f"\n\n🎙 <b>{auto}</b> queued: I’ll transcribe, find clips and message you when each one wraps. "
              "Nothing to upload.")
    elif ok and ai:
        t += "\n\n<i>Auto-processing is off. Tap 🎬 Analyse to start, or turn it on in ⚙️ Settings.</i>"
    elif ok:
        t += "\n\n<i>Next: add a transcript for each reel (automatic transcription isn’t set up on this server).</i>"
    return t, [[B("🎥 Open reels", f"pv:{p['id']}:0"), B("🔗 Add more", f"av:{p['id']}")],
               [B("◀ Project", f"p:{p['id']}"), B("🏠 Home", "m")]]


def video_card(v):
    verified = v.get("metadata_source") != "manual"
    src = {"youtube_api": "YouTube API", "oembed": "YouTube oEmbed"}.get(v.get("metadata_source"), "")
    t = head(f"🎥 <b>{e(short(title_of(v), 70))}</b>")
    if v.get("channel_name"):
        t += f"📺 {e(v['channel_name'])}\n"
    if v.get("duration_seconds"):
        t += f"⏱ <code>{tc(v['duration_seconds'])[:8]}</code>\n"
    t += f"{'✔ Verified via ' + src if verified else '⚠️ Unverified — entered manually'}\n"
    tx = v.get("transcript")
    if tx:
        mode = "timed · segment-level" if tx["timing"] == "segment" else "untimed (no timestamps)"
        ai = " · 🤖 AI-made, approximate times" if tx.get("source") == "auto_llm" else ""
        t += f"📝 Script: <b>{mode}</b> · {tx['segments']} segments{ai}\n"
    else:
        t += "📝 Script: <b>none yet</b> — I can’t analyse without one\n"
    job = v.get("latest_job")
    if job:
        t += f"\n{status_line(job['status'])}\n<code>{strip(job['status'])}</code>"
    rows = []
    if v.get("clip_count"):
        rows.append([B(f"✂️ View cuts ({v['clip_count']})", f"cl:{v['id']}:0")])
    rows.append([B("📝 Replace transcript" if tx else "📝 Add transcript", f"tx:{v['id']}")])
    if job and job["status"] == "completed":
        rows.append([B("📊 View report", f"jr:{job['id']}"), B("🎬 Re-run", f"an:{v['id']}")])
    elif job and job["status"] not in ("failed",):
        rows.append([B("🔄 Refresh status", f"j:{job['id']}")])
    else:
        rows.append([B("🎬 Analyse", f"an:{v['id']}")])
    rows.append([U("▶ Watch on YouTube", v["url"])])
    rows.append(([B("◀ Reels", f"pv:{v['_pid']}:0")] if v.get("_pid") else []) + [B("🗑 Delete", f"rv:{v['id']}"), B("🏠 Home", "m")])
    return t, [r for r in rows if r]


def transcript_prompt(v):
    return (head(f"📝 <b>SCRIPT</b> → {e(short(title_of(v), 40))}\n\n"
                 "Upload an <b>.srt</b> or <b>.vtt</b> file, or paste the transcript text.\n"
                 "<i>Timed files give real timestamps. Plain text is stored untimed.</i>"),
            [[B("✖ Cancel", f"v:{v['id']}")]])


def transcript_saved(v, info):
    mode = "⏱ timed — timestamps preserved" if info["timing"] == "segment" else "🕳 untimed — no timestamps (none invented)"
    t = head(f"📝 <b>SCRIPT LOCKED</b> → {e(short(title_of(v), 40))}\n\n{mode}\n{info['segments']} segments")
    for w in info.get("warnings", []):
        t += f"\n⚠️ <i>{e(w)}</i>"
    if info.get("released_jobs"):
        t += "\n\n⏳ Your waiting analysis is now <b>queued</b>."
    rows = [[B("🎬 Analyse now", f"an:{v['id']}")] if not info.get("released_jobs") else [B("🔄 Check status", f"v:{v['id']}")],
            [B("🎥 Reel", f"v:{v['id']}"), B("🏠 Home", "m")]]
    return t, [r for r in rows if r]


def file_picker(videos):
    t = head("📎 <b>Got your file.</b>\nWhich reel is this script for?")
    rows = [[B(f"📝 {short(title_of(v), 40)}", f"tf:{v['id']}")] for v in videos[:8]]
    rows.append([B("✖ Cancel", "x")])
    return t, rows


# ---------- jobs ----------
NO_CLIPS = {"ok": "No clip met the quality bar.", "timestamps_unusable": "No clips: the timestamps failed the checks. See the report.",
            "needs_timed_transcript": "No clips: this transcript has no timestamps.",
            "not_configured": "No clips: AI isn’t set up on this server."}


def job_card(job, video, clip_count=None, engine=None):
    st = job["status"]
    t = head(f"🎬 <b>{e(short(title_of(video), 50))}</b>\n\n{status_line(st)}\n<code>{strip(st)}</code>")
    if st == "waiting_for_transcript":
        t += ("\n\n" + (f"<i>{e(short(job['error'], 200))}</i>\n" if job.get("error") else "")
              + "Upload a transcript and I’ll start automatically.")
    if st in ("queued", "transcribing", "analysing"):
        t += "\n\n<i>Running in the background. I’ll message you when it wraps.</i>"
    if st == "completed":
        t += (f"\n\n✂️ <b>{clip_count}</b> cut{'s' if clip_count != 1 else ''} found" if clip_count
              else f"\n\n<i>{NO_CLIPS.get(engine, 'No clips were produced. See the report.')}</i>")
    if st == "failed":
        t += f"\n\n<i>{e(short(job.get('error') or 'Unknown error', 200))}</i>"
    rows = []
    if st == "completed":
        if clip_count:
            rows.append([B(f"✂️ View cuts ({clip_count})", f"cl:{video['id']}:0")])
        rows.append([B("📊 View report", f"jr:{job['id']}")])
    elif st == "waiting_for_transcript":
        rows.append([B("📝 Add transcript", f"tx:{video['id']}"), B("🔁 Retry auto", f"an:{video['id']}")])
    elif st == "failed":
        rows.append([B("🔁 Try again", f"an:{video['id']}")])
    else:
        rows.append([B("🔄 Refresh", f"j:{job['id']}")])
    rows.append([B("🎥 Reel", f"v:{video['id']}"), B("🏠 Home", "m")])
    return t, rows




def clip_card(c, n=1):
    """Formatting for FUTURE clip recommendations. v0.2 generates none."""
    dur = c["end"] - c["start"]
    t = f"✂️ <b>CUT {n:02d}</b> · {e(c.get('title', ''))}\n<code>{tc(c['start'])} → {tc(c['end'])}</code> · {dur:.1f}s\n"
    if c.get("hook"):
        t += f"🪝 <i>{e(c['hook'])}</i>\n"
    if c.get("confidence"):
        t += f"🎯 Timestamp confidence: <b>{e(c['confidence'])}</b>\n"
    return t


def report(job, video, result, clips=None):
    p = result["payload"]
    clips = clips or []
    t = head(f"📊 <b>DAILIES REPORT</b>\n\n<b>{e(short(title_of(video), 60))}</b>")
    tr = p.get("transcript") or {}
    src = "🤖 AI-transcribed (timestamps approximate)" if tr.get("approximate") else \
          ("📎 your file" if tr.get("source") in ("user_file", "user_text") else "")
    t += f"\n\n📝 Script: <b>{'timed' if p['timing'] == 'segment' else 'untimed'}</b> · {p['segments']} segments · {p['words']:,} words"
    if src:
        t += f"\n{src}"
    if p["timing"] == "segment" and p.get("first_start") is not None:
        t += f"\n⏱ <code>{tc(p['first_start'])} → {tc(p['last_end'])}</code>"
    ok = p["timestamp_ready"]
    t += f"\n\n{'✅ <b>Timestamps look consistent</b>' if ok else '⚠️ <b>Timestamps not usable yet</b>'}"
    for i in [x for x in p["issues"] if x["level"] in ("error", "warning", "info")][:4]:
        t += f"\n  {'✖' if i['level'] == 'error' else '▫️'} {e(short(i['message'], 120))}"
    for n in (tr.get("notes") or [])[:6]:
        t += f"\n  ▫️ {e(short(n, 150))}"
    engine = p.get("clip_engine", "not_configured")
    st = p.get("agent_stats") or {}
    if clips and p.get("near_miss"):
        t += (f"\n\n⚠️ <b>Nothing cleared the quality bar ({st.get('min_total', 60):.0f}).</b> "
              f"Closest {len(clips)} shown, marked ⚠️ (best score {st.get('best_total', 0):.0f}).")
    elif clips:
        t += f"\n\n✂️ <b>{len(clips)} cut{'s' if len(clips) != 1 else ''}</b> (best first)"
        for n, c in enumerate(clips[:3], 1):
            t += f"\n  {n}. <b>{c['total']:.0f}</b> · <code>{tc(c['start'])[:8]}–{tc(c['end'])[:8]}</code> · {e(short(c['title'], 36))}"
    elif engine == "ok":
        best = st.get("best_total")
        t += "\n\n✂️ <b>No clip scored high enough to show.</b>" + (f" Best candidate: {best:.0f} (shown from 45 up)." if best is not None else "")
    if st and engine == "ok":
        t += (f"\n<code>proposed {st.get('proposed', 0)} → valid {st.get('valid', 0)} → scored "
              f"{st.get('judged', 0) - st.get('unscored', 0)} → shown {st.get('kept', 0)}</code>")
    elif engine == "needs_timed_transcript":
        t += "\n\n✂️ No clips: this transcript has no timestamps."
    elif engine == "timestamps_unusable":
        t += "\n\n✂️ No clips: the timestamps failed the checks above."
    else:
        t += "\n\n✂️ No clips were generated: AI isn’t set up on this server. I won’t fake them."
    t += "\n\n<i>Timestamps are not frame-verified. Use the ▶ links to check each cut.</i>"
    rows = [[B(f"✂️ View cuts ({len(clips)})", f"cl:{video['id']}:0")]] if clips else []
    rows += [[B("🎥 Reel", f"v:{video['id']}"), B("🗂 History", "h:0")], [B("🏠 Home", "m")]]
    return t, rows




def history(jobs, page):
    chosen, page = chunk(jobs, page)
    t = head("🗂 <b>HISTORY</b> · <i>previous results</i>") + ("\nTap one to reopen it." if jobs else "\n<i>Nothing yet. Analyse a reel and it shows up here.</i>")
    rows = []
    for j in chosen:
        icon = STATUS.get(j["status"], ("•",))[0]
        rows.append([B(f"{icon} {short(title_of(j.get('video') or {}), 36)}", f"jr:{j['id']}" if j["status"] == "completed" else f"j:{j['id']}")])
    rows += pager(page, len(jobs), "h")
    rows.append([B("🏠 Home", "m")])
    return t, rows


def analyse_menu(p, videos, ai=False):
    ready = [v for v in videos if v["status"] == "transcript_ready" or ai]
    t = head(f"🎬 <b>ANALYSE</b> · {e(short(p['name'], 40))}\n\n{len(ready)} of {len(videos)} reels have a script.\n"
             + ("<i>I transcribe anything missing, then find clips.</i>" if ai else
                "<i>This runs a transcript audit (timing and quality). Clip detection isn’t available yet.</i>"))
    rows = [[B(f"🎬 Analyse all ({len(ready)})" if ai else f"🎬 Analyse all ready ({len(ready)})", f"aa:{p['id']}")]] if ready else []
    rows += [[B(f"🎬 {short(title_of(v), 38)}", f"an:{v['id']}")] for v in ready[:5]]
    rows.append([B("🎥 Reels", f"pv:{p['id']}:0"), B("🏠 Home", "m")])
    return t, rows


# ---------- settings ----------
def settings(prefs, ai=False):
    cl = prefs["clip_length"]
    t = head("⚙️ <b>SETTINGS</b>\n\n🔔 Notifications: <b>" + ("ON" if prefs["notify"] else "OFF") + "</b>\n"
             + (f"🤖 Auto-process new links: <b>{'ON' if prefs.get('auto', True) else 'OFF'}</b>\n" if ai else "")
             + f"✂️ Preferred clip length: <b>{LENGTHS[cl][0]}</b> ({LENGTHS[cl][1]})\n"
             "<i>Clip length guides the clip search. It takes effect when AI is set up.</i>")
    rows = [[B(f"🔔 Notifications: {'ON' if prefs['notify'] else 'OFF'}  (tap to switch)", "sn")]]
    if ai:
        rows.append([B(f"🤖 Auto-process: {'ON' if prefs.get('auto', True) else 'OFF'}  (tap to switch)", "au")])
    rows += [[B(("✔ " if k == cl else "") + v[0], f"sl:{k}") for k, v in LENGTHS.items()],
             [B("🔓 Unlink Telegram", "us")], [B("🏠 Home", "m")]]
    return t, rows




def confirm_unlink():
    return (head("🔓 <b>UNLINK TELEGRAM?</b>\n\nYour projects stay safe on the website. "
                 "This chat just loses access until you link again."),
            [[B("Yes, unlink", "uc"), B("Keep linked", "st")]])


def unlinked_done():
    return head("🔓 <b>UNLINKED</b>\nSee you on the next shoot."), None


def queued_batch(p, n):
    if not n:
        return (head(f"🎬 <b>NOTHING TO ROLL</b>\nNo reel in {e(short(p['name'], 40))} has a script that isn’t already running or done."),
                [[B("🎥 Reels", f"pv:{p['id']}:0"), B("🏠 Home", "m")]])
    return (head(f"⏳ <b>QUEUED</b> · {n} reel{'s' if n != 1 else ''}\n<code>{strip('queued')}</code>\n\n"
                 "<i>Running in the background. I’ll message you as each one wraps.</i>"),
            [[B("🗂 History", "h:0"), B("◀ Project", f"p:{p['id']}")], [B("🏠 Home", "m")]])


# ---------- clips ----------
DECISION_ICON = {"selected": "✅", "rejected": "✖"}


def clips_list(video, clips, page):
    chosen, page = chunk(clips, page)
    t = head(f"✂️ <b>CUTS</b> · {e(short(title_of(video), 44))}") + \
        ("\nBest first. Tap one to open it." if clips else "\n<i>No cuts for this reel.</i>")
    rows = [[B(f"{DECISION_ICON.get(c['decision'], '⚠️' if c.get('near_miss') else '✂️')} {c['total']:.0f} · {tc(c['start'])[:8]} · {short(c['title'], 26)}", f"c:{c['id']}")]
            for c in chosen]
    rows += pager(page, len(clips), f"cl:{video['id']}")
    rows.append([B("🎥 Reel", f"v:{video['id']}"), B("🏠 Home", "m")])
    return t, rows


def clip_screen(c, video, n, total, prev_id=None, next_id=None):
    dims = " · ".join(f"{k} {c['dimensions'].get(k, 0):.0f}" for k in
                      ("opening", "engagement", "clarity", "impact", "completeness", "originality", "payoff"))
    state = {"selected": "  ✅ <b>SELECTED</b>", "rejected": "  ✖ <i>rejected</i>"}.get(c["decision"], "")
    near = "\n⚠️ <i>Below the quality bar: shown only because nothing scored higher.</i>" if c.get("near_miss") else ""
    t = head(f"✂️ <b>CUT {n:02d} / {total:02d}</b>{state}\n<b>{e(c['title'])}</b>") + \
        f"\n<code>{tc(c['start'])} → {tc(c['end'])}</code> · {c['duration']:.1f}s\n" \
        f"🎯 Score <b>{c['total']:.0f}</b>/100 · timestamps: <b>{e(c['confidence'])}</b> ({e(c['confidence_note'])}){near}\n"
    if c["hook"]:
        t += f"🪝 <i>{e(c['hook'])}</i> <i>(optional suggestion)</i>\n"
    t += f"\n▸ Opens: “{e(c['first_words'])}…”\n▸ Ends: “…{e(c['last_words'])}”\n"
    if c["rationale"]:
        t += f"\n{e(c['rationale'])}\n"
    t += f"\n<code>{e(dims)}</code>"
    if c["weaknesses"]:
        t += "\n⚠️ " + e(", ".join(WEAK_LABELS.get(w, w) for w in c["weaknesses"]))
    nav_row = [B("◀", f"c:{prev_id}" if prev_id else "noop"), B(f"{n}/{total}", "noop"), B("▶", f"c:{next_id}" if next_id else "noop")]
    rows = [[B("✅ Select", f"cs:{c['id']}"), B("✖ Reject", f"cx:{c['id']}")],
            [U("▶ Check start", yt_at(video, c["start"])), U("⏮ Check end", yt_at(video, max(0, c["end"] - 8)))],
            [B("📋 Timestamps", f"ct:{c['id']}")], nav_row,
            [B("✂️ All cuts", f"cl:{video['id']}:0"), B("🏠 Home", "m")]]
    return t, rows


def timestamps_message(c, video):
    return (f"📋 <b>{e(c['title'])}</b>\n<code>Start {tc(c['start'])}\nEnd   {tc(c['end'])}\nLen   {c['duration']:.1f}s</code>\n"
            f"{e(title_of(video))}\n{yt_at(video, c['start'])}\n<i>Tap the numbers to copy. {e(c['confidence_note'])}.</i>"), \
        [[B("◀ Back to cut", f"c:{c['id']}")]]


def library(items, page):
    chosen, page = chunk(items, page)
    t = head("✂️ <b>LIBRARY</b> · <i>your selected cuts</i>") + \
        ("\nTap one to open it." if items else "\n<i>Nothing selected yet. Open a reel’s cuts and tap ✅ Select.</i>")
    rows = [[B(f"✅ {c['total']:.0f} · {tc(c['start'])[:8]} · {short(c['title'], 28)}", f"c:{c['id']}")] for c in chosen]
    rows += pager(page, len(items), "lib")
    rows.append([B("🏠 Home", "m")])
    return t, rows


def ai_check(lines):
    t = head("🤖 <b>AI CHECK</b>\n")
    for role, label, status in lines:
        t += f"{'✅' if status.startswith('works') else '✖'} <b>{e(role)}</b> · <code>{e(label)}</code>\n   {e(short(status, 160))}\n"
    t += ("\n<i>This tests the text models. Video transcription is tested by sending a real public YouTube link.</i>")
    return t, [[B("🏠 Home", "m")]]


def confirm_delete_project(p, n):
    return (head(f"🗑 <b>DELETE PROJECT?</b>\n\n<b>{e(short(p['name'], 50))}</b>\n{n} reel{'s' if n != 1 else ''} and all your transcripts, "
                 "cuts and decisions for reels that live only here will be erased. This can’t be undone."),
            [[B("Yes, delete", f"dc:{p['id']}"), B("Keep it", f"p:{p['id']}")]])


def confirm_delete_video(v):
    return (head(f"🗑 <b>DELETE THIS REEL?</b>\n\n<b>{e(short(title_of(v), 60))}</b>\nIt is removed from all your projects, and your "
                 "transcript, cuts and decisions for it are erased. This can’t be undone."),
            [[B("Yes, delete", f"rc:{v['id']}"), B("Keep it", f"v:{v['id']}")]])


def deleted(what):
    return head(f"🗑 <b>DELETED</b>\n{e(what)}"), [[B("🎞 Projects", "pl:0"), B("🏠 Home", "m")]]


def whoami(tg_id):
    return head(f"🪪 <b>YOUR TELEGRAM ID</b>\n<code>{int(tg_id)}</code>\n<i>Put this in ADMIN_TELEGRAM_IDS to unlock /status.</i>"), [[B("🏠 Home", "m")]]


def status_screen(stats, worker=None):
    js = stats["jobs_by_status"]
    t = head("🛠 <b>STATUS</b> · <i>operator view</i>\n")
    t += "Jobs: " + (" · ".join(f"{k} {v}" for k, v in sorted(js.items())) or "none") + "\n"
    t += f"Oldest queued: <b>{stats['oldest_queued_seconds']}s</b>\nLast 24h: ✅ {stats['completed_24h']}  ✖ {stats['failed_24h']}\n"
    t += f"AI spend this month: <b>${stats['month_spend_usd']:.2f}</b>\n"
    if worker:
        t += f"Worker: {'alive' if worker.get('alive') else '<b>DEAD</b>'} ({worker.get('workers', 0)} thread(s))\n"
    return t, [[B("🔄 Refresh", "ad"), B("🏠 Home", "m")]]
