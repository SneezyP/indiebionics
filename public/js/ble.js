// WHOOP 4.0 over Web Bluetooth (works in Bluefy on iPhone, Chrome on Android/Mac).
//
// 1. Switch on heart-rate broadcast with a command on WHOOP's private service
//    (packet format from community reverse engineering, verified against zlib CRC-32).
// 2. Read the standard Heart Rate Measurement characteristic (0x2A37): HR + RR intervals.
(function () {
  // Full 128-bit UUIDs everywhere: some iOS Web Bluetooth browsers reject the
  // 16-bit numbers and names ("battery_service") that the spec also allows.
  const HR_SERVICE = "0000180d-0000-1000-8000-00805f9b34fb";
  const HR_MEASUREMENT = "00002a37-0000-1000-8000-00805f9b34fb";
  const BATTERY_SERVICE = "0000180f-0000-1000-8000-00805f9b34fb";
  const WHOOP_SERVICE = "61080001-8d6d-82b8-614a-1c8cb0f8dcc6";
  const WHOOP_CMD = "61080002-8d6d-82b8-614a-1c8cb0f8dcc6";
  const CMD_TOGGLE_HR_BROADCAST = 0x0e;
  const PACKET_TYPE_COMMAND = 0x23;

  // ---- packet framing: [AA][len u16 LE][crc8(len)][type][seq][cmd][payload][crc32 LE]
  function crc8(bytes) {
    let c = 0;
    for (const b of bytes) {
      c ^= b;
      for (let i = 0; i < 8; i++) c = c & 0x80 ? ((c << 1) ^ 0x07) & 0xff : (c << 1) & 0xff;
    }
    return c;
  }
  const CRC_TABLE = (() => {
    const t = new Uint32Array(256);
    for (let n = 0; n < 256; n++) {
      let c = n;
      for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
      t[n] = c >>> 0;
    }
    return t;
  })();
  function crc32(bytes) {
    let c = 0xffffffff;
    for (const b of bytes) c = CRC_TABLE[(c ^ b) & 0xff] ^ (c >>> 8);
    return (c ^ 0xffffffff) >>> 0;
  }
  function buildCommand(seq, cmd, payload) {
    const body = [PACKET_TYPE_COMMAND, seq & 0xff, cmd, ...payload];
    while (body.length % 4) body.push(0);            // payload is padded to 4 bytes
    const len = body.length + 4;
    const lenBytes = [len & 0xff, (len >> 8) & 0xff];
    const c = crc32(body);
    return Uint8Array.from([0xaa, ...lenBytes, crc8(lenBytes), ...body,
      c & 0xff, (c >>> 8) & 0xff, (c >>> 16) & 0xff, (c >>> 24) & 0xff]);
  }
  function broadcastPacket(on, seq) {
    return buildCommand(seq, CMD_TOGGLE_HR_BROADCAST, [on ? 1 : 0]);
  }
  const hex = (u8) => Array.from(u8, (b) => b.toString(16).padStart(2, "0")).join("");

  // ---- standard Heart Rate Measurement parsing
  function parseHeartRate(dv) {
    const flags = dv.getUint8(0);
    let i = 1, hr;
    if (flags & 0x01) { hr = dv.getUint16(i, true); i += 2; } else { hr = dv.getUint8(i); i += 1; }
    const contactSupported = !!(flags & 0x04);
    const contact = contactSupported ? !!(flags & 0x02) : null;
    if (flags & 0x08) i += 2; // energy expended
    const rr = [];
    if (flags & 0x10) {
      for (; i + 1 < dv.byteLength; i += 2) rr.push(Math.round((dv.getUint16(i, true) * 1000) / 1024));
    }
    return { hr, rr, contact };
  }

  function nextSeq() {
    const s = (parseInt(localStorage.getItem("pl_seq") || "16", 10) + 1) & 0xff;
    localStorage.setItem("pl_seq", String(s));
    return s;
  }

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  // Bluefy sometimes rejects with a bare value (e.g. the number 2) instead of an
  // Error. Wrap it so the page can say what failed and at which step.
  function describe(e, step) {
    if (e && typeof e === "object" && "message" in e) { e.step = e.step || step; return e; }
    let raw;
    try { raw = JSON.stringify(e); } catch (_) { raw = String(e); }
    const err = new Error(`Bluefy returned error ${raw} while ${step}`);
    err.name = "BluefyError";
    err.step = step;
    err.raw = e;
    return err;
  }

  // Open the device picker filtered to WHOOP bands. If Bluefy rejects the
  // filtered list (it has returned a bare "2" here while the unfiltered list
  // still works), fall back to the full list so the user can pick the band.
  // A cancelled picker (NotFoundError) is not retried.
  async function pickBand(filters, optionalServices, log, showAll) {
    const all = { acceptAllDevices: true, optionalServices };
    let device;
    if (showAll) device = await navigator.bluetooth.requestDevice(all);
    else {
      try {
        device = await navigator.bluetooth.requestDevice({ filters, optionalServices });
      } catch (e) {
        if (e && e.name === "NotFoundError") throw e;
        const mine = myBand.get();
        (log || console.log)(`Filtered device list failed (${describe(e, "opening the device list").message}); showing all devices. Pick ${mine || "your WHOOP"}.`);
        device = await navigator.bluetooth.requestDevice(all);
      }
    }
    myBand.check(device);
    return device;
  }

  // The name of this phone's band (e.g. "WHOOP 4C0123456"), remembered after
  // the first successful connection, so it can be told apart from other people's
  // WHOOPs in the device list, and a different band is never synced by accident.
  const BAND_KEY = "pl_band_name";
  const isWhoop = (name) => /^whoop/i.test(name || "");
  const myBand = {
    get: () => localStorage.getItem(BAND_KEY) || "",
    remember(device) {
      if (device && isWhoop(device.name)) {
        localStorage.setItem(BAND_KEY, device.name);
        window.dispatchEvent(new Event("pl-band"));
      }
    },
    check(device) {
      const mine = myBand.get(), name = device && device.name;
      if (!mine || !name || name === mine) return;
      const msg = isWhoop(name)
        ? `“${name}” is not your band (${mine}). It may be someone else’s WHOOP.\n\nConnect anyway and make it your band from now on?`
        : `“${name}” is not a WHOOP band (yours is ${mine}). Connect anyway?`;
      if (!confirm(msg)) throw Object.assign(new Error(`Picked ${name}, not ${mine}; cancelled.`), { name: "NotFoundError" });
    },
    // Bluefy/Chrome may list devices this site was allowed before; use that if
    // it names exactly one WHOOP and nothing is remembered yet.
    async guess() {
      if (myBand.get() || !navigator.bluetooth || !navigator.bluetooth.getDevices) return;
      try {
        const names = [...new Set((await navigator.bluetooth.getDevices()).map((d) => d.name).filter(isWhoop))];
        if (names.length === 1) myBand.remember({ name: names[0] });
      } catch (_) { /* not supported here */ }
    },
  };

  class WhoopBand extends EventTarget {
    constructor(log) {
      super();
      this.log = log || console.log;
      this.device = null;
      this.wantConnected = false;
      this.retry = 0;
    }

    static supported() { return !!(navigator.bluetooth && navigator.bluetooth.requestDevice); }

    async choose(showAll) {
      try {
        this.step = "opening the device list";
        const optionalServices = [HR_SERVICE, WHOOP_SERVICE, BATTERY_SERVICE];
        this.device = await pickBand([{ namePrefix: "WHOOP" }, { namePrefix: "Whoop" }, { services: [HR_SERVICE] }],
          optionalServices, this.log, showAll);
        this.log(`Selected ${this.device.name || "device"} (${this.device.id})`);
        this.device.addEventListener("gattserverdisconnected", () => this._onDisconnect());
        this.wantConnected = true;
        await this._connect();
      } catch (e) {
        throw describe(e, this.step);
      }
    }

    async _connect() {
      this._emit("status", "connecting");
      this.step = "connecting to the band";
      const server = await this.device.gatt.connect();
      this.log("GATT connected");
      myBand.remember(this.device);
      this.step = "turning on heart-rate broadcast";
      this.server = server;
      await this._enableBroadcast(server);
      this.step = "finding the Heart Rate service";
      let hrService = null;
      for (let attempt = 0; attempt < 6 && !hrService; attempt++) {
        try { hrService = await server.getPrimaryService(HR_SERVICE); }
        catch (e) { this.log(`Heart Rate service not ready (${describe(e, this.step).message}); retrying…`); await sleep(1000); }
      }
      if (!hrService) throw new Error("Band did not expose the Heart Rate service. Is broadcast on?");
      this.step = "subscribing to heart rate";
      const ch = await hrService.getCharacteristic(HR_MEASUREMENT);
      let logged = 0;
      ch.addEventListener("characteristicvaluechanged", (ev) => {
        const dv = ev.target.value;
        const r = parseHeartRate(dv);
        if (logged < 5) {      // raw bytes of the first few packets, for debugging
          logged++;
          const bytes = new Uint8Array(dv.buffer, dv.byteOffset, dv.byteLength);
          this.log(`Packet ${hex(bytes)} → HR ${r.hr}, RR [${r.rr.join(", ")}]`);
        }
        this._emit("reading", { ts: Date.now(), ...r });
      });
      await ch.startNotifications();
      this.retry = 0;
      this.log("Streaming heart rate");
      this._emit("status", "streaming");
    }

    async _enableBroadcast(server) {
      try {
        const svc = await server.getPrimaryService(WHOOP_SERVICE);
        const cmd = await svc.getCharacteristic(WHOOP_CMD);
        const pkt = broadcastPacket(true, nextSeq());
        this.log(`Sending broadcast-ON ${hex(pkt)}`);
        if (cmd.writeValueWithResponse) await cmd.writeValueWithResponse(pkt);
        else await cmd.writeValue(pkt);
        this.log("Broadcast-ON accepted");
        await sleep(500);
      } catch (e) {
        // Not fatal: the band may already be broadcasting, or this may be a regular HR strap.
        this.log(`Could not send broadcast-ON (${describe(e, "turning on broadcast").message}). Continuing with standard HR service.`);
      }
    }

    // Re-send broadcast-ON (e.g. when RR stops arriving). Rate-limited to once a minute.
    async nudge() {
      if (!this.server || !this.device || !this.device.gatt.connected) return;
      if (this.lastNudge && Date.now() - this.lastNudge < 60000) return;
      this.lastNudge = Date.now();
      this.log("Re-sending broadcast-ON to ask for beat intervals again");
      await this._enableBroadcast(this.server);
    }

    async _onDisconnect() {
      this._emit("status", "disconnected");
      if (!this.wantConnected) return;
      const delay = Math.min(30000, 1000 * 2 ** this.retry++);
      this.log(`Disconnected. Reconnecting in ${delay / 1000}s…`);
      await sleep(delay);
      if (!this.wantConnected) return;
      try { await this._connect(); } catch (e) { this.log(`Reconnect failed: ${e.message}`); this._onDisconnect(); }
    }

    async disconnect() {
      this.wantConnected = false;
      if (this.device && this.device.gatt.connected) this.device.gatt.disconnect();
    }

    _emit(type, detail) { this.dispatchEvent(new CustomEvent(type, { detail })); }
  }

  // ---- simulator: same events as a real band, for demos and testing without hardware
  class SimulatedBand extends EventTarget {
    constructor(log) { super(); this.log = log || console.log; this.timer = null; }
    async choose() {
      this.log("Simulator started (no band). Readings are synthetic.");
      let beatT = Date.now(), t = 0;
      const gauss = () => Math.sqrt(-2 * Math.log(Math.random() || 1e-9)) * Math.cos(2 * Math.PI * Math.random());
      this.dispatchEvent(new CustomEvent("status", { detail: "streaming" }));
      this.timer = setInterval(() => {
        const now = Date.now();
        t += 1;
        const hr = 66 + 4 * Math.sin(t / 25) + 2 * Math.sin(t / 4.5);
        const rr = [];
        while (beatT < now) {
          const v = Math.round(60000 / hr + gauss() * 28);
          rr.push(v);
          beatT += v;
        }
        const avg = rr.length ? rr.reduce((a, b) => a + b, 0) / rr.length : 60000 / hr;
        this.dispatchEvent(new CustomEvent("reading", { detail: { ts: now, hr: Math.round(60000 / avg), rr, contact: true } }));
      }, 1000);
    }
    async disconnect() { clearInterval(this.timer); this.dispatchEvent(new CustomEvent("status", { detail: "disconnected" })); }
  }

  window.PLBle = { WhoopBand, SimulatedBand, buildCommand, broadcastPacket, parseHeartRate, crc8, crc32, hex, describe, pickBand, myBand };
})();
