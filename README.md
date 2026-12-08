# ImageMagic Pro

Server-rendered Flask image editor with 16 editing tools, a real-time 2K/4K Enhance Studio with Remini-style retouch, an editable/non-editable check, and a heuristic AI-image check. Designed to be indexable by Google and deployable on Vercel's free Hobby plan, Render or Railway, with Cloudflare in front for DNS, TLS and the CDN.

## Project structure

| File | Purpose |
|---|---|
| `app.py` | Flask routes, image processing, `/api/enhance`, SEO endpoints (`/robots.txt`, `/sitemap.xml`) |
| `enhancement.py` | 2K/4K upscaling pipeline + retouch presets (denoise, skin, clarity, vibrance) |
| `features_data.py` | The 16 editing features + 2 analysis checks (single source of truth) |
| `analysis.py` | Editability report and AI-indicator heuristics |
| `templates/base.html` | Shared SSR layout, meta tags, JSON-LD, navigation, footer |
| `templates/index.html` | Classic editor, preview, FAQ, feature grid |
| `templates/enhance.html` | Real-time Enhance Studio with live preview and before/after slider |
| `templates/features.html` | Full feature list page |
| `templates/feature.html` | Indexable detail page for every feature |
| `public/static/` | CSS, logo and background assets served by Flask (and cached by Cloudflare) |
| `tests/test_app.py` | Smoke tests for pages, SEO endpoints, processing and the enhance API |
| `render.yaml` | Render Blueprint: build, start command, health check, env vars |
| `railway.json` | Railway build/start config and health check |
| `Procfile` | Production start command for Railway and other Procfile hosts |
| `requirements.txt` | Pinned dependencies, including Gunicorn |
| `.python-version` | Python version used by Render/Railway |
| `.env.example` | Template for the environment variables |
| `vercel.json` | Optional Vercel project configuration |
| `.vercelignore` | Keeps venv/uploads/tests out of a Vercel deployment |

---

## Step 1 — Run locally

```bash
# Windows PowerShell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

Open <http://localhost:5000>.

Optional environment variables:

```powershell
$env:SECRET_KEY = "a-long-random-string"
$env:SITE_URL = "http://localhost:5000"
$env:FLASK_DEBUG = "1"   # local only
```

## Step 2 — Run the tests

```bash
python -m unittest discover -s tests -v
```

All 20 smoke tests should pass.

## Step 2b — Real-Time Enhancement Studio

Open <http://localhost:5000/enhance>.

- **One-click Auto Retouch** is the default preset: it auto-clears the image, measures noise/contrast/saturation to pick the slider values, detects faces for retouch, and sends only your manual overrides to the server.
- **Auto clear & adjust:** a percentile contrast stretch plus grey-world colour balance runs before any other step.
- **Live preview:** Canvas filters update instantly (via `requestAnimationFrame`) as you drag Sharpen, Denoise, Skin, Clarity, Vibrance and Warmth.
- **Staged server pipeline:** auto clear/adjust → adaptive denoise → skin retouch (face-aware when OpenCV is installed) → Lanczos upscale → clarity → colour → sharpen, with progress feedback.
- **Classic 2K/4K buttons now use the same auto pipeline** — choosing "Enhance to 2K" or "Enhance to 4K" in the main editor auto-clears, auto-adjusts and retouches too.
- **Before/after slider** for the final result, plus full-resolution `/result/<token>` view and `/download/<token>` attachment.
- **Presets:** Auto Retouch (default, one click), Auto Clear & Adjust, Portrait Retouch, Old Photo Restore, Clarity Boost.

Measured locally on an 800×600 source (worst-case synthetic noise):

| Mode | Output | Time |
|---|---|---|
| 2K | 2048 × 1536 | ~2–3 s |
| 4K | 3840 × 2880 | ~7 s |

`POST /api/enhance` accepts `image`, `mode` (`2k`/`4k`), `preset` and the six slider values, and returns JSON with a small preview data URI, `result_url`, `download_url`, dimensions, elapsed time and progress stages.

**AI HD mode (Remini-level):** set `REPLICATE_API_TOKEN` (Vercel/Render env var) to enable **AI HD Cloud** in the studio. This calls external GPU models via API: **Real-ESRGAN** for true super-resolution/upscaling and **CodeFormer/GFPGAN** for face restoration.

**Real-ESRGAN ONNX (Browser, no API token):** the studio can run Real-ESRGAN x4 directly in the browser via `onnxruntime-web`. Put the model in Vercel Blob and set `REAL_ESRGAN_ONNX_URL` (or `REAL_ESRGAN_ONNX_URLS`) to the Blob public URL. The app will prefer that URL, then local `/static/models/real_esrgan_x4.onnx`, then HF fallback.

## Step 3 — Commit cleanly to GitHub

The oversized `venv/` and 60 uploaded test photos have already been **untracked** (they stay on your disk). Confirm:

```bash
git ls-files venv        # should print nothing
git ls-files static/uploads   # should print nothing
git add .
git commit -m "SSR, SEO pages, analysis features and review fixes"
git push
```

> Optional but recommended for a public repo: purge the old files from git history with `git filter-repo` (`git filter-repo --path venv --path static/uploads --invert-paths`). Do this only after telling collaborators, because it rewrites history.

## Step 4 — Deploy the Flask app to Render

Cloudflare Workers cannot run this app reliably: Python Workers execute in Pyodide with a **128 MB memory cap**, and 2K/4K Pillow + NumPy processing needs far more. The working setup is **Flask on Render, Cloudflare in front**.

### 4a. Create the Render service

1. Push this repository to GitHub.
2. Go to <https://dashboard.render.com/blueprints> → **New Blueprint Instance** → connect the repo. Render reads `render.yaml` automatically.
3. Set the environment variables:

   | Variable | Example | Why |
   |---|---|---|
   | `SITE_URL` | `https://imajic-pro.example.com` | Canonical URL, sitemap, Open Graph links |
   | `SECRET_KEY` | long random string | Flash/session signing (generated for you) |
   | `GOOGLE_SITE_VERIFICATION` | `abc123...` | Optional Search Console HTML-tag verification |
   | `GOOGLE_ANALYTICS_ID` | `G-XXXXXXX` | Optional Analytics |
   | `MAX_UPLOAD_BYTES` | `12582912` | Optional upload cap (12 MB default) |

4. Deploy, then check:
   - `https://<service>.onrender.com/healthz` → `{"status":"ok","cv2":false}`
   - `https://<service>.onrender.com/robots.txt`
   - `https://<service>.onrender.com/sitemap.xml`

`render.yaml` runs **one Gunicorn worker with 4 threads** on purpose: the result store is in memory, so multiple workers would make download links 404 at random.

> **Plan note:** Render's Free instance has 512 MB RAM and sleeps after inactivity. Preview edits work, but 2K/4K enhancement can run out of memory. Use the Starter plan (2 GB) if you need reliable 4K.

### 4b. Point Cloudflare DNS at Render

1. In Render → your service → **Settings → Custom Domains**, add your domain (for example `imajic-pro.example.com`). Render shows a CNAME target such as `imajic-pro.onrender.com`.
2. In the Cloudflare dashboard → your zone → **DNS → Records**, add:
   - `CNAME` · name `imajic-pro` · target `<service>.onrender.com` · **Proxy status: DNS only (grey cloud)**.
   - For an apex domain, use a flattened `CNAME` with name `@` to the same target.
3. Wait until Render reports the certificate as **issued and valid**.
4. Edit the DNS record and switch **Proxy status** to **Proxied (orange cloud)**.
5. Cloudflare → **SSL/TLS → Overview** → set mode to **Full (strict)**, and enable **Always Use HTTPS**.
6. Set `SITE_URL` to the custom domain and redeploy if you changed it.

Do **not** use `imajic-pro.alamgeer-dev.workers.dev` for this: a `workers.dev` hostname only serves a Worker. Use a real domain on the Render service. If you must keep that exact URL, deploy a small proxy Worker that forwards requests to the Render hostname.

### 4c. Railway (no-card trial)

Railway gives every new account a one-time **$5 credit for 30 days, no card required**. `railway.json` and the `Procfile` use the same single-worker Gunicorn command, and Railway injects `$PORT`.

1. Sign in at <https://railway.com> with GitHub.
2. **New Project → Deploy from GitHub repo** → select `Alamgeer-dev/imajic-pro`. Approve the Railway GitHub App for the repo if asked.
3. Railway builds with Railpack and starts the service. Add these variables under **Variables**:

   | Key | Value |
   |---|---|
   | `PYTHON_VERSION` | `3.12.7` |
   | `SECRET_KEY` | long random string |
   | `SITE_URL` | the Railway domain you generate in the next step |
   | `MAX_UPLOAD_BYTES` | `12582912` |

4. **Settings → Networking → Generate Domain**, copy the URL, set `SITE_URL` to it, and redeploy/restart.
5. Check `https://<domain>/healthz` → `{"status":"ok","cv2":false}`.

The trial allows up to **1 GB RAM per service**. 2K enhancement should work; 4K may run out of memory. The $5 credit is temporary — after it runs out or after 30 days, Railway requires a paid plan. For long-term free hosting, use Vercel (below) or add a card to Render.

Custom domain: Railway → **Settings → Networking → Custom Domain**, then add the CNAME it shows in Cloudflare (DNS only until Railway verifies, then Proxied + Full strict).

### 4d. Vercel (no card, permanent Hobby plan)

Vercel auto-detects the Flask app from `app.py` + `requirements.txt`. No card is required for the Hobby plan (personal, non-commercial use).

1. Push the repo to GitHub.
2. Go to <https://vercel.com/new> → **Import** `Alamgeer-dev/imajic-pro`.
3. Leave **Root Directory** empty and the build/output settings on their defaults. The framework preset should detect **Flask**.
4. Add these environment variables **before** deploying:

   | Key | Value |
   |---|---|
   | `SITE_URL` | `https://<project>.vercel.app` |
   | `SECRET_KEY` | long random string |
   | `MAX_UPLOAD_BYTES` | `4200000` |
   | `RESULT_JPEG_QUALITY` | `82` |
   | `MAX_OUTPUT_DIM` | `2048` (keeps the embedded download small) |
   | `SERVERLESS` | `1` (Vercel sets `VERCEL=1` automatically, so this is optional) |
   | `GOOGLE_SITE_VERIFICATION` | optional |
   | `GOOGLE_ANALYTICS_ID` | optional |

5. Click **Deploy**, then check:
   - `https://<project>.vercel.app/healthz` → `{"status":"ok","cv2":false}`
   - `https://<project>.vercel.app/` → the real homepage
   - `https://<project>.vercel.app/static/style1.css` → `200`

**Vercel limits to know:**

- Request and response bodies are capped at **4.5 MB**. `MAX_UPLOAD_BYTES=4200000` keeps uploads inside the limit and lets Flask show its own 413 message instead of Vercel's plain error.
- On Vercel the finished result is embedded in the page as a data URI, so **Download result** and **Enhance Studio downloads** keep working even when the next request hits a different function instance. `MAX_OUTPUT_DIM=2048` keeps that page safely under 4.5 MB; `RESULT_JPEG_QUALITY=82` trims it further. Raise `MAX_OUTPUT_DIM` only if you accept possible 4K size failures.
- Analysis checks (`/api/analyze`) are stateless and unaffected by instance routing.
- `vercel.json` sets the function region to `sin1` (Singapore) for lower latency from Pakistan. Change it to `iad1`/`fra1` if you prefer.

**Custom domain:** Vercel → **Settings → Domains** → add your domain and copy the DNS record it shows. In Cloudflare, add that record with **Proxy: DNS only** until Vercel verifies it, then switch to **Proxied** and set SSL/TLS to **Full (strict)**. Finally set `SITE_URL` to the custom domain and redeploy.

## Step 5 — Verify with Google Search Console

1. Open <https://search.google.com/search-console> → **Add property**.
2. Choose **Domain property** (DNS TXT record) or **URL-prefix property** (HTML tag).
   - If using the HTML tag, paste the value into `GOOGLE_SITE_VERIFICATION` and redeploy. Flask will render `<meta name="google-site-verification" ...>` on every page.
3. Click **Verify**.
4. Open **Sitemaps** → enter `sitemap.xml` → **Submit**.
5. Use **URL Inspection** on `/`, `/enhance`, `/features`, and a few `/features/<slug>` pages → **Request indexing**.

## Step 6 — Confirm real SSR (no client-only rendering)

```bash
curl https://your-app.onrender.com/ | Select-String "WebApplication"
curl https://your-app.onrender.com/features/portrait | Select-String "How to use it"
```

If the text is in the raw HTML response, Googlebot sees it without running JavaScript — that is server-side rendering. View source in the browser to check the same thing.

## Step 7 — Google indexing checklist

- [x] Unique `<title>` and meta description on every page
- [x] Canonical URLs
- [x] `robots.txt` and `sitemap.xml`
- [x] Internal links from home → features → detail pages → home
- [x] JSON-LD `WebApplication`, `HowTo` and `FAQPage` structured data
- [x] Semantic HTML (`<main>`, `<nav>`, `<article>`, `<h1>`–`<h3>`), descriptive `alt` text
- [x] Fast, small HTML (compressed thumbnails instead of full base64 images)
- [ ] Search Console verification and sitemap submission (Step 5)
- [ ] Optional: add a custom domain with HTTPS for stronger trust

New pages usually appear within a few days; feature pages can take longer. Keep content unique and avoid thin/duplicate pages.

---

## Notes and limitations

- **Result storage is in-memory.** Download tokens live in the server process for 30 minutes. `render.yaml`/`Procfile` therefore run a single Gunicorn worker, but a restart, deploy or Render Free spin-down clears the store. On serverless hosts (`VERCEL`/`SERVERLESS`) the finished JPEG is embedded in the response instead, so downloads survive instance routing at the cost of a larger page; for heavy production use, store results in S3 / Cloudflare R2 / GCS and put the URL in the token record.
- **AI Image Check is a heuristic** based on metadata markers, camera/editor evidence and weak texture statistics. It deliberately answers Inconclusive when the evidence is thin. It cannot prove AI authorship — the UI, FAQ and structured data all say so.
- **Portrait mode** uses MediaPipe when installed; otherwise an oval mask fallback is used.
- **Face-aware retouch** in the Enhance Studio uses OpenCV Haar cascades when OpenCV is installed (the UI badge reports `face-aware retouch active`); without it, a NumPy edge-guard fallback smooths the whole image. OpenCV is optional and guarded by `CV2_AVAILABLE`.
- **Animated images** are processed from the first frame only.
- Uploads are capped at 12 MB, images at 40 megapixels, output at 4096px, and all numeric form values are clamped server-side.
