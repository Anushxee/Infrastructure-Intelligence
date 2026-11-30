// Dependency graph (SVG, no library). Consumers sit above the services they depend on; arrows point from a service to what it depends on
// (edge_id "A->B:port" means A depends on B). Built ONLY from backend data handed in by the Incident Room.
const NS = "http://www.w3.org/2000/svg";
const el = (tag, attrs = {}, text) => {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, String(v));
  if (text !== undefined) e.textContent = text;
  return e;
};

export function layout(nodes, edges) {
  const ids = nodes.map((n) => n.id);
  const layer = Object.fromEntries(ids.map((i) => [i, 0]));
  for (let pass = 0; pass < ids.length; pass++) {            // longest-path layering; bounded passes keep cycles from looping
    let changed = false;
    for (const e of edges) {
      if (e.source !== e.target && layer[e.target] < layer[e.source] + 1 && layer[e.source] < ids.length) { layer[e.target] = layer[e.source] + 1; changed = true; }
    }
    if (!changed) break;
  }
  const rows = {};
  for (const n of [...nodes].sort((a, b) => a.id.localeCompare(b.id))) (rows[layer[n.id]] ||= []).push(n);
  const W = 170, H = 52, GX = 28, GY = 62;
  const widest = Math.max(1, ...Object.values(rows).map((r) => r.length));
  const width = widest * W + (widest + 1) * GX;
  const pos = {};
  Object.keys(rows).map(Number).sort((a, b) => a - b).forEach((l) => {
    const r = rows[l], rowW = r.length * W + (r.length - 1) * GX, x0 = (width - rowW) / 2;
    r.forEach((n, i) => { pos[n.id] = { x: x0 + i * (W + GX), y: GY / 2 + l * (H + GY), w: W, h: H }; });
  });
  const height = (Object.keys(rows).length) * (H + GY) - GY / 2 + 16;
  return { pos, width, height };
}

export function render(container, nodes, edges) {
  while (container.firstChild) container.removeChild(container.firstChild);
  if (!nodes.length) return false;
  const { pos, width, height } = layout(nodes, edges);
  const svg = el("svg", { id: "graph-svg", viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": `Dependency graph: ${nodes.length} services, ${edges.length} dependencies` });
  const defs = el("defs");
  const m = el("marker", { id: "arrow", viewBox: "0 0 10 10", refX: 9, refY: 5, markerWidth: 7, markerHeight: 7, orient: "auto-start-reverse" });
  m.append(el("path", { d: "M0,0 L10,5 L0,10 z" })); defs.append(m); svg.append(defs);
  for (const e of edges) {
    const a = pos[e.source], b = pos[e.target];
    if (!a || !b) continue;
    const down = b.y >= a.y;
    const x1 = a.x + a.w / 2, y1 = down ? a.y + a.h : a.y, x2 = b.x + b.w / 2, y2 = down ? b.y : b.y + b.h;
    const my = (y1 + y2) / 2;
    const path = el("path", { class: "edge " + (e.status || "ACTIVE"), d: `M${x1},${y1} C${x1},${my} ${x2},${my} ${x2},${y2}`, "marker-end": "url(#arrow)" });
    path.append(el("title", {}, `${e.source} depends on ${e.target}${e.port ? ":" + e.port : ""} (${e.status || "ACTIVE"})`));
    svg.append(path);
  }
  for (const n of nodes) {
    const p = pos[n.id];
    const g = el("g", { class: "node " + (n.role || ""), transform: `translate(${p.x},${p.y})` });
    g.append(el("title", {}, `${n.id}${n.role ? " - " + n.role : ""}`));
    g.append(el("rect", { width: p.w, height: p.h, rx: 9 }));
    g.append(el("text", { x: p.w / 2, y: 22, "text-anchor": "middle" }, n.id.length > 24 ? n.id.slice(0, 23) + "…" : n.id));
    if (n.sub) g.append(el("text", { class: "sub", x: p.w / 2, y: 39, "text-anchor": "middle" }, n.sub));
    svg.append(g);
  }
  container.append(svg);
  return true;
}
