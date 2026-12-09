# IndieBionics

A light, personal take on a recovery wearable app, built for a WHOOP 4.0 with no membership.

Data path: **band → iPhone (Bluefy browser) → server → web dashboard**

- **Live:** heart rate and HRV (RMSSD) streamed from the band's standard Bluetooth Heart Rate service.
- **Sleep:** an overnight "bedside" session. Sleep onset, wake, and estimated stages come from heart rate and HRV.
- **Recovery 0–100:** a weighted z-score of HRV (50%), resting HR (30%) and sleep vs. need (20%) against *your* baselines. It's mapped through a logistic curve to green/yellow/red.
- **Personalization:** each baseline is weighted n/(n+7) toward your own nights, so it starts from a population prior and is about 80% yours after a month.

The server uses only the Python standard library: SQLite locally, Postgres in the cloud. Charts use Chart.js from a CDN, and there's no build step.

## Run locally
```bash
python3 scripts/seed.py      # optional: 30 nights of SAMPLE history (labelled in the UI)
python3 -m app.server        # http://localhost:8000  (dashboard; Record tab = phone relay, /relay opens it)
python3 -m unittest discover -s tests
```
`python3 scripts/seed.py --clear` removes the sample nights. Real nights are never touched.

## Step 1: band check (≈30 min, do this first)
1. Install **nRF Connect** (free) on the iPhone and scan. The band shows up as `WHOOP …`; connect to it.
2. Find the service `61080001-8d6d-82b8-614a-1c8cb0f8dcc6` and write to characteristic `61080002-…` this byte array (hex):
   `aa0800a823080e016c935474`. That switches heart-rate broadcast on. Accept a pairing prompt if iOS shows one.
3. Open the **Heart Rate** service (0x180D) → **Heart Rate Measurement** (0x2A37) and tap subscribe.
   You should see HR values, and the **RR-Interval** field should be filled in. RR is what HRV needs.
4. Disconnect nRF Connect. Only one app can hold the band at a time.

If the band won't broadcast, any ~$30 Bluetooth chest strap speaks the same standard and works with the app unchanged.
To switch broadcast off later, write `aa0800a823090e00cdc99102`.

## Step 2: deploy (Render + Neon, both free)
1. **Neon** (neon.tech): create a project and copy the connection string (`postgresql://…sslmode=require`).
2. Push this folder to a GitHub repo.
3. **Render** (render.com): New → Blueprint → pick the repo. It reads `render.yaml`. Set:
   - `DATABASE_URL` = the Neon string
   - `APP_TOKEN` = any long random string; it protects recording and band uploads. The dashboard itself is readable by anyone with the link; add `PRIVATE_READS=1` to require the token for viewing too
   - `TZ` = your time zone (default `America/New_York`)
4. Optional sample history in the cloud: `DATABASE_URL='…' python3 scripts/seed.py` from your laptop.
   This needs `pip install "psycopg[binary]"` locally.
5. Open `https://<your-app>.onrender.com/?token=<APP_TOKEN>` once on each device. The token is remembered.

Free Render instances sleep after ~15 idle minutes. The first request takes ~30–60 s, so open the dashboard a minute before presenting.

## Step 3: use it on the iPhone
1. Install **Bluefy** from the App Store. Safari can't do Bluetooth from a web page.
2. In Bluefy open `https://<your-app>.onrender.com/relay?token=<APP_TOKEN>`.
3. The **Record** tab connects the band. Switching to Today / Live / Sleep / Trends on the same page keeps it connected,
   so the phone can record and show the dashboard at once. Leaving the page or the app drops it.
4. **Live session** for daytime and demos; **Sleep (bedside)** at night.
   - Bedside: the phone goes on the charger with the page open. The screen dims to near-black.
   - If Bluefy can't keep the screen awake, the page says so. Then set *Auto-Lock → Never* for the night.
   - iOS cuts Bluetooth when the page is backgrounded or the screen locks. Readings are queued on the phone and uploaded later, so gaps are the only cost.
5. In the morning tap **Stop & save session**. The night is scored and appears on the dashboard.
   If you forget, it's auto-closed and scored 45 minutes after the last reading.

"Simulate a band" on the relay page streams synthetic data through the same path. It's useful as a demo backup.

### Band memory (no gaps)
The band records one record per second to its own memory whether or not a phone is connected.
**Sync band memory** on the relay page downloads it, so band→phone dropouts no longer leave gaps, and daytime is covered too.
- Pairs with the band (accept the iOS pairing prompt if shown), sets its clock, shows how much is waiting, then downloads batch by batch.
- The band sends history at roughly 10 records/s, so one night takes ~45 min and a full day ~2.5 h. Keep the page open and in front; the screen is kept awake.
- Each batch is checked on the phone (no damaged packets, no unknown packet types, plausible heart rate; v25 optical bursts are skipped) and saved in the phone's IndexedDB **before** the band is told it may free that memory, so the band never waits on the server. Saved batches upload in the background and are deleted from the phone only once the server has them; if the network drops or the page reloads, they upload on the next visit. A batch that fails the check stops the sync and stays on the band. Raw frames are archived in `history_raw` (in full for batches with unfamiliar record layouts) so history can be re-decoded later.
- A Live session left running overnight (3+ hours) is sleep-scored like a bedside one.
- Afterwards every night it touched is scored over 8 pm–noon, using your evening heart rate as the awake reference.
- Don't connect the band to the official WHOOP app again: it can update the firmware, and newer firmware has started blocking open-source access on WHOOP 5.0.

## Layout
| Path | What |
|---|---|
| `app/metrics.py` | RR cleaning, RMSSD, sleep detection & staging, baselines, recovery (pure functions) |
| `app/service.py` | sessions, readings, nightly processing, read models for each view |
| `app/server.py` | HTTP API + static files |
| `app/db.py` | SQLite / Postgres layer |
| `app/synth.py` | synthetic overnight data (tests, seed) |
| `public/js/ble.js`, `queue.js`, `relay.js` | Record tab: Bluetooth, durable upload queue, bedside mode |
| `public/js/memory.js`, `app/history.py` | band memory download (phone) and decoding (server) |
| `public/index.html`, `public/js/dashboard.js` | one page: Today / Live / Sleep / Trends / Record |
| `scripts/seed.py` | sample history |

## Honest limits
- Not a medical device.
- Sleep stages are estimates from heart rate and HRV only. WHOOP also uses accelerometer and skin temperature, which only its private data channel provides.
- On synthetic nights, detected sleep is usually within a few minutes of the truth, and up to ~45 min off on harder nights. Real nights will be noisier.

## Backlog
- Use the accelerometer and skin-temperature fields that come with band memory (decoded, not yet used).
- Daytime heart-rate view from band memory.
- Import a WHOOP data-export CSV.
