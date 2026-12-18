# DocFloyd Hourly Site & Audio Monitor

Automated Playwright monitoring bot for [https://docfloyd.art](https://docfloyd.art) that runs **every hour** via GitHub Actions.

## What It Checks on Every Hourly Run
1. **Page availability & load time** — verifies HTTP 200 and records load time (ms).
2. **Internal links** — crawls same-domain `<a href>` links and flags broken ones (`404`/`500`/network errors).
3. **Desktop & mobile screenshots** — captures full-page screenshots (`1440x900` and `390x844`) into `screenshots/`.
4. **Embedded audio & iframe players**:
   - Inspects all HTML5 `<audio>` tags (`readyState >= 1`, `audio.error === null`).
   - Inspects all audio `<iframe>` embeds (Spotify, BandLab, SoundCloud, YouTube, Bandcamp, Apple Music, etc.) for non-zero dimensions (`width > 0`, `height > 0`), HTTP status, and zero console errors.
   - Listens to network traffic during page load and flags failed/aborted (`4xx`/`5xx`/aborted) audio or embed requests.
5. **Logs & Artifacts**:
   - Appends every run to `site_check_log.csv` and `audio_check_log.csv` (automatically committed back to `main`).
   - Uploads screenshots and CSV snapshots as GitHub Actions artifacts (retained for 14 days).

## Hourly Automation
The workflow in `.github/workflows/hourly-monitor.yml` runs automatically on the schedule:
```yaml
schedule:
  - cron: '0 * * * *'
```
You can also trigger a run manually anytime from the **Actions -> Hourly Site & Audio Monitor -> Run workflow** button (with an optional custom URL).

## Local Usage
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium

# Run once
python monitor.py --url https://docfloyd.art

# Run tests
pytest -v

# Optional: install hourly cron job on a local Linux/macOS server
chmod +x scripts/install_local_cron.sh
./scripts/install_local_cron.sh https://docfloyd.art
```
