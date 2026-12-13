# Clip Intelligence v0.1 — Foundation

One flat folder. One server. Python serves both the API and the web app (an installable PWA).

Files
- main.py: API + serves the web app
- youtube.py: URL validation, YouTube metadata
- transcript.py: SRT / VTT / TXT parsing
- test_core.py: tests
- index.html, app.js, style.css, manifest.json, icon.svg: the app
- schema.sql: database tables
- requirements.txt, .env.example

Setup
1. Supabase: create a project, run schema.sql in the SQL editor, enable email sign-in.
2. YouTube: enable "YouTube Data API v3" in Google Cloud and create an API key.
3. Copy .env.example to .env and fill in all four values.
4. Run:
   pip install -r requirements.txt
   python -m unittest test_core
   uvicorn main:app --reload
5. Open http://localhost:8000, create an account, create a project, paste YouTube links.

Rules built in
- Each video is stored once and reused across projects.
- No transcript means "can't analyse yet"; never marked analysed.
- Plain-text transcripts are saved with timing = none.
- No video downloading.

Next: v0.2 Video intelligence.
