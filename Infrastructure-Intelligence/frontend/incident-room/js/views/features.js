import { api } from "../api.js";
import { h, clear, card, pill, empty } from "../util.js";

const FEATURES = [
  {title:"Infrastructure monitoring",desc:"Inspect persisted service telemetry, metric values and live detector state.",path:"#/monitoring",check:"monitoring",group:"Observe"},
  {title:"Service topology",desc:"Explore discovered services and their dependency relationships.",path:"#/topology",check:"topology",group:"Observe"},
  {title:"ML anomaly detection",desc:"Train and run the backend Isolation Forest against observed telemetry.",path:"#/ml",check:"ml",group:"Detect"},
  {title:"Incident management",desc:"Review active incidents, status, ownership, evidence and collaboration.",path:"#/incidents",check:"incidents",group:"Respond"},
  {title:"Root cause analysis",desc:"Inspect evidence-grounded hypotheses and impact for an incident.",path:"#/incidents",check:"incidents",group:"Respond"},
  {title:"Controlled failure simulation",desc:"Run bounded, catalogued scenarios through the test environment.",path:"#/scenarios",check:"scenarios",group:"Validate"},
  {title:"Real fault injection",desc:"Apply bounded physical faults to allowlisted local Nimbus containers and observe real telemetry, detection and incidents.",path:"#/faults",check:"faults",group:"Validate"},
  {title:"Recovery verification",desc:"Review recovery evidence and verification results from scenario runs.",path:"#/runs",check:"runs",group:"Validate"},
  {title:"Evaluation and performance",desc:"Review measured scenario outcomes, RCA and prioritization metrics.",path:"#/evaluation",check:"evaluation",group:"Measure"},
  {title:"Operational handoff",desc:"Review recent operational activity and handoff summaries.",path:"#/handoff",check:"handoff",group:"Operate"}
];

export default async function view(main) {
  main.append(h("div",{class:"page-heading"},h("div",{},h("div",{class:"eyebrow"},"PLATFORM CAPABILITIES"),h("h1",{},"Features"),h("p",{class:"muted"},"Explore working capabilities exposed by the existing platform. Each entry opens its operational workspace."))));
  const note=h("div",{class:"callout info"},"Capability availability is checked against authenticated platform APIs. A page may still show an empty state when no telemetry, incidents or runs have been recorded.");
  const host=h("div",{class:"feature-groups"});
  main.append(note,host);
  const checks={};
  try {
    const results=await Promise.allSettled([
      api.telemetry({limit:1}), api.topology(), api.mlStatus(), api.list({limit:1}),
      api.scenarios(), api.runs({limit:1}), api.evalSummary(), api.handoff(12), api.faultStatus()
    ]);
    ["monitoring","topology","ml","incidents","scenarios","runs","evaluation","handoff","faults"].forEach((k,i)=>checks[k]=results[i].status==="fulfilled" && (k!=="faults" || results[i].value.enabled));
  } catch {}
  const groups=["Observe","Detect","Respond","Validate","Measure","Operate"];
  for(const group of groups){
    const items=FEATURES.filter(x=>x.group===group);
    if(!items.length) continue;
    const section=h("section",{class:"feature-section"},h("div",{class:"section-head"},h("h2",{},group),h("span",{class:"muted small"},`${items.length} capabilities`)));
    const grid=h("div",{class:"feature-grid"});
    for(const f of items){
      const available=f.check==="incidents" ? checks.incidents : f.check==="runs" ? checks.runs : checks[f.check];
      const status=available===undefined?"Page available":available?"API responding":"API check unavailable";
      grid.append(h("a",{class:"feature-card",href:f.path},
        h("div",{class:"feature-card-top"},h("span",{class:"feature-mark"},f.title.slice(0,1)),pill(available===false?"Check connection":available===true?"Connected":"Open workspace",available===false?"bad":available===true?"ok":"info")),
        h("h3",{},f.title),h("p",{class:"muted"},f.desc),
        h("div",{class:"feature-card-foot"},h("span",{class:"small muted"},status),h("span",{class:"feature-arrow","aria-hidden":"true"},"Open →"))));
    }
    section.append(grid); host.append(section);
  }
}
