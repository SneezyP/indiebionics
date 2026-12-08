// Band memory download: read the WHOOP 4.0's onboard history over Web Bluetooth.
//
// The band records one record per second whether or not anything is connected.
// We pair (one confirmed write), set its clock, ask for history, and receive it in
// batches, each closed by a HISTORY_END marker. A batch is only acknowledged (which
// lets the band free that memory) after the server has stored it and confirmed it
// decodes into sensible heart-rate data. Without an ack the band keeps the data.
//
// Protocol per community reverse engineering (scandolo/openwhoop docs/protocol.md,
// johnmiddleton12/wearable FINDINGS.md); independent implementation.
(function () {
  const { buildCommand, crc8, crc32, hex, describe } = window.PLBle;
  const SVC = "61080001-8d6d-82b8-614a-1c8cb0f8dcc6";
  const CH = (n) => `6108000${n}-8d6d-82b8-614a-1c8cb0f8dcc6`;
  const HR_SERVICE = "0000180d-0000-1000-8000-00805f9b34fb";
  const BATTERY_SERVICE = "0000180f-0000-1000-8000-00805f9b34fb";
  const T = { RESPONSE: 36, HISTORICAL: 47, EVENT: 48, METADATA: 49 };
  const C = { SET_CLOCK: 10, GET_CLOCK: 11, ABORT: 20, SEND_HISTORY: 22, HISTORY_RESULT: 23,
              BATTERY: 26, DATA_RANGE: 34, HELLO: 35 };
  const META = { START: 1, END: 2, COMPLETE: 3 };
  const MIN_TS = 1577836800;          // 2020-01-01; earlier = clock not set
  const QUIET_MS = 30000;             // band silent this long -> stop

  const u32 = (d, i) => (d[i] | (d[i + 1] << 8) | (d[i + 2] << 16) | (d[i + 3] << 24)) >>> 0;
  const le32 = (n) => [n & 0xff, (n >>> 8) & 0xff, (n >>> 16) & 0xff, (n >>> 24) & 0xff];

  function parse(f) {
    if (f.length < 11 || f[0] !== 0xaa || crc8(f.subarray(1, 3)) !== f[3]) return null;
    const total = (f[1] | (f[2] << 8)) + 4;
    if (f.length < total) return null;
    const inner = f.subarray(4, total - 4);
    if (crc32(inner) !== u32(f, total - 4)) return null;
    return { type: inner[0], seq: inner[1], cmd: inner[2], data: inner.slice(3) };
  }

  // Is it safe to tell the band it may free this batch? Same rules as the server's
  // app/history.py (decode_batch + batch_looks_right), run on the phone so the band
  // doesn't wait for an upload round trip. The server re-checks and keeps raw bytes.
  const SENSOR_ONLY = new Set([25]);            // v25 = optical burst, no HR in it
  function hrRecord(type, version, d) {
    if (type === 43) {
      if (d.length < 24) return null;
      const r = { ts: u32(d, 4), hr: d[14], rr: d[15] > 0 && d[15] <= 4 };
      return r.ts >= MIN_TS && (r.hr === 0 || (r.hr >= 25 && r.hr <= 220)) ? r : null;
    }
    const need = { 12: 85, 24: 85, 10: 1188, 9: 24, 7: 25 }[version];
    if (need === undefined || d.length < Math.max(16, need)) return null;
    return { ts: u32(d, 4), hr: version === 7 ? d[24] : d[14], rr: version !== 7 && d[15] > 0 && d[15] <= 4 };
  }
  function checkBatch(frames) {
    const now = Date.now() / 1000;
    const s = { frames: frames.length, crc: 0, records: 0, good: 0, badTs: 0, undecoded: 0, unknown: 0, sensor: 0,
                archived: 0, versions: {}, types: {}, firstTs: null, lastTs: null };
    for (const f of frames) {
      const p = parse(f);
      if (!p) { s.crc++; continue; }
      s.types[p.type] = (s.types[p.type] || 0) + 1;
      if (p.type === T.EVENT || p.type === 50) continue;
      if (p.type !== 43 && p.type !== T.HISTORICAL) { s.unknown++; continue; }
      if (p.type === T.HISTORICAL) {
        s.versions[p.seq] = (s.versions[p.seq] || 0) + 1;
        if (SENSOR_ONLY.has(p.seq)) { s.sensor++; continue; }
      }
      const r = hrRecord(p.type, p.seq, p.data);
      if (!r) {
        const ts = p.data.length >= 8 ? u32(p.data, 4) : 0;
        if (p.type === T.HISTORICAL && ts >= MIN_TS && ts <= now + 86400) s.archived++;   // kept raw by the server
        else s.undecoded++;
        continue;
      }
      s.records++;
      if (r.ts < MIN_TS || r.ts > now + 86400) { s.badTs++; continue; }
      if (r.hr === 0 || (r.hr >= 25 && r.hr <= 220)) s.good++;
      s.firstTs = Math.min(s.firstTs ?? r.ts, r.ts);
      s.lastTs = Math.max(s.lastTs ?? r.ts, r.ts);
    }
    s.ok = !s.crc && !s.unknown && !s.undecoded &&
           (s.records === 0 || (s.good / s.records >= 0.8 && s.badTs / s.records <= 0.2));
    return s;
  }

  // Big frames arrive split over several notifications; rebuild them by length.
  class Reassembler {
    constructor() { this.buf = new Uint8Array(0); }
    push(chunk) {
      const m = new Uint8Array(this.buf.length + chunk.length);
      m.set(this.buf); m.set(chunk, this.buf.length); this.buf = m;
      const out = [];
      for (;;) {
        const s = this.buf.indexOf(0xaa);
        if (s < 0) { this.buf = new Uint8Array(0); break; }
        if (s > 0) this.buf = this.buf.slice(s);
        if (this.buf.length < 4) break;
        const total = (this.buf[1] | (this.buf[2] << 8)) + 4;
        if (crc8(this.buf.subarray(1, 3)) !== this.buf[3] || total > 8192) { this.buf = this.buf.slice(1); continue; }
        if (this.buf.length < total) break;
        out.push(this.buf.slice(0, total));
        this.buf = this.buf.slice(total);
      }
      return out;
    }
  }

  class BandMemory {
    constructor(log) {
      this.log = log || console.log;
      this.waiters = [];
      this.seq = Math.floor(Math.random() * 200);
      this.onData = null;
      this.writes = Promise.resolve();
      this.step = "opening the device list";
    }

    async connect() {
      try {
        this.device = await navigator.bluetooth.requestDevice({
          filters: [{ namePrefix: "WHOOP" }, { namePrefix: "Whoop" }, { services: [SVC] }],
          optionalServices: [SVC, HR_SERVICE, BATTERY_SERVICE],
        });
        this.log(`Selected ${this.device.name || "device"}`);
        this.step = "connecting to the band";
        const gatt = await this.device.gatt.connect();
        this.step = "opening the band's data channels";
        const svc = await gatt.getPrimaryService(SVC);
        this.tx = await svc.getCharacteristic(CH(2));
        const routes = [[3, (f) => this._response(f)], [4, () => {}], [5, (f) => this.onData && this.onData(f)]];
        for (const [n, handle] of routes) {
          const ch = await svc.getCharacteristic(CH(n));
          const asm = new Reassembler();
          ch.addEventListener("characteristicvaluechanged", (ev) => {
            const v = ev.target.value;
            for (const f of asm.push(new Uint8Array(v.buffer, v.byteOffset, v.byteLength).slice())) handle(f);
          });
          await ch.startNotifications();
        }
      } catch (e) {
        throw describe(e, this.step);
      }
    }

    disconnect() {
      try { if (this.device && this.device.gatt.connected) this.device.gatt.disconnect(); } catch (_) {}
    }

    // ---- commands
    _write(bytes) {
      const p = this.writes.catch(() => {}).then(() =>
        this.tx.writeValueWithResponse ? this.tx.writeValueWithResponse(bytes) : this.tx.writeValue(bytes));
      this.writes = p;
      return p;
    }
    _next() { this.seq = (this.seq + 1) & 0xff; return this.seq; }
    send(cmd, payload = [0]) { return this._write(buildCommand(this._next(), cmd, payload)); }

    request(cmd, payload = [0], timeout = 8000) {
      const seq = this._next();
      return new Promise((resolve, reject) => {
        const w = { cmd, seq, resolve, reject };
        const drop = () => { this.waiters = this.waiters.filter((x) => x !== w); };
        w.timer = setTimeout(() => { drop(); reject(new Error(`band did not answer command ${cmd}`)); }, timeout);
        this.waiters.push(w);
        this._write(buildCommand(seq, cmd, payload)).catch((e) => { clearTimeout(w.timer); drop(); reject(describe(e, `sending command ${cmd}`)); });
      });
    }

    _response(f) {
      const p = parse(f);
      if (!p || p.type !== T.RESPONSE || p.data[1] === 2) return;          // 2 = pending, real reply follows
      const w = this.waiters.find((x) => x.cmd === p.cmd && x.seq === p.data[0]) || this.waiters.find((x) => x.cmd === p.cmd);
      if (!w) return;
      this.waiters = this.waiters.filter((x) => x !== w);
      clearTimeout(w.timer);
      w.resolve(p);
    }

    // ---- pair, set the clock, see what's stored
    async prepare() {
      this.step = "pairing with the band";
      let bat;
      try {
        bat = await this.request(C.BATTERY, [0], 20000);       // a confirmed write makes the band pair
      } catch (e) {
        throw new Error(`The band didn't answer on its private channel (${e.message}). If iOS showed a pairing prompt, accept it and try again.`);
      }
      const battery = bat.data.length >= 4 ? (bat.data[2] | (bat.data[3] << 8)) / 10 : null;
      this.log(`Paired. Band battery ${battery == null ? "?" : battery.toFixed(0)}%`);
      await this.request(C.HELLO).catch(() => {});

      // Records are stamped with the band's clock; with no clock it withholds data or stamps 1971.
      const now = Math.floor(Date.now() / 1000);
      const clock = await this.request(C.GET_CLOCK).then((p) => (p.data.length >= 6 ? u32(p.data, 2) : null)).catch(() => null);
      if (clock === null || Math.abs(clock - now) > 5) {
        const sub = Math.floor((Date.now() % 1000) * 32.768);   // 1/32768 s
        await this.request(C.SET_CLOCK, [...le32(now), sub & 0xff, (sub >> 8) & 0xff, 0, 0, 0])
          .then(() => this.log(`Band clock was ${clock && clock > MIN_TS ? new Date(clock * 1000).toLocaleString() : "not set"}; set to now`))
          .catch((e) => this.log(`Could not set the band clock (${e.message})`));
      }

      let range = null;
      try {
        const d = (await this.request(C.DATA_RANGE)).data;
        if (d.length >= 63) {
          const r = { oldest: u32(d, 35), trim: u32(d, 43), newest: u32(d, 59), usedPages: u32(d, 27), freePages: u32(d, 31) };
          if (r.newest > MIN_TS && r.trim > MIN_TS && r.newest >= r.trim) range = r;
          this.log(`Memory range: oldest ${new Date(r.oldest * 1000).toLocaleString()}, not yet downloaded since ` +
                   `${new Date(r.trim * 1000).toLocaleString()}, newest ${new Date(r.newest * 1000).toLocaleString()}`);
        }
      } catch (e) {
        this.log(`Could not read the memory range (${e.message}); downloading anyway`);
      }
      return { battery, range };
    }

    // ---- download. onBatch(hexFrames, stats) must store the batch durably (on the
    // phone) before it resolves; only then is the band told it may free it.
    download(onBatch, onProgress) {
      return new Promise((resolve, reject) => {
        let frames = [], bad = 0, records = 0, batches = 0, first = null, newest = null;
        let last = Date.now(), chain = Promise.resolve(), done = false;
        const t0 = Date.now();
        const stop = (fn) => { if (done) return; done = true; clearInterval(idle); this.onData = null; fn(); };
        const finish = (why) => stop(() => chain.then(() => resolve({ why, records, batches, first, newest }), reject));
        const fail = (e) => stop(() => { this.send(C.ABORT, []).catch(() => {}); reject(e); });
        this.cancel = () => fail(new Error("Cancelled. Anything already saved is kept; the rest stays on the band."));

        this.onData = (f) => {
          last = Date.now();
          const p = parse(f);
          if (!p) { bad++; frames.push(f); return; }
          if (p.type !== T.METADATA) {
            frames.push(f);                      // every non-marker packet goes to the server
            if (p.type !== T.HISTORICAL || SENSOR_ONLY.has(p.seq)) return;
            records++;
            if (p.data.length >= 8) {
              const ts = u32(p.data, 4);
              if (ts > MIN_TS) { newest = Math.max(newest || 0, ts); first = Math.min(first || ts, ts); }
            }
            if (onProgress && records % 20 === 0) onProgress({ records, batches, newest, rate: records / ((Date.now() - t0) / 1000) });
            return;
          }
          if (p.type !== T.METADATA) return;
          if (p.cmd === META.END && p.data.length >= 18) {
            const batch = frames, token = Array.from(p.data.slice(10, 18));
            frames = []; bad = 0;
            chain = chain.then(async () => {
              const st = checkBatch(batch);
              if (!st.ok)
                throw new Error(`Stopped without clearing that batch from the band: ${st.crc ? `${st.crc} damaged packets` : st.unknown || st.undecoded ? `${st.unknown + st.undecoded} packets in a format the decoder doesn't know yet (types ${JSON.stringify(st.types)}, versions ${JSON.stringify(st.versions)})` : "its data didn't decode as heart rate"}. Nothing was lost.`);
              await onBatch(batch.map(hex), st);               // stored on the phone
              await this.send(C.HISTORY_RESULT, [1, ...token]);    // band may now free this batch
              batches++;
              if (onProgress) onProgress({ records, batches, newest, rate: records / ((Date.now() - t0) / 1000) });
            }).catch(fail);
          } else if (p.cmd === META.COMPLETE) {
            finish("complete");
          }
        };
        const idle = setInterval(() => { if (Date.now() - last > QUIET_MS) finish("stopped (band went quiet)"); }, 1000);
        this.step = "asking for history";
        this.send(C.SEND_HISTORY, [0]).catch((e) => fail(describe(e, "asking for history")));
      });
    }
  }

  window.PLMemory = { BandMemory, Reassembler, parse, checkBatch };
})();
