import { api } from "../api.js";
import { h, clear, card, empty, pill, fmtTime } from "../util.js";

export default async function view(main) {
  main.append(h("div",{class:"page-heading"},h("div",{},h("div",{class:"eyebrow"},"OBSERVABILITY"),h("h1",{},"Infrastructure monitoring"),h("p",{class:"muted"},"Live view of persisted telemetry and the platform's existing rule-based detector."))));
  const summary=h("div",{class:"tiles"});
  const controls=h("div",{class:"toolbar"});
  const service=h("select",{"aria-label":"Filter service"},h("option",{value:""},"All services"));
  const metric=h("select",{"aria-label":"Filter metric"},h("option",{value:""},"All metrics"));
  const refresh=h("button",{class:"btn primary",type:"button"},"Refresh telemetry");
  const updated=h("span",{class:"muted small"});
  controls.append(h("label",{}, "Service",service),h("label",{},"Metric",metric),refresh,updated);
  const detector=h("div",{class:"grid cols-2"});
  const tableHost=h("div",{});
  main.append(summary,controls,detector,tableHost);
  let all=[];
  const tile=(value,label,sub)=>h("div",{class:"tile"},h("div",{class:"tile-v"},String(value)),h("div",{class:"tile-l"},label),sub?h("div",{class:"muted small"},sub):null);
  async function load(){
    refresh.disabled=true; refresh.textContent="Refreshing…";
    try{
      const [t,d]=await Promise.all([api.telemetry({limit:1000}),api.detectionStatus()]);
      all=t.items||[];
      const services=[...new Set(all.map(x=>x.service_id))].sort();
      const metrics=[...new Set(all.map(x=>x.metric))].sort();
      const oldService=service.value,oldMetric=metric.value;
      service.replaceChildren(h("option",{value:""},"All services"),...services.map(x=>h("option",{value:x},x)));
      metric.replaceChildren(h("option",{value:""},"All metrics"),...metrics.map(x=>h("option",{value:x},x)));
      service.value=services.includes(oldService)?oldService:"";
      metric.value=metrics.includes(oldMetric)?oldMetric:"";
      clear(summary);
      summary.append(tile(all.length,"Samples loaded","Most recent 1,000 persisted observations"),tile(services.length,"Services observed","Distinct service identifiers"),tile(metrics.length,"Metric types","Distinct metric names"),tile(d.active_episode_count??"—","Active detector episodes","Existing live detector"));
      clear(detector);
      detector.append(card("Live anomaly detector",pill(d.enabled?"Enabled":"Disabled",d.enabled?"ok":"bad"),h("p",{class:"muted small"},`Evaluates observed telemetry every ${d.interval_seconds}s. Simulation samples are excluded.`),h("p",{class:"small"},`Series tracked: ${d.series_count} · Active episodes: ${d.active_episode_count}`),h("p",{class:"small muted"},`Last evaluated: ${fmtTime(d.last_evaluated_at)}`)),
        card("Root cause analysis worker",pill(d.rca_enabled?"Enabled":"Disabled",d.rca_enabled?"ok":"bad"),h("p",{class:"muted small"},`Background RCA interval: ${d.rca_interval_seconds}s`),h("p",{class:"small"},`Telemetry policy: ${d.source_policy}`)));
      updated.textContent="Updated "+new Date().toLocaleTimeString();
      draw();
    }catch(e){clear(tableHost);tableHost.append(h("div",{class:"callout bad"},`${e.code||"ERROR"}: ${e.message}`));}
    finally{refresh.disabled=false;refresh.textContent="Refresh telemetry";}
  }
  function draw(){
    clear(tableHost);
    const rows=all.filter(x=>(!service.value||x.service_id===service.value)&&(!metric.value||x.metric===metric.value));
    tableHost.append(card("Observed telemetry",rows.length,rows.length?h("div",{class:"table-wrap"},h("table",{},h("thead",{},h("tr",{},["Service","Metric","Value","Unit","Source","Observed at"].map(x=>h("th",{},x)))),h("tbody",{},rows.slice(0,300).map(x=>h("tr",{},h("td",{},x.service_id),h("td",{},x.metric),h("td",{class:"mono"},String(x.value)),h("td",{},x.unit||"—"),h("td",{},pill(x.source||"unknown",x.source==="simulation"?"simulated":"info")),h("td",{class:"small"},fmtTime(x.observed_at))))))):empty("No persisted telemetry matches these filters. Check the OTEL bridge and service traffic.")));
  }
  service.addEventListener("change",draw); metric.addEventListener("change",draw); refresh.addEventListener("click",load);
  await load();
}
