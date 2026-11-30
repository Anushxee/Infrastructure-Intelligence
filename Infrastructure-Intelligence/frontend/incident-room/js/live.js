// WebSocket client with automatic reconnect + catch-up + integrity checks. The server sends committed events in sequence order from PostgreSQL.
// The client owns a cursor (highest sequence applied) and reconnects with ?after_sequence=<cursor>, so after ANY outage it receives exactly the missing events.
// It also verifies the stream itself: a repeated sequence is dropped (duplicate), a skipped sequence forces a reconnect from the cursor (gap), and a cursor the
// server says is ahead of it (4409) triggers onResync() to reload full state. Counters are exposed for diagnostics and tests.
import { getToken } from "./api.js";

export function connectLive({ path, getCursor, onEvent, onMessage, onState, onResync }) {
  let ws = null, stopped = false, delay = 500, timer = null;
  let cursor = getCursor ? Number(getCursor()) || 0 : 0;
  const stats = { duplicates: 0, gaps: 0, applied: 0, reconnects: 0, resyncs: 0, lastClose: 0 };
  const url = () => (location.protocol === "https:" ? "wss://" : "ws://") + location.host + path + (getCursor ? "?after_sequence=" + encodeURIComponent(cursor) : "");
  function open() {
    if (stopped) return;
    onState && onState("connecting");
    try { ws = new WebSocket(url()); } catch (e) { return retry(); }
    const mine = ws;
    ws.onopen = () => mine.send(JSON.stringify({ type: "auth", token: getToken() }));
    ws.onmessage = (m) => {
      let d; try { d = JSON.parse(m.data); } catch (e) { return; }
      if (d.type === "hello") { delay = 500; stats.reconnects++; onState && onState("live", d); }
      else if (d.type === "event") {
        const seq = d.event.sequence;
        if (getCursor) {
          if (seq <= cursor) { stats.duplicates++; return; }                       // already applied: never apply twice
          if (seq > cursor + 1) { stats.gaps++; try { mine.close(); } catch (e) { /* reconnect resends from cursor */ } return; }
          cursor = seq; stats.applied++;
        }
        onEvent && onEvent(d.event);
      } else onMessage && onMessage(d);
    };
    ws.onclose = async (e) => {
      if (ws === mine) ws = null;
      stats.lastClose = e.code;
      if (stopped) return;
      if (e.code === 4409 && onResync) { stats.resyncs++; try { cursor = Number(await onResync()) || 0; } catch (x) { /* retry below */ } return retry(); }
      if (e.code === 4401 || e.code === 4403 || e.code === 4404) { onState && onState("denied"); return; }
      onState && onState("reconnecting"); retry();
    };
    ws.onerror = () => { /* onclose follows */ };
  }
  function retry() { clearTimeout(timer); timer = setTimeout(open, delay); delay = Math.min(delay * 2, 5000); }
  open();
  return {
    close() { stopped = true; clearTimeout(timer); if (ws) try { ws.close(); } catch (e) { /* ignore */ } },
    get open() { return !!ws && ws.readyState === 1; },
    get cursor() { return cursor; }, stats,
    advance(seq) { if (seq > cursor) cursor = seq; },                              // state loaded over REST already includes events up to seq
  };
}
