// Phone relay: band -> this page -> IndexedDB queue -> server.
(function () {
  const $ = (id) => document.getElementById(id);
  const { api, fmt } = window.PL;
  const SESSION_KEY = "pl_session";
  const FLUSH_MS = { live: 5000, bedside: 30000 };

  let band = null;
  let session = JSON.parse(localStorage.getItem(SESSION_KEY) || "null");
  let pending = [];            // readings that arrived before the session id
  let recentRR = [];           // [ts, rr] for the rolling 60 s RMSSD
  let flushTimer = null, wakeLock = null, lastUpload = null, flushing = false;
  let stats = { count: 0, min: null, max: null, started: null, firstReading: null, withRR: 0 };
  let rrState = null;          // true while RR is arriving, false during a gap (for the log)
  let minute = { start: null, packets: 0, withRR: 0, beats: 0 };

  function log(msg) {
    const line = `${new Date().toLocaleTimeString()}  ${msg}`;
    const el = $("log");
    el.textContent = line + "\n" + el.textContent.slice(0, 8000);
    console.log(msg);
  }

  function setStatus(s) {
    $("status").textContent = { connecting: "Connecting…", streaming: "Streaming", disconnected: "Disconnected" }[s] || s;
    $("status").className = "pill " + s;
  }

  function rmssd(rr) {
    // Same cleaning as the server: drop beats >20% from their local median.
    const keep = rr.map((x, i) => {
      if (x < 300 || x > 2000) return false;
      const w = rr.slice(Math.max(0, i - 2), i + 3).filter((v) => v >= 300 && v <= 2000).sort((a, b) => a - b);
      const med = w[Math.floor(w.length / 2)];
      return Math.abs(x - med) <= 0.2 * med;
    });
    let sum = 0, n = 0;
    for (let i = 0; i < rr.length - 1; i++) if (keep[i] && keep[i + 1]) { sum += (rr[i + 1] - rr[i]) ** 2; n++; }
    return n >= 2 ? Math.sqrt(sum / n) : null;
  }

  function render() {
    $("sessionInfo").textContent = session
      ? `${session.kind === "bedside" ? "Sleep" : "Live"} session #${session.id} · ${stats.count} readings`
      : "No session";
    $("controls-idle").hidden = !!session;
    $("controls-active").hidden = !(session && band);
    $("stop").hidden = !session;
    $("bedsideToggle").textContent = document.body.classList.contains("bedside-peek")
      ? "Back to bedside screen" : "Bedside screen (dark, keeps awake)";
    $("resume").hidden = !(session && !band);
    $("resumeLabel").textContent = session ? `${session.kind === "bedside" ? "sleep" : "live"} session #${session.id}` : "";
    $("hrMin").textContent = fmt.num(stats.min);
    $("hrMax").textContent = fmt.num(stats.max);
    $("lastUpload").textContent = lastUpload ? fmt.time(lastUpload) : "–";
    PLQueue.count().then((n) => ($("queued").textContent = n));
  }

  async function onReading(r) {
    stats.count++;
    stats.min = stats.min == null ? r.hr : Math.min(stats.min, r.hr);
    stats.max = stats.max == null ? r.hr : Math.max(stats.max, r.hr);
    $("hr").textContent = r.hr;
    $("bedsideHr").textContent = r.hr;
    const now = r.ts;
    r.rr.forEach((x) => recentRR.push([now, x]));
    recentRR = recentRR.filter(([t]) => t > now - 60000);
    const v = recentRR.length >= 20 ? rmssd(recentRR.map(([, x]) => x)) : null;
    $("hrv").textContent = v ? Math.round(v) : "–";
    $("contact").hidden = r.contact !== false;
    // Not every 1-second packet carries a finished beat, so judge RR over a window.
    stats.firstReading = stats.firstReading || now;
    if (r.rr.length) stats.withRR++;
    const rrRecently = recentRR.some(([t]) => t > now - 15000);
    $("rrFlag").hidden = rrRecently || now - stats.firstReading < 15000;
    if (r.rr.length && rrState !== true) { if (rrState === false) log("Beat intervals (RR) resumed"); rrState = true; }
    if (!rrRecently && rrState === true) { log("Beat intervals (RR) stopped arriving for 15 s; heart rate still coming in"); rrState = false; }
    if (!rrRecently && now - stats.firstReading >= 15000 && band && band.nudge) band.nudge().catch(() => {});
    minute.start = minute.start || now;
    minute.packets++; minute.beats += r.rr.length; if (r.rr.length) minute.withRR++;
    if (now - minute.start >= 60000) {
      log(`Last minute: ${minute.packets} packets, ${minute.withRR} with RR, ${minute.beats} beats, HR ${r.hr}, HRV ${v ? Math.round(v) : "–"}`);
      minute = { start: now, packets: 0, withRR: 0, beats: 0 };
    }
    $("rrCount").textContent = `${recentRR.length} beats in last 60 s · ${stats.withRR} of ${stats.count} packets had RR`;
    const item = { ts: r.ts, hr: r.hr, rr: r.rr };
    if (!session) { pending.push(item); return; }
    await PLQueue.add({ session_id: session.id, ...item });
    if (stats.count % 10 === 0) render();
  }

  async function flush(all = false) {
    if (flushing) return;
    flushing = true;
    try {
      do {
        const items = await PLQueue.oldest(600);
        if (!items.length) break;
        const bySession = {};
        items.forEach((i) => (bySession[i.session_id] = bySession[i.session_id] || []).push(i));
        for (const [sid, list] of Object.entries(bySession)) {
          await api("/api/readings", { session_id: Number(sid), readings: list.map(({ ts, hr, rr }) => ({ ts, hr, rr })) });
          await PLQueue.remove(list.map((i) => i.k));
        }
        lastUpload = Date.now();
        if (items.length < 600) break;
      } while (true);
    } catch (e) {
      log(`Upload failed (${e.message}); will retry. Data is safe on this phone.`);
      if (all) throw e;
    } finally {
      flushing = false;
      render();
    }
  }

  function startFlushing() {
    clearInterval(flushTimer);
    flushTimer = setInterval(flush, FLUSH_MS[session ? session.kind : "live"]);
  }

  // Plain-language reasons for the errors Web Bluetooth throws.
  function explain(e) {
    const m = e && e.message ? e.message : String(e);
    if (e && e.name === "NotFoundError")
      return "No device was picked. The list closed, or the band wasn't found. Make sure nRF Connect is fully closed (it holds the band), the band is on your wrist, and try again.";
    if (/gesture/i.test(m))
      return "The browser didn't count that as a tap. Tap the button again.";
    if (e && (e.name === "SecurityError" || e.name === "NotAllowedError"))
      return `Bluetooth was blocked (${m}). In iPhone Settings → Bluefy, turn Bluetooth on, then reload this page.`;
    if (e && e.name === "NetworkError")
      return `Found the band but couldn't connect (${m}). Close other apps using it and try again.`;
    if (e && e.name === "BluefyError")
      return `${m}. Send this exact message to whoever is helping you debug.`;
    return `${e && e.name ? e.name + ": " : ""}${m}${e && e.step ? ` (while ${e.step})` : ""}`;
  }

  function showError(msg) {
    $("connectError").textContent = msg;
    $("connectError").hidden = !msg;
  }

  async function connect(kind, opts = {}) {
    showError("");
    if (!opts.simulate) log(`Opening Bluetooth device list${opts.showAll ? " (all devices)" : ""}…`);
    try {
      band = opts.simulate ? new PLBle.SimulatedBand(log) : new PLBle.WhoopBand(log);
      band.addEventListener("status", (e) => setStatus(e.detail));
      band.addEventListener("reading", (e) => onReading(e.detail));
      await band.choose(opts.showAll);            // needs the button tap, so it goes first
      if (!session) {
        session = await api("/api/session/start", { kind, note: opts.simulate ? "simulated" : null });
        localStorage.setItem(SESSION_KEY, JSON.stringify(session));
        log(`Started ${kind} session #${session.id}`);
      } else {
        log(`Resumed ${session.kind} session #${session.id}`);
      }
      for (const item of pending.splice(0)) await PLQueue.add({ session_id: session.id, ...item });
      stats.started = Date.now();
      startFlushing();
      if (session.kind === "bedside") enterBedside();
    } catch (e) {
      log(`Connect failed: ${e && e.name ? e.name + " " : ""}${e && e.message}`);
      showError(explain(e));
      band = null;
      setStatus("disconnected");
    }
    render();
  }

  async function stop() {
    if (!session) return;
    $("stop").disabled = true;
    try {
      if (band) await band.disconnect();
      band = null;
      exitBedside();
      log("Uploading remaining readings…");
      await flush(true);
      const res = await api("/api/session/end", { id: session.id });
      if (res.sleep && res.sleep.detected) {
        log(`Sleep found: ${fmt.hm(res.sleep.sleep_min)} asleep, HRV ${res.sleep.hrv} ms, resting HR ${res.sleep.resting_hr}`);
      } else if (res.kind === "bedside") {
        log("Session saved, but no sleep period was detected (needs at least ~1 hour of data).");
      } else {
        log("Session saved.");
      }
      session = null;
      localStorage.removeItem(SESSION_KEY);
      clearInterval(flushTimer);
      stats = { count: 0, min: null, max: null, started: null, firstReading: null, withRR: 0 };
      rrState = null; minute = { start: null, packets: 0, withRR: 0, beats: 0 };
      recentRR = [];
      ["hr", "hrv", "bedsideHr"].forEach((id) => ($(id).textContent = "–"));
    } catch (e) {
      log(`Could not finish session (${e.message}). Readings stay queued; tap Stop again when online.`);
    }
    $("stop").disabled = false;
    render();
  }

  // ---- bedside mode: dark screen, keep awake
  async function requestWakeLock() {
    try {
      if ("wakeLock" in navigator) {
        wakeLock = await navigator.wakeLock.request("screen");
        $("wakeWarn").hidden = true;
        return;
      }
    } catch (e) { log(`Wake lock refused: ${e.message}`); }
    $("wakeWarn").hidden = false;
  }
  function enterBedside() {
    document.body.classList.add("bedside");
    requestWakeLock();
    tickClock();
  }
  function exitBedside() {
    document.body.classList.remove("bedside", "bedside-peek");
    if (wakeLock) wakeLock.release().catch(() => {});
    wakeLock = null;
  }
  function tickClock() {
    $("bedsideClock").textContent = new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }
  setInterval(tickClock, 15000);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && document.body.classList.contains("bedside")) requestWakeLock();
    if (document.visibilityState === "hidden" && session) flush();
  });

  // ---- wire up
  $("startLive").onclick = () => connect("live");
  $("startSleep").onclick = () => connect("bedside");
  $("simulate").onclick = () => connect("live", { simulate: true });
  $("showAll").onclick = (e) => { e.preventDefault(); connect("live", { showAll: true }); };
  $("resumeBtn").onclick = () => connect(session.kind);
  $("stop").onclick = stop;
  $("bedsideToggle").onclick = () => {
    const b = document.body.classList;
    if (b.contains("bedside-peek")) b.remove("bedside-peek");   // back to the dark screen
    else enterBedside();
    render();
  };
  $("bedside").onclick = () => { document.body.classList.add("bedside-peek"); render(); };
  $("flushNow").onclick = () => flush();
  $("dashLink").onclick = (e) => {
    if (band && session && !confirm("Opening the dashboard here disconnects the band until you come back and tap Reconnect. Open it anyway?")) e.preventDefault();
  };

  if (!PLBle.WhoopBand.supported()) {
    $("noBle").hidden = false;
    showError("This browser has no Web Bluetooth. On iPhone, open this page in the Bluefy app.");
    log("This browser has no Web Bluetooth. On iPhone open this page in the Bluefy app.");
  }
  setInterval(render, 5000);
  render();
  if (session) log(`Unfinished ${session.kind} session #${session.id} found. Tap Resume to keep recording, or Stop to finish it.`);
})();
