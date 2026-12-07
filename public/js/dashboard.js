// Dashboard: Today / Live / Sleep / Trends.
(function () {
  const $ = (id) => document.getElementById(id);
  const { api, fmt } = window.PL;
  const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
  const C = {
    hrv: css("--series-hrv"), hr: css("--series-hr"), grid: css("--grid"), axis: css("--axis"),
    muted: css("--text-muted"), secondary: css("--text-secondary"), surface: css("--surface-1"),
    good: css("--good"), warning: css("--warning"), critical: css("--critical"),
  };
  const ZONE = {
    green: { color: C.good, label: "▲ Green · ready" },
    yellow: { color: C.warning, label: "● Yellow · steady" },
    red: { color: C.critical, label: "▼ Red · take it easy" },
  };
  const STAGES = [
    { code: "W", key: "awake_min", name: "Awake", color: css("--stage-awake"), level: 3 },
    { code: "R", key: "rem_min", name: "REM", color: css("--stage-rem"), level: 2 },
    { code: "L", key: "light_min", name: "Light", color: css("--stage-light"), level: 1 },
    { code: "D", key: "deep_min", name: "Deep", color: css("--stage-deep"), level: 0 },
  ];
  const charts = {};
  let liveTimer = null, liveSince = null, livePoints = [];
  let seriesTimer = null, liveRange = localStorage.getItem("pl_live_range") || "60m";
  const RANGES = {
    "10m": { label: "last 10 minutes", note: "Second by second from the session recording now, HRV over a rolling 60 s." },
    "60m": { label: "last 60 minutes", note: "1-minute averages from all recordings: live, bedside and band memory.", refresh: 15000 },
    "24h": { label: "last 24 hours", note: "5-minute averages from all recordings: live, bedside and band memory.", refresh: 60000 },
  };
  let sleepDays = [], sleepIdx = 0;

  // ---------------------------------------------------------------- charts
  Chart.defaults.color = C.muted;
  Chart.defaults.font.family = 'system-ui, -apple-system, "Segoe UI", sans-serif';
  Chart.defaults.font.size = 12;
  Chart.defaults.plugins.legend.display = false;   // legends are in HTML, next to each chart
  Chart.defaults.animation = false;

  function baseOptions(extra = {}) {
    return {
      responsive: true, maintainAspectRatio: false,
      interaction: { mode: "index", intersect: false },
      plugins: { tooltip: { backgroundColor: "#000", borderColor: C.axis, borderWidth: 1, padding: 10 } },
      scales: {
        x: { grid: { display: false }, border: { color: C.axis }, ticks: { maxTicksLimit: 8 } },
        y: { grid: { color: C.grid }, border: { display: false }, ticks: { maxTicksLimit: 5 } },
      },
      ...extra,
    };
  }
  function timeAxis(min, max) {
    return { type: "linear", min, max, grid: { display: false }, border: { color: C.axis },
      ticks: { maxTicksLimit: 7, callback: (v) => fmt.time(v) } };
  }
  function draw(id, config) {
    if (charts[id]) charts[id].destroy();
    charts[id] = new Chart($(id), config);
    return charts[id];
  }
  const line = (label, data, color, extra = {}) => ({
    label, data, borderColor: color, backgroundColor: color, borderWidth: 2, pointRadius: 0,
    pointHoverRadius: 5, pointHoverBorderColor: C.surface, pointHoverBorderWidth: 2, tension: 0.25, spanGaps: false, ...extra,
  });

  // ------------------------------------------------------------------ util
  function showError(e) {
    $("error").hidden = !e;
    if (e) $("error").textContent = `Couldn't load data: ${e.message || e}`;
  }
  function stageLegend(el, night) {
    const total = STAGES.reduce((a, s) => a + (night[s.key] || 0), 0) || 1;
    el.innerHTML = STAGES.slice().reverse().map((s) =>
      `<span><i class="swatch" style="background:${s.color}"></i>${s.name} ${fmt.hm(night[s.key])} · ${Math.round(100 * (night[s.key] || 0) / total)}%</span>`).join("");
  }
  function stageBar(el, night) {
    const order = ["D", "L", "R", "W"].map((c) => STAGES.find((s) => s.code === c));
    el.innerHTML = order.map((s) =>
      `<div title="${s.name}: ${fmt.hm(night[s.key])}" style="flex:${night[s.key] || 0};background:${s.color}"></div>`).join("");
  }
  function vsBaseline(value, b, unit, higherIsBetter) {
    if (value == null || !b) return "";
    const d = value - b.mean;
    const good = higherIsBetter ? d >= 0 : d <= 0;
    return `${good ? "▲" : "▼"} ${d >= 0 ? "+" : ""}${d.toFixed(1)} ${unit} vs your ${b.mean.toFixed(0)} baseline`;
  }

  // ----------------------------------------------------------------- TODAY
  async function loadToday() {
    const data = await api("/api/today");
    const s = data.open_session;
    $("sessionBanner").hidden = !s;
    if (s) {
      $("sessionBanner").textContent = s.kind === "bedside"
        ? `Recording a sleep session since ${fmt.time(s.started_at)}. It will be scored when you tap Stop on the phone.`
        : `Live session running since ${fmt.time(s.started_at)}. See the Live tab.`;
    }
    const d = data.latest;
    $("empty").hidden = !!d;
    $("todayContent").hidden = !d;
    if (!d) return;
    const det = d.detail, f = det.factors, zone = ZONE[d.zone];
    $("sampleBadge").hidden = !d.is_sample;
    $("score").textContent = d.recovery;
    $("ringArc").setAttribute("stroke", zone.color);
    $("ringArc").setAttribute("stroke-dashoffset", String(326.7 * (1 - d.recovery / 100)));
    $("zoneLabel").innerHTML = `<i class="zone-dot" style="background:${zone.color}"></i>${zone.label.slice(2)}`;

    const rows = [
      ["HRV", `${fmt.num(f.hrv.value)} ms`, f.hrv],
      ["Resting HR", `${fmt.num(f.rhr.value)} bpm`, f.rhr],
      ["Sleep", `${f.sleep.performance}% of need`, f.sleep],
    ];
    const maxC = 1.5;   // contribution that fills half the track
    $("factorRows").innerHTML = rows.map(([name, val, x]) => {
      const w = Math.min(50, (Math.abs(x.contribution) / maxC) * 50);
      return `<div class="factor" title="z = ${x.z}, weight ${x.weight * 100}%">
        <div class="name"><b>${val}</b>${name} · ${Math.round(x.weight * 100)}%</div>
        <div class="track"><div class="bar ${x.contribution >= 0 ? "pos" : "neg"}" style="width:${w}%"></div></div>
        <div class="z">${x.contribution >= 0 ? "+" : ""}${x.contribution.toFixed(2)}</div></div>`;
    }).join("");

    $("tHrv").innerHTML = `${fmt.num(d.hrv)}<small>ms</small>`;
    $("tHrvSub").textContent = vsBaseline(d.hrv, f.hrv.baseline, "ms", true);
    $("tRhr").innerHTML = `${fmt.num(d.resting_hr)}<small>bpm</small>`;
    $("tRhrSub").textContent = vsBaseline(d.resting_hr, f.rhr.baseline, "bpm", false);
    $("tSleep").textContent = fmt.hm(d.sleep_min);
    $("tSleepSub").textContent = d.sleep ? `${fmt.time(d.sleep.onset)} – ${fmt.time(d.sleep.wake)}` : "";
    $("tPerf").innerHTML = `${f.sleep.performance}<small>%</small>`;
    $("tPerfSub").textContent = `need ${fmt.hm(f.sleep.need)}` + (f.sleep.debt > 0 ? ` (incl. ${fmt.hm(f.sleep.debt / 3)} debt)` : "");
    if (d.sleep) { stageBar($("tStageBar"), d.sleep); stageLegend($("tStageLegend"), d.sleep); }

    const b = f.hrv.baseline;
    $("tPersonal").innerHTML = `<div class="stat"><div class="value">${Math.round(b.personal * 100)}<small>% personal</small></div>
      <div class="sub">Baselines built from ${b.n} of your nights · HRV ${b.mean} ± ${b.sd} ms · resting HR ${f.rhr.baseline.mean} ± ${f.rhr.baseline.sd} bpm</div></div>`;
    $("tPersonalBar").style.width = `${b.personal * 100}%`;
  }

  // ------------------------------------------------------------------ LIVE
  async function pollLive() {
    try {
      const data = await api(`/api/live${liveSince ? `?since=${liveSince}` : ""}`);
      showError(null);
      if (!data.session) { $("lSession").textContent = "No sessions yet"; return; }
      const s = data.session;
      $("lSession").textContent = `${s.kind === "bedside" ? "Sleep" : "Live"} #${s.id}${s.note ? ` (${s.note})` : ""}`;
      const ageS = data.last_ts ? Math.round((data.server_now - data.last_ts) / 1000) : null;
      $("lAge").textContent = s.ended_at ? "ended" : ageS == null ? "waiting for data…" : ageS < 15 ? "receiving now" : `last reading ${ageS}s ago`;
      if (data.points.length) {
        livePoints = livePoints.concat(data.points);
        liveSince = data.points[data.points.length - 1].ts;
      }
      const cutoff = (data.last_ts || Date.now()) - 10 * 60000;
      livePoints = livePoints.filter((p) => p.ts > cutoff);
      const last = livePoints[livePoints.length - 1];
      $("lHr").textContent = last ? last.hr : "–";
      const lastHrv = [...livePoints].reverse().find((p) => p.rmssd != null);
      $("lHrv").textContent = lastHrv ? Math.round(lastHrv.rmssd) : "–";
      if (liveRange !== "10m") return;                     // the 60 min / 24 h charts come from loadSeries
      const end = data.last_ts || Date.now();
      const first = livePoints.length ? livePoints[0].ts : cutoff;
      renderLiveCharts(livePoints.map((p) => ({ x: p.ts, y: p.hr })), livePoints.map((p) => ({ x: p.ts, y: p.rmssd })),
        Math.min(Math.max(cutoff, first), end - 2 * 60000), end);  // at least a 2-min window
    } catch (e) { showError(e); }
  }
  async function loadSeries() {
    try {
      const data = await api(`/api/series?range=${liveRange}`);
      const mid = data.bucket_ms / 2;
      renderLiveCharts(data.points.map((p) => ({ x: p.t + mid, y: p.hr })), data.points.map((p) => ({ x: p.t + mid, y: p.hrv })),
        data.start, data.end, data.bucket_ms);
      $("liveRangeNote").textContent = data.readings
        ? RANGES[liveRange].note
        : `No recordings in the ${RANGES[liveRange].label}. Start a session on the Record tab, or sync band memory.`;
    } catch (e) { showError(e); }
  }
  // A point with no neighbours would be invisible in a line chart, so give lone points a dot.
  const lonePoint = (ctx) => {
    const d = ctx.dataset.data, i = ctx.dataIndex, empty = (j) => j < 0 || j >= d.length || d[j].y == null;
    return d[i] && d[i].y != null && empty(i - 1) && empty(i + 1) ? 3 : 0;
  };
  function renderLiveCharts(hr, hrv, min, max, bucket = 0) {
    const title = (it) => {
      const t = it[0].parsed.x - bucket / 2;
      return bucket ? `${fmt.time(t)}–${fmt.time(t + bucket)}` : fmt.time(t);
    };
    for (const [id, data, color, label] of [["chartLiveHr", hr, C.hr, "HR"], ["chartLiveHrv", hrv, C.hrv, "HRV"]]) {
      if (charts[id]) {
        charts[id].data.datasets[0].data = data;
        charts[id].options.scales.x.min = min;
        charts[id].options.scales.x.max = max;
        charts[id].options.plugins.tooltip.callbacks.title = title;
        charts[id].update("none");
      } else {
        draw(id, { type: "line", data: { datasets: [line(label, data, color, { tension: 0.3, pointRadius: lonePoint })] },
          options: baseOptions({ scales: { x: timeAxis(min, max), y: baseOptions().scales.y },
            plugins: { tooltip: { backgroundColor: "#000", borderColor: C.axis, borderWidth: 1, padding: 10, callbacks: { title } } } }) });
      }
    }
  }
  function setRange(r) {
    liveRange = RANGES[r] ? r : "60m";
    localStorage.setItem("pl_live_range", liveRange);
    document.querySelectorAll(".seg button").forEach((b) => b.classList.toggle("active", b.dataset.range === liveRange));
    document.querySelectorAll(".rangeLabel").forEach((el) => (el.textContent = RANGES[liveRange].label));
    $("liveRangeNote").textContent = RANGES[liveRange].note;
  }
  function startLive() {
    stopLive();
    setRange(liveRange);
    liveSince = null; livePoints = [];
    pollLive();
    liveTimer = setInterval(pollLive, 2000);                // headline numbers always stay live
    if (liveRange !== "10m") { loadSeries(); seriesTimer = setInterval(loadSeries, RANGES[liveRange].refresh); }
  }
  function stopLive() { clearInterval(liveTimer); clearInterval(seriesTimer); liveTimer = seriesTimer = null; }
  document.querySelectorAll(".seg button").forEach((b) => (b.onclick = () => { setRange(b.dataset.range); startLive(); }));

  // ----------------------------------------------------------------- SLEEP
  async function loadSleep(day) {
    const data = await api(`/api/sleep${day ? `?day=${day}` : ""}`);
    sleepDays = data.days;
    if (!data.night) { $("sleepDay").textContent = "No nights yet"; $("sleepContent").hidden = true; return; }
    $("sleepContent").hidden = false;
    sleepIdx = sleepDays.indexOf(data.day);
    $("prevDay").disabled = sleepIdx >= sleepDays.length - 1;
    $("nextDay").disabled = sleepIdx <= 0;
    const n = data.night, d = data.daily, f = d.detail.factors;
    $("sleepDay").textContent = new Date(data.day + "T12:00").toLocaleDateString([], { weekday: "long", month: "short", day: "numeric" });
    $("sleepSample").hidden = !n.is_sample;
    $("sAsleep").textContent = fmt.hm(n.sleep_min);
    $("sWindow").textContent = `${fmt.time(n.onset)} – ${fmt.time(n.wake)} · awake ${fmt.hm(n.awake_min)}`;
    $("sNeed").textContent = fmt.hm(f.sleep.need);
    $("sNeedSub").textContent = `${f.sleep.performance}% met · baseline ${fmt.hm(f.sleep.base_need)}`;
    $("sHrv").innerHTML = `${fmt.num(n.hrv)}<small>ms</small>`;
    $("sRhr").innerHTML = `${fmt.num(n.resting_hr)}<small>bpm</small>`;
    stageLegend($("sStageLegend"), n);

    const tl = n.timeline, t0 = tl.start;
    const xs = tl.hr.map((_, i) => t0 + i * 60000);
    const min = xs[0], max = xs[xs.length - 1];
    const levelOf = Object.fromEntries(STAGES.map((s) => [s.code, s.level]));
    const hyp = [...tl.stage].map((c, i) => ({ x: xs[i], y: c in levelOf ? levelOf[c] : null }));
    const onset = n.onset, wake = n.wake;

    draw("chartHypno", {
      type: "line",
      data: { datasets: [{ data: hyp, stepped: true, borderWidth: 2, pointRadius: 0, spanGaps: false,
        segment: { borderColor: (ctx) => (STAGES.find((s) => s.level === ctx.p0.parsed.y) || STAGES[0]).color } }] },
      options: baseOptions({
        scales: { x: timeAxis(min, max),
          y: { min: -0.4, max: 3.4, grid: { color: C.grid }, border: { display: false },
            afterBuildTicks: (axis) => { axis.ticks = [0, 1, 2, 3].map((value) => ({ value })); },
            ticks: { stepSize: 1, callback: (v) => (STAGES.find((s) => s.level === v) || {}).name || "" } } },
        plugins: { tooltip: { callbacks: { title: (it) => fmt.time(it[0].parsed.x),
          label: (it) => (STAGES.find((s) => s.level === it.parsed.y) || {}).name || "no data" } } },
      }),
    });
    const inSleep = (x) => x >= onset && x < wake;
    for (const [id, arr, color, unit] of [["chartSleepHr", tl.hr, C.hr, "bpm"], ["chartSleepHrv", tl.hrv, C.hrv, "ms"]]) {
      draw(id, { type: "line",
        data: { datasets: [line(unit, arr.map((v, i) => ({ x: xs[i], y: v })), color, {
          segment: { borderColor: (ctx) => (inSleep(ctx.p0.parsed.x) ? color : C.axis) } })] },
        options: baseOptions({ scales: { x: timeAxis(min, max), y: baseOptions().scales.y },
          plugins: { tooltip: { callbacks: { title: (it) => fmt.time(it[0].parsed.x), label: (it) => `${Math.round(it.parsed.y)} ${unit}` } } } }) });
    }
  }

  // ---------------------------------------------------------------- TRENDS
  async function loadTrends() {
    const { days } = await api("/api/trends?days=30");
    const labels = days.map((d) => new Date(d.day + "T12:00").toLocaleDateString([], { month: "short", day: "numeric" }));
    const zoneColor = (z) => ZONE[z].color;
    const bar = { borderRadius: { topLeft: 4, topRight: 4 }, borderSkipped: "bottom", maxBarThickness: 24 };

    draw("chartRecovery", { type: "bar",
      data: { labels, datasets: [{ label: "Recovery", data: days.map((d) => d.recovery),
        backgroundColor: days.map((d) => zoneColor(d.zone)), ...bar }] },
      options: baseOptions({ scales: { x: baseOptions().scales.x, y: { ...baseOptions().scales.y, min: 0, max: 100 } },
        plugins: { tooltip: { callbacks: { label: (it) => `${it.parsed.y}% · ${ZONE[days[it.dataIndex].zone].label}${days[it.dataIndex].is_sample ? " (sample)" : ""}` } } } }) });

    const banded = (key, bkey, color, wash, unit) => ({ type: "line", data: { labels, datasets: [
      { label: "baseline +1 SD", data: days.map((d) => d[bkey].mean + d[bkey].sd), borderWidth: 0, pointRadius: 0, fill: "+1", backgroundColor: wash },
      { label: "baseline −1 SD", data: days.map((d) => d[bkey].mean - d[bkey].sd), borderWidth: 0, pointRadius: 0, fill: false },
      line(`nightly (${unit})`, days.map((d) => d[key]), color, { pointRadius: 3, pointBorderColor: C.surface, pointBorderWidth: 2, tension: 0.2 }),
    ] }, options: baseOptions({ plugins: { tooltip: { filter: (it) => it.datasetIndex === 2,
      callbacks: { afterLabel: (it) => { const b = days[it.dataIndex][bkey]; return `baseline ${b.mean} ± ${b.sd} (${Math.round(b.personal * 100)}% personal)`; } } } } }) });
    draw("chartHrv", banded("hrv", "hrv_baseline", C.hrv, "rgba(57,135,229,.18)", "ms"));
    draw("chartRhr", banded("resting_hr", "rhr_baseline", C.hr, "rgba(230,103,103,.18)", "bpm"));

    draw("chartSleep", { data: { labels, datasets: [
      { type: "bar", label: "asleep (h)", data: days.map((d) => +(d.sleep_min / 60).toFixed(2)), backgroundColor: C.hrv, ...bar, order: 2 },
      { type: "line", label: "need (h)", data: days.map((d) => +(d.sleep_need_min / 60).toFixed(2)), borderColor: C.secondary,
        borderWidth: 2, pointRadius: 0, stepped: "middle", order: 1 },
    ] }, options: baseOptions({ plugins: { tooltip: { callbacks: { label: (it) => `${it.dataset.label.split(" ")[0]} ${fmt.hm(it.parsed.y * 60)}` } } } }) });

    $("trendTable").innerHTML = `<table class="data"><thead><tr><th>Night</th><th>Recovery</th><th>HRV (ms)</th><th>Resting HR</th><th>Asleep</th><th>Need</th></tr></thead><tbody>${
      days.slice().reverse().map((d) => `<tr><td>${d.day}${d.is_sample ? " *" : ""}</td><td>${d.recovery} (${d.zone})</td><td>${fmt.num(d.hrv)}</td><td>${fmt.num(d.resting_hr)}</td><td>${fmt.hm(d.sleep_min)}</td><td>${fmt.hm(d.sleep_need_min)}</td></tr>`).join("")
    }</tbody></table><p class="muted" style="font-size:12px">* sample data</p>`;
  }

  // ---------------------------------------------------------------- router
  async function route() {
    const view = (location.hash || (location.pathname === "/relay" ? "#record" : "#today")).slice(1);
    document.querySelectorAll(".view").forEach((v) => (v.hidden = v.id !== `view-${view}`));
    document.querySelectorAll(".tabs a").forEach((a) => a.classList.toggle("active", a.dataset.view === view));
    if (view !== "live") stopLive();
    try {
      showError(null);
      if (view === "today") await loadToday();
      if (view === "live") startLive();
      if (view === "sleep") await loadSleep();
      if (view === "trends") await loadTrends();
    } catch (e) { showError(e); }
  }
  $("prevDay").onclick = () => loadSleep(sleepDays[sleepIdx + 1]).catch(showError);
  $("nextDay").onclick = () => loadSleep(sleepDays[sleepIdx - 1]).catch(showError);
  window.addEventListener("hashchange", route);
  route();
})();
