// Durable upload queue in IndexedDB: readings survive page reloads and dropped
// connections, and are deleted only after the server confirms it stored them.
(function () {
  const DB_NAME = "pulselite", STORE = "readings";
  let dbp = null;

  function open() {
    if (!dbp) {
      dbp = new Promise((resolve, reject) => {
        const req = indexedDB.open(DB_NAME, 1);
        req.onupgradeneeded = () => req.result.createObjectStore(STORE, { keyPath: "k", autoIncrement: true });
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => reject(req.error);
      });
    }
    return dbp;
  }

  function tx(mode, fn) {
    return open().then((db) => new Promise((resolve, reject) => {
      const t = db.transaction(STORE, mode);
      const out = fn(t.objectStore(STORE));
      t.oncomplete = () => resolve(out && out.result !== undefined ? out.result : out);
      t.onerror = () => reject(t.error);
    }));
  }

  const Queue = {
    add(item) { return tx("readwrite", (s) => s.add(item)); },
    count() { return tx("readonly", (s) => s.count()); },
    oldest(limit) {
      return open().then((db) => new Promise((resolve, reject) => {
        const items = [];
        const req = db.transaction(STORE, "readonly").objectStore(STORE).openCursor();
        req.onsuccess = () => {
          const c = req.result;
          if (c && items.length < limit) { items.push(c.value); c.continue(); } else resolve(items);
        };
        req.onerror = () => reject(req.error);
      }));
    },
    remove(keys) { return tx("readwrite", (s) => keys.forEach((k) => s.delete(k))); },
  };

  window.PLQueue = Queue;
})();
