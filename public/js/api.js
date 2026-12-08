// Shared API helper. The app token (if the server has APP_TOKEN set) is passed
// once as ?token=... and then remembered on this device.
(function () {
  const KEY = "pl_token";
  const url = new URL(location.href);
  if (url.searchParams.get("token")) {
    localStorage.setItem(KEY, url.searchParams.get("token"));
    url.searchParams.delete("token");
    history.replaceState(null, "", url);
  }

  async function api(path, body) {
    const opts = { headers: { "X-App-Token": localStorage.getItem(KEY) || "" } };
    if (body !== undefined) {
      opts.method = "POST";
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(path, opts);
    if (res.status === 401) {
      const t = prompt("App token (set as APP_TOKEN on the server):");
      if (t) { localStorage.setItem(KEY, t); return api(path, body); }
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw Object.assign(new Error(data.error || `HTTP ${res.status}`), { status: res.status });
    return data;
  }

  const fmt = {
    hm(min) {
      if (min == null) return "–";
      const h = Math.floor(min / 60), m = Math.round(min % 60);
      return `${h}:${String(m).padStart(2, "0")}`;
    },
    time(ms) {
      return new Date(ms).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    },
    num(v, d = 0) { return v == null ? "–" : Number(v).toFixed(d); },
  };

  window.PL = { api, fmt };
})();
