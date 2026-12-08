// Durable upload queues in IndexedDB: data survives page reloads and dropped
// connections, and is deleted only after the server confirms it stored it.
//   PLQueue                   live/bedside readings
//   PLQueue.store("history")  band-memory batches already cleared from the band
(function () {
  // "pulselite" is the app's original name; kept so data already queued on phones isn't orphaned.
  const DB_NAME = "pulselite", STORES = ["readings", "history"];
  let dbp = null;

  function open() {
    if (!dbp) {
      dbp = new Promise((resolve, reject) => {
        const req = indexedDB.open(DB_NAME, 2);
        req.onupgradeneeded = () => {
          for (const name of STORES)
            if (!req.result.objectStoreNames.contains(name)) req.result.createObjectStore(name, { keyPath: "k", autoIncrement: true });
        };
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => reject(req.error);
        req.onblocked = () => reject(new Error("Close other IndieBionics tabs and reload (storage upgrade blocked)."));
      });
    }
    return dbp;
  }

  function store(name) {
    const tx = (mode, fn) => open().then((db) => new Promise((resolve, reject) => {
      const t = db.transaction(name, mode);
      const out = fn(t.objectStore(name));
      t.oncomplete = () => resolve(out && out.result !== undefined ? out.result : out);
      t.onerror = () => reject(t.error);
      t.onabort = () => reject(t.error || new Error("storage write aborted"));
    }));
    return {
      add(item) { return tx("readwrite", (s) => s.add(item)); },
      count() { return tx("readonly", (s) => s.count()); },
      oldest(limit) {
        return open().then((db) => new Promise((resolve, reject) => {
          const items = [];
          const req = db.transaction(name, "readonly").objectStore(name).openCursor();
          req.onsuccess = () => {
            const c = req.result;
            if (c && items.length < limit) { items.push(c.value); c.continue(); } else resolve(items);
          };
          req.onerror = () => reject(req.error);
        }));
      },
      remove(keys) { return tx("readwrite", (s) => keys.forEach((k) => s.delete(k))); },
    };
  }

  window.PLQueue = Object.assign(store("readings"), { store });
})();
