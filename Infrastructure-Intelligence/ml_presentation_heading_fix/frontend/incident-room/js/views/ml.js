import { api } from "../api.js";
import { h, clear, card, empty, pill, fmtTime } from "../util.js";

const fmtPct = (n,d) => d ? ((n/d)*100).toFixed(1)+"%" : "0.0%";
const validationLabel = status => status === "warning" || status === "diagnostic_only"
  ? "Unsupervised diagnostics" : status === "passed" ? "Independently validated" : status || "Not evaluated";
const stabilityPct = value => {
  const n=Number(value);
  return Number.isFinite(n) ? (n>1?n:n*100).toFixed(1)+"%" : "—";
};
const tile = (value,label,sub,cls="") => h("div",{class:"tile "+cls},h("div",{class:"tile-v"},String(value)),h("div",{class:"tile-l"},label),sub?h("div",{class:"muted small"},sub):null);

export default async function view(main) {
  main.append(h("div",{class:"page-heading"},h("div",{},h("div",{class:"eyebrow"},"MACHINE LEARNING"),h("h1",{},"Anomaly detection"),h("p",{class:"muted"},"Isolation Forest scores persisted, observed infrastructure telemetry. This detector is separate from the platform's rule-based detector and does not identify root causes."))));
  const overview=h("div",{class:"grid cols-3"});
  const activeModelHost=h("section",{class:"ml-active-model"});
  const validationHost=h("section",{class:"ml-validation"});
  const groundTruthHost=h("section",{class:"ml-ground-truth"});
  const controls=h("div",{class:"toolbar"});
  const train=h("button",{class:"btn primary",type:"button"},"Train model");
  const detect=h("button",{class:"btn",type:"button",disabled:true},"Run detection");
  const refresh=h("button",{class:"btn",type:"button"},"Refresh status");
  const service=h("select",{"aria-label":"Filter service"},h("option",{value:""},"All services"));
  const metricFilter=h("select",{"aria-label":"Filter metric"},h("option",{value:""},"All metrics"));
  const anomaliesOnly=h("label",{class:"inline-check"},h("input",{type:"checkbox"}),"Anomalies only");
  const statusLine=h("span",{class:"muted small"});
  controls.append(train,detect,refresh,h("label",{},"Service",service),h("label",{},"Metric",metricFilter),anomaliesOnly,statusLine);
  const metrics=h("div",{class:"tiles"});
  const analytics=h("div",{class:"grid cols-2"});
  const resultHost=h("div",{});
  const detailHost=h("div",{});
  main.append(overview,activeModelHost,validationHost,groundTruthHost,controls,metrics,analytics,resultHost,detailHost);
  let latest=null,all=[];
  const statusCard=(title,content,sub)=>card(title,null,content,h("p",{class:"muted small"},sub||""));
  const contentCard=(title,...content)=>card(title,null,h("div",{},...content));
  async function loadStatus(){
    try{
      const s=await api.mlStatus();
      clear(overview);
      overview.append(statusCard("Model availability",pill(s.available?"scikit-learn available":"Dependency missing",s.available?"ok":"bad"),`${s.library||"scikit-learn"} ${s.version||""}`),
        statusCard("Persisted model",pill(s.model_trained?"Trained":"Not trained",s.model_trained?"ok":"info"),s.trained_at?`Last training ${fmtTime(s.trained_at)}`:"Train the model to create a persisted model artifact."),
        statusCard("Training data readiness",`${s.observed_samples??0} observed samples`,`${s.minimum_samples??10} valid samples minimum · synthetic and simulation data excluded`),
        statusCard("Last model profile",s.training_observations?`${s.training_observations} training observations`:"No saved training profile",`${(s.features||[]).length} features · last inference ${fmtTime(s.last_inference_at)}`));
      detect.disabled=!s.model_trained;
      clear(activeModelHost);
      activeModelHost.append(contentCard("Primary Isolation Forest model",
        h("div",{class:"tiles"},
          tile(s.model_trained?"ACTIVE":"NOT TRAINED","Persisted model status",s.trained_at?`Trained ${fmtTime(s.trained_at)}`:"No persisted training timestamp",s.model_trained?"ok":""),
          tile(String(s.training_observations??0),"Training observations","Used to fit the current persisted model"),
          tile(String(s.series_count??0),"Telemetry series","Service / metric identity groups"),
          tile(validationLabel(s.validation_status),"Evaluation status","Chronological diagnostics; labelled metrics require verified fault/normal labels")),
        h("p",{class:"muted small"},s.training_data_scope||"Training-data provenance is not exposed by the status endpoint."),
        h("p",{class:"muted small"},"This is the currently persisted Isolation Forest model. Run detection to display its latest fresh-telemetry results below.")));
      renderValidation(s);
      await loadGroundTruth();
      statusLine.textContent=`${s.observed_samples??0} observed samples available`;
    }catch(e){clear(overview);overview.append(h("div",{class:"callout bad"},`${e.code||"ERROR"}: ${e.message}`));}
  }
  async function loadGroundTruth(){
    clear(groundTruthHost);
    try{
      const data=await api.mlGroundTruth();
      const latest=data.latest_evaluation;
      const controlsRows=(data.controls||[]).map(c=>h("tr",{},
        h("td",{},c.service_id),h("td",{},`${fmtTime(c.healthy_from)} – ${fmtTime(c.healthy_until)}`),
        h("td",{},c.approved_by||"—"),h("td",{},c.rationale||"—")));
      const faultRows=(data.verified_fault_runs||[]).map(r=>h("tr",{},
        h("td",{},r.target_id),h("td",{},r.mode),h("td",{},`${fmtTime(r.started_at)} – ${fmtTime(r.ended_at)}`),
        h("td",{},pill(r.status,"ok"))));
      const service=h("input",{class:"input",placeholder:"ii-product-service", "aria-label":"Control service ID"});
      const from=h("input",{class:"input",type:"datetime-local","aria-label":"Healthy control start"});
      const until=h("input",{class:"input",type:"datetime-local","aria-label":"Healthy control end"});
      const rationale=h("textarea",{class:"input",rows:"2",placeholder:"Explain how this healthy control interval was independently verified (minimum 20 characters)."});
      const evidence=h("textarea",{class:"input",rows:"3",placeholder:'Evidence JSON, e.g. {"verification_method":"timestamped health probes","health_checks":[{"observed_at":"2026-11-20T10:00:00Z","status":"healthy"},{"observed_at":"2026-11-20T10:10:00Z","status":"healthy"}]}'});
      const approve=h("button",{class:"btn",type:"button"},"Approve healthy control interval");
      const evaluate=h("button",{class:"btn primary",type:"button"},"Run independent evaluation");
      const note=h("p",{class:"muted small"},"Normal labels require a separately approved post-training control interval. Fault labels come only from recovery-verified Fault Lab runs.");
      approve.addEventListener("click",async()=>{
        approve.disabled=true;
        try{
          const ev=JSON.parse(evidence.value||"{}");
          const result=await api.mlApproveControl({
            service_id:service.value.trim(),
            healthy_from:new Date(from.value).toISOString(),
            healthy_until:new Date(until.value).toISOString(),
            rationale:rationale.value,
            evidence:ev
          });
          note.textContent=`Control interval approved: ${result.eligible_observations} observations eligible.`;
          await loadGroundTruth();
        }catch(e){note.textContent=`Approval failed: ${e.message}`;}
        finally{approve.disabled=false;}
      });
      evaluate.addEventListener("click",async()=>{
        evaluate.disabled=true;evaluate.textContent="Evaluating…";
        try{await api.mlEvaluateGroundTruth();await loadGroundTruth();}
        catch(e){note.textContent=`Evaluation unavailable: ${e.message}`;}
        finally{evaluate.disabled=false;evaluate.textContent="Run independent evaluation";}
      });
      const metricTiles=latest&&latest.status==="ready"?[
        tile((latest.metrics.accuracy*100).toFixed(1)+"%","Accuracy"),
        tile((latest.metrics.precision*100).toFixed(1)+"%","Precision"),
        tile((latest.metrics.recall*100).toFixed(1)+"%","Recall"),
        tile((latest.metrics.f1*100).toFixed(1)+"%","F1 Score"),
        tile(latest.metrics.specificity==null?"—":(latest.metrics.specificity*100).toFixed(1)+"%","Specificity"),
        tile(latest.metrics.balanced_accuracy==null?"—":(latest.metrics.balanced_accuracy*100).toFixed(1)+"%","Balanced accuracy"),
        tile(latest.metrics.roc_auc==null?"—":latest.metrics.roc_auc.toFixed(3),"ROC-AUC"),
        tile(latest.metrics.pr_auc==null?"—":latest.metrics.pr_auc.toFixed(3),"PR-AUC")
      ]:[];
      const matrix = (latest && latest.confusion_matrix) || {};
      const confusionRows = [
        ["Normal", matrix.tn ?? 0, matrix.fp ?? 0],
        ["Faulty", matrix.fn ?? 0, matrix.tp ?? 0]
      ];
      const cm = latest && latest.status === "ready"
        ? h("div", {class: "table-wrap"},
            h("table", {},
              h("thead", {},
                h("tr", {}, ["Actual / Predicted", "Normal", "Faulty"].map(
                  label => h("th", {}, label)
                ))
              ),
              h("tbody", {},
                ...confusionRows.map(([label, normal, faulty]) =>
                  h("tr", {}, h("th", {}, label), h("td", {}, String(normal)), h("td", {}, String(faulty)))
                )
              )
            )
          )
        : empty("Confusion matrix appears after sufficient independent labelled samples exist.");
      const modeRows=Object.entries(latest?.per_fault_mode||{}).map(([mode,v])=>h("tr",{},
        h("td",{},mode),h("td",{},String(v.samples)),h("td",{},v.metrics?.f1==null?"Insufficient classes":(v.metrics.f1*100).toFixed(1)+"%"),
        h("td",{},JSON.stringify(v.confusion_matrix||{}))));
      const splitCounts=latest?.provenance?.dataset_splits?.counts||{};
      const splitPanel=latest?.provenance?.dataset_splits?h("div",{class:"callout info"},
        h("strong",{},"Independent dataset split (whole experiment windows)"),
        h("p",{class:"muted small"},"Development 60% · Validation 20% · Final test 20%. Headline metrics use only final-test windows."),
        h("p",{class:"muted small"},Object.entries(splitCounts).map(([name,c])=>`${name}: ${c.faulty_windows} fault runs / ${c.normal_windows} healthy windows (${c.faulty_samples+c.normal_samples} service-minutes)`).join(" · "))):null;
      groundTruthHost.append(contentCard("Ground truth & independent ML evaluation",
        h("div",{class:"callout info"},data.label_policy),
        h("div",{class:"tiles"},
          tile(data.model_version||"No trained model","Model version",data.trained_at?`Trained ${fmtTime(data.trained_at)}`:"Train the model first"),
          tile(String(latest?.sample_count??0),"Service-minute samples",`${latest?.positive_count??0} faulty · ${latest?.negative_count??0} normal`),
          tile(String(latest?.independent_windows?.faulty??0),"Independent fault runs",`${latest?.independent_windows?.normal??0} healthy control windows`),
          tile(String(latest?.unlabelled_predictions??0),"Unlabelled predictions","Not used in metric calculations"),
          tile(latest?.status||"Not evaluated","Evaluation status","Requires 30 final-test service-minute samples per class and 5 independent windows per class")),
        splitPanel,
        h("h3",{},"Approve a verified healthy control interval"),
        h("p",{class:"muted small"},"Use a healthy period after the current model was trained. It must not overlap an approved training baseline or any Fault Lab experiment. Attach at least two successful, timezone-aware health checks spanning the complete control interval; this remains an auditable operator attestation, not an automatic health verdict."),
        h("div",{class:"form-grid"},
          h("label",{},"Service ID",service),h("label",{},"Healthy from",from),
          h("label",{},"Healthy until",until),h("label",{},"Verification rationale",rationale),
          h("label",{class:"span-2"},"Evidence (JSON)",evidence)),
        h("div",{class:"toolbar"},approve,evaluate,note),
        h("h3",{},"Verified Fault Lab runs"),
        faultRows.length?h("div",{class:"table-wrap"},h("table",{},
          h("thead",{},h("tr",{},["Service","Fault mode","Verified interval","Status"].map(x=>h("th",{},x)))),
          h("tbody",{},...faultRows))):empty("No recovery-verified fault runs are available yet."),
        h("h3",{},"Approved healthy control windows"),
        controlsRows.length?h("div",{class:"table-wrap"},h("table",{},
          h("thead",{},h("tr",{},["Service","Control interval","Approved by","Rationale"].map(x=>h("th",{},x)))),
          h("tbody",{},...controlsRows))):empty("No independent healthy control intervals approved yet."),
        h("h3",{},"Performance metrics"),
        metricTiles.length?h("div",{class:"tiles"},...metricTiles):h("div",{class:"callout info"},latest?.status==="insufficient_data"?
          `Insufficient held-out test data. Need at least 30 normal and 30 faulty service-minute samples plus 5 independent windows per class in the final test split. Current: ${latest?.negative_count??0} normal, ${latest?.positive_count??0} faulty.`:
          "Run an evaluation after training, verifying Fault Lab experiments and approving independent healthy controls."),
        cm,
        h("p",{class:"muted small"},latest?.confidence_intervals?`95% cluster-bootstrap intervals available (${latest.bootstrap_replicates||0} replicates).`:latest?.confidence_interval_note||"Confidence intervals require at least five independent fault runs and five independent control windows."),
        h("h3",{},"Results by fault mode"),
        modeRows.length?h("div",{class:"table-wrap"},h("table",{},
          h("thead",{},h("tr",{},["Fault mode","Samples","F1","Confusion matrix"].map(x=>h("th",{},x)))),
          h("tbody",{},...modeRows))):empty("No per-fault-mode breakdown available yet."),
        ...(latest?.limitations||[]).map(x=>h("p",{class:"muted small"},"• "+x))
      ));
    }catch(e){
      groundTruthHost.append(contentCard("Ground truth & independent ML evaluation",
        h("div",{class:"callout warn"},`Evaluation service unavailable: ${e.message}. Ensure database migrations have been applied and the API has been rebuilt.`)));
    }
  }
  function renderValidation(s){
    clear(validationHost);
    const quality=s.data_quality||{};
    const featureStats=quality.feature_statistics||{};
    const rows=Object.entries(featureStats).map(([name,v])=>h("tr",{},
      h("td",{},name),h("td",{},`${v.missing_percent??0}%`),h("td",{},String(v.unique_values??"—")),
      h("td",{},String(v.iqr_outlier_count??"—")),h("td",{},v.constant_or_near_constant?"Yes":"No")));
    const evals=Object.entries(s.evaluations||{});
    const evalRows=evals.map(([series,v])=>h("tr",{},
      h("td",{},v.dimensions?`${v.dimensions.service_id} / ${v.dimensions.metric} · ${v.dimensions.unit||"unit unspecified"} · ${JSON.stringify(v.dimensions.labels||{})} · ${v.dimensions.source||"source unspecified"}`:series),h("td",{},validationLabel(v.status)),
      h("td",{},String(v.training_count??"—")),h("td",{},String(v.evaluation_count??"—")),
      h("td",{},stabilityPct(v.random_seed_stability))));
    const diagnosticRows=evals.map(([,v])=>v).filter(v=>v.status==="diagnostic_only");
    const stabilityValues=diagnosticRows.map(v=>Number(v.random_seed_stability)).filter(Number.isFinite);
    const holdoutRates=diagnosticRows.map(v=>Number(v.test_diagnostics?.flagged_percent ?? v.holdout_flagged_percent)).filter(Number.isFinite);
    const avgStability=stabilityValues.length?stabilityValues.reduce((a,b)=>a+b,0)/stabilityValues.length:null;
    const avgHoldoutRate=holdoutRates.length?holdoutRates.reduce((a,b)=>a+b,0)/holdoutRates.length:null;
    const hp=s.hyperparameters||{};
    const baselineRows=(s.healthy_baseline_provenance||[]).map(b=>h("tr",{},
      h("td",{},`${b.dimensions?.service_id||"—"} / ${b.dimensions?.metric||"—"} · ${b.dimensions?.unit||""} · ${JSON.stringify(b.dimensions?.labels||{})} · ${b.dimensions?.source||""}`),
      h("td",{},`${fmtTime(b.healthy_from)} – ${fmtTime(b.healthy_until)}`),
      h("td",{},b.approved_by||"—"),h("td",{},b.rationale||"—")));
    validationHost.append(contentCard("ML model health & validation",
      h("div",{class:"tiles"},
        tile(validationLabel(s.validation_status),"Evaluation status","Chronological diagnostics; labelled metrics require verified fault/normal labels"),
        tile(String(quality.records_accepted??s.observed_samples??0),"Accepted observations",`${quality.records_rejected??0} rejected · ${quality.duplicate_observations??0} duplicates`),
        tile(String(s.evaluation_observations??0),"Temporal holdout observations",s.evaluation_method||"Not evaluated"),
        tile(String(s.series_count??0),"Dimensional-series models","Stable identity includes service, metric, unit, labels and source"),
        tile(String(quality.series_with_telemetry_gaps??0),"Series with telemetry gaps",`${quality.missing_source_values??0} missing source values · ${quality.invalid_values??0} non-finite values`)),
      h("h3",{},"Unsupervised evaluation indicators"),
      h("div",{class:"tiles"},
        tile(String(diagnosticRows.length),"Series evaluated","Chronological holdout diagnostics"),
        tile(avgStability==null?"—":stabilityPct(avgStability),"Mean seed agreement","Agreement across random seeds; not predictive accuracy"),
        tile(avgHoldoutRate==null?"—":avgHoldoutRate.toFixed(2)+"%","Mean holdout flagged","Share of holdout observations flagged as unusual; not a false-positive rate")),
      h("h3",{},"Data quality by feature"),
      rows.length?h("div",{class:"table-wrap"},h("table",{},
        h("thead",{},h("tr",{},["Feature","Missing","Unique values","IQR outliers","Constant?"].map(x=>h("th",{},x)))),
        h("tbody",{},...rows))):empty("No feature quality profile available yet."),
      h("p",{class:"muted small"},`${quality.imputation_policy||"Imputation policy unavailable"} ${quality.duplicate_policy||""}`),
      h("div",{class:"callout info"},h("strong",{},"Training-data scope"),h("p",{class:"small"},s.training_data_scope||"No trained model baseline provenance is recorded. Unapproved telemetry is not assumed healthy.")),
      h("h3",{},"Approved healthy-baseline provenance"),
      baselineRows.length?h("div",{class:"table-wrap"},h("table",{},
        h("thead",{},h("tr",{},["Dimensional series","Approved window","Approved by","Rationale"].map(x=>h("th",{},x)))),
        h("tbody",{},...baselineRows))):empty("No approved healthy baseline is recorded in the current model metadata. An administrator must approve a verified telemetry window before training."),
      s.validation_summary?h("p",{class:"muted small"},`${s.validation_summary.series_evaluated??0} series received chronological unsupervised diagnostics · ${s.validation_summary.series_not_evaluated??0} series could not be evaluated`):null,
      h("h3",{},"Persisted model configuration"),
      h("p",{class:"small mono"},`n_estimators=${hp.n_estimators??"—"} · max_samples=${hp.max_samples??"—"} · contamination=${hp.contamination??"—"} · max_features=${hp.max_features??"—"} · bootstrap=${hp.bootstrap??"—"} · random_state=${hp.random_state??"—"}`),
      h("h3",{},"Chronological evaluation by series"),
      evalRows.length?h("div",{class:"table-wrap"},h("table",{},
        h("thead",{},h("tr",{},["Dimensional series","Status","Train","Holdout","Seed agreement"].map(x=>h("th",{},x)))),
        h("tbody",{},...evalRows))):empty("Not evaluated yet. Train the model to generate a chronological holdout report."),
      ...(s.limitations||[]).map(x=>h("p",{class:"muted small"},"• "+x))
    ));
  }
  function draw(){
    clear(metrics); clear(analytics); clear(resultHost);
    if(!latest){metrics.append(empty("No Isolation Forest analysis has been run in this session. Train and analyze observed telemetry to see results."));return;}
    const n=latest.observations_analyzed||0,a=latest.anomaly_count||0,norm=latest.normal_count||0;
    const skipped=Object.values(latest.skipped_observations||{}).reduce((sum,v)=>sum+Number(v||0),0);
    metrics.append(tile(n,"Fresh observations scored","Only telemetry newer than model training"),tile(a,"Anomalies detected",fmtPct(a,n),a?"bad":"ok"),tile(norm,"Normal observations",fmtPct(norm,n),"ok"),tile(skipped,"Observations skipped",Object.entries(latest.skipped_observations||{}).map(([k,v])=>`${k}: ${v}`).join(" · ")||"None"),tile(latest.model_version||"—","Model version",latest.trained_at?`Trained ${fmtTime(latest.trained_at)}`:"Persisted model"),tile(latest.status==="ok"?"Ready":"Data unavailable","Analysis status",latest.evaluation_note||""));
    const normalPct=n?norm/n*100:0;
    const services=[...new Set(all.map(x=>x.service_id))].sort(); const prev=service.value;
    const metricsAvailable=[...new Set(all.map(x=>x.metric))].sort(); const oldMetric=metricFilter.value;
    service.replaceChildren(h("option",{value:""},"All services"),...services.map(x=>h("option",{value:x},x)));
    service.value=services.includes(prev)?prev:"";
    metricFilter.replaceChildren(h("option",{value:""},"All metrics"),...metricsAvailable.map(x=>h("option",{value:x},x)));
    metricFilter.value=metricsAvailable.includes(oldMetric)?oldMetric:"";
    analytics.append(card("Classification split",null,h("div",{class:"analytics-bars"},
      h("div",{class:"analytics-row"},h("span",{},"Normal"),h("strong",{},fmtPct(norm,n))),
      h("meter",{min:0,max:100,value:normalPct}),h("div",{class:"analytics-row"},h("span",{},"Anomaly"),h("strong",{},fmtPct(a,n))),
      h("meter",{min:0,max:100,value:n? a/n*100:0}))),
      card("Anomaly score distribution",null,h("div",{class:"score-distribution"},histogram(all.map(x=>Number(x.anomaly_score)||0)))),
      card("Recent metric trend",null,metricTrend(all,service.value,metricFilter.value)),
      card("Anomaly timeline",null,anomalyTimeline(all)),
      card("Feature drift indicator",null,latest.drift?h("div",{},
        pill(latest.drift.status,latest.drift.status==="warning"?"warn":"info"),
        ...(latest.drift.warnings||[]).map(x=>h("p",{class:"small"},x)),
        h("p",{class:"muted small"},latest.drift.note||"")):empty("Drift check is not available.")));
    drawRows();
  }
  function metricTrend(rows, serviceId, metricName){
    let candidates=rows.filter(x=>(!serviceId||x.service_id===serviceId)&&(!metricName||x.metric===metricName));
    if(!candidates.length)return empty("No metric series is available for this selection.");
    const key=candidates[0].service_id+"|"+candidates[0].metric;
    candidates=rows.filter(x=>x.service_id+"|"+x.metric===key).sort((a,b)=>new Date(a.observed_at)-new Date(b.observed_at)).slice(-16);
    const vals=candidates.map(x=>Number(x.value)).filter(Number.isFinite);
    if(!vals.length)return empty("No numeric observations in this metric series.");
    const min=Math.min(...vals),max=Math.max(...vals),range=(max-min)||1;
    return h("div",{class:"trend-list"},h("p",{class:"muted small"},`${key.replace("|"," · ")} · latest ${candidates.length} points`),
      ...candidates.map(x=>h("div",{class:"trend-row"},h("span",{class:"small muted"},fmtTime(x.observed_at)),h("meter",{min,max:max===min?min+1:max,value:Number(x.value)}),h("strong",{class:"small mono"},String(x.value)))));
  }
  function anomalyTimeline(rows){
    if(!rows.length)return empty("No scored observations.");
    const sorted=[...rows].sort((a,b)=>new Date(a.observed_at)-new Date(b.observed_at));
    const first=new Date(sorted[0].observed_at).getTime(),last=new Date(sorted[sorted.length-1].observed_at).getTime();
    const span=Math.max(1,last-first),buckets=Array.from({length:6},()=>({normal:0,anomaly:0}));
    for(const r of sorted){const i=Math.min(5,Math.floor((new Date(r.observed_at).getTime()-first)/span*6));buckets[i][r.classification==="Anomaly"?"anomaly":"normal"]++;}
    const peak=Math.max(1,...buckets.map(b=>b.anomaly));
    return h("div",{class:"timeline-bars"},...buckets.map((b,i)=>h("div",{class:"timeline-bin"},
      h("div",{class:"analytics-row"},h("span",{class:"small muted"},"Window "+(i+1)),h("strong",{class:"small"},`${b.anomaly} flagged`)),
      h("meter",{min:0,max:peak,value:b.anomaly}),h("span",{class:"small muted"},`${b.normal} normal`))));
  }
  function histogram(scores){
    if(!scores.length)return empty("No score data.");
    const max=Math.max(...scores),min=Math.min(...scores),bins=8,width=(max-min)||1,counts=Array(bins).fill(0);
    for(const s of scores) counts[Math.min(bins-1,Math.floor((s-min)/width*bins))]++;
    const top=Math.max(1,...counts);
    return h("div",{class:"histogram"},...counts.map((c,i)=>h("div",{class:"hist-bin"},h("meter",{min:0,max:top,value:c}),h("span",{class:"small muted"},String(c)))));
  }
  function drawRows(){
    clear(resultHost);
    const rows=all.filter(x=>(!service.value||x.service_id===service.value)&&(!metricFilter.value||x.metric===metricFilter.value)&&(!anomaliesOnly.querySelector("input").checked||x.classification==="Anomaly"));
    const tbody=h("tbody",{});
    for(const r of rows.slice(0,500)){
      const tr=h("tr",{class:"clickable",tabindex:"0",role:"button","aria-label":`Inspect ${r.classification} observation for ${r.service_id}`,onclick:()=>inspect(r),onkeydown:e=>{if(e.key==="Enter"||e.key===" "){e.preventDefault();inspect(r);}}});
      tr.append(h("td",{},pill(r.classification,r.classification==="Anomaly"?"bad":"ok")),h("td",{},r.service_id),h("td",{},r.metric),h("td",{class:"mono"},String(r.value)+" "+(r.unit||"")),h("td",{class:"mono"},String(r.anomaly_score)),h("td",{class:"small"},fmtTime(r.observed_at)));
      tbody.append(tr);
    }
    resultHost.append(card("Scored observations",`${rows.length} shown`,rows.length?h("div",{class:"table-wrap"},h("table",{},h("thead",{},h("tr",{},["Prediction","Service","Metric","Observed value","Anomaly score","Timestamp"].map(x=>h("th",{},x)))),tbody)):empty("No observations match the current filters.")));
  }
  function inspect(r){
    clear(detailHost);
    detailHost.append(contentCard("Observation investigation",pill(r.classification,r.classification==="Anomaly"?"bad":"ok"),
      h("dl",{class:"kv"},h("dt",{},"Service"),h("dd",{},r.service_id),h("dt",{},"Metric"),h("dd",{},r.metric),h("dt",{},"Timestamp"),h("dd",{},fmtTime(r.observed_at)),h("dt",{},"Observed value"),h("dd",{},`${r.value} ${r.unit||""}`),h("dt",{},"Anomaly score"),h("dd",{},String(r.anomaly_score)),h("dt",{},"Prediction"),h("dd",{},r.classification),h("dt",{},"Source"),h("dd",{},r.source||"unknown")),
      h("p",{class:"muted small"},"The score ranks how unusual this observation is relative to the fitted dataset. Isolation Forest does not provide causal explanations; use Incident Room RCA for evidence-based investigation.")));
    detailHost.scrollIntoView({behavior:"smooth",block:"nearest"});
  }
  async function runTraining(){
    train.disabled=true;train.textContent="Training…";statusLine.textContent="Fitting Isolation Forest to observed telemetry";
    try{
      const result=await api.mlTrain();
      if(result.status!=="trained"){
        clear(metrics);metrics.append(h("div",{class:"callout info"},result.message||"Insufficient observed telemetry to train."));
        statusLine.textContent="Training not completed";
      }else{
        statusLine.textContent=`Model trained on ${result.training_observations} observations`;
        clear(resultHost);resultHost.append(h("div",{class:"callout info"},"Model training completed and the estimator was persisted. Run detection to score the current observed telemetry."));
      }
      await loadStatus();
    }catch(e){statusLine.textContent="Training failed";resultHost.append(h("div",{class:"callout bad"},`${e.code||"ERROR"}: ${e.message}`));}
    finally{train.disabled=false;train.textContent="Train model";}
  }
  async function runDetection(){
    detect.disabled=true;detect.textContent="Scoring…";statusLine.textContent="Running inference with persisted model";
    try{
      latest=await api.mlDetect();
      if(latest.status!=="ok"){
        clear(metrics);clear(analytics);clear(resultHost);
        metrics.append(h("div",{class:"callout info"},latest.message||"Detection is not available."));
        all=[];
      }else{
        all=latest.results||[];
        draw();
      }
      await loadStatus();
    }catch(e){statusLine.textContent="Detection failed";resultHost.append(h("div",{class:"callout bad"},`${e.code||"ERROR"}: ${e.message}`));}
    finally{detect.disabled=false;detect.textContent="Run detection";}
  }
  train.addEventListener("click",runTraining);detect.addEventListener("click",runDetection);refresh.addEventListener("click",loadStatus);service.addEventListener("change",draw);metricFilter.addEventListener("change",draw);anomaliesOnly.querySelector("input").addEventListener("change",drawRows);
  await loadStatus();
  resultHost.append(empty("No analysis results loaded. Select “Train model & run detection” to analyze current persisted telemetry."));
}
