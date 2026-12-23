// Generic "catch up with the server" mechanism.
//
// The UI WebSocket is push-only: events sent while the socket is down (or
// silently not delivering) are lost, which leaves store state stale. Stores
// register a resync function here; the WebSocket provider runs them all after
// a reconnect and when a long-hidden tab becomes visible again.

const resyncers = new Map();
let inFlight = null;
let lastRunAt = 0;

export const MIN_RESYNC_INTERVAL_MS = 10000;
export const DEFAULT_HIDDEN_THRESHOLD_MS = 60000;

// Register (or replace) a named resync function. Returns an unregister fn.
export function registerResync(name, fn) {
  resyncers.set(name, fn);
  return () => {
    if (resyncers.get(name) === fn) resyncers.delete(name);
  };
}

// Run every registered resync. One failing resync never blocks the others.
// Concurrent calls share one run. Unless `force` is set, calls within
// MIN_RESYNC_INTERVAL_MS of the previous run are skipped.
export async function resyncAll({ force = false } = {}) {
  if (inFlight) return inFlight;
  if (!force && Date.now() - lastRunAt < MIN_RESYNC_INTERVAL_MS) return;

  lastRunAt = Date.now();
  inFlight = Promise.allSettled(
    [...resyncers.entries()].map(async ([name, fn]) => {
      try {
        await fn();
      } catch (e) {
        console.warn(`Resync failed for ${name}:`, e);
        throw e;
      }
    })
  ).finally(() => {
    inFlight = null;
  });
  return inFlight;
}

// Resync when the tab becomes visible after being hidden for at least
// `hiddenThresholdMs`, so flipping between tabs does not hit the API. Skipped
// while the socket is not open: the reconnect path already resyncs then.
export function installVisibilityResync({
  isSocketOpen = () => true,
  hiddenThresholdMs = DEFAULT_HIDDEN_THRESHOLD_MS,
} = {}) {
  let hiddenAt = document.hidden ? Date.now() : null;

  const onChange = () => {
    if (document.hidden) {
      hiddenAt = Date.now();
      return;
    }
    const hiddenFor = hiddenAt === null ? 0 : Date.now() - hiddenAt;
    hiddenAt = null;
    if (hiddenFor >= hiddenThresholdMs && isSocketOpen()) {
      resyncAll();
    }
  };

  document.addEventListener('visibilitychange', onChange);
  return () => document.removeEventListener('visibilitychange', onChange);
}

// Test helper: clear module state between tests.
export function _resetResyncForTests() {
  resyncers.clear();
  inFlight = null;
  lastRunAt = 0;
}
