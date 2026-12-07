"use strict";

(() => {
  const frame = byId("workspace-main");
  const inspector = byId("workspace-inspector");
  const page = byId("workspace-page");
  const overview = byId("inspector-overview");
  const viewport = byId("inspector-scroll");
  const tabBar = byId("inspector-tabs");
  const loading = byId("inspector-loading");
  const resizeHandle = byId("inspector-resize");
  const modules = {
    "query.overview": "agent", "run.step": "agent", "query.plan": "agent", "query.metric": "agent",
    "query.sql": "agent", "query.result": "agent", "query.lineage": "agent",
    "asset.overview": "assets", "asset.table": "assets", "asset.column": "assets", "lineage.graph": "assets",
    "quality.overview": "quality", "quality.check": "quality", "quality.sample": "quality",
    "scheduler.overview": "scheduler", "scheduler.workflow": "scheduler", "scheduler.instance": "scheduler",
    "scheduler.log": "scheduler",
  };
  const captions = {
    "query.overview":"Agent 助手", "run.step":"步骤回执", "query.plan":"QueryPlan", "query.metric":"指标口径",
    "query.sql":"SQL", "query.result":"查询结果", "query.lineage":"查询血缘",
    "asset.overview":"数据资产", "asset.table":"表详情", "asset.column":"字段详情", "lineage.graph":"数据血缘",
    "quality.overview":"数据质量", "quality.check":"检查记录", "quality.sample":"异常样本",
    "scheduler.overview":"任务调度", "scheduler.workflow":"工作流 DAG", "scheduler.instance":"实例详情",
    "scheduler.log":"任务日志",
  };
  const defaults = {agent:"query.overview", assets:"asset.overview", quality:"quality.overview", scheduler:"scheduler.overview"};
  const id = /^[a-f0-9]{32}$/;
  const numeric = /^[1-9][0-9]{0,18}$/;
  const table = /^(?:ods|dim|dwd|dws|ads|spark_ads)[._][a-z_0-9]+$/i;
  const narrow = matchMedia("(max-width: 1000px)");
  const historyStack = [];
  let current = null;
  let activeRun = null;
  let revision = 0;
  let manual = false;
  let rendered = null;

  const api = {open, refresh, updateStep, newRun, lineageGraph,
    focusConversation() { if (narrow.matches) close(false); }, get selectedStep() { return current?.step; }};
  window.xiaoxiExecution = api;

  function valid(resource) {
    const {type, id: value, run, step} = resource || {};
    if (!Object.hasOwn(modules, type) || (run && !id.test(run)) || (step && !id.test(step))) return false;
    if (type === "quality.overview") return !value || table.test(value);
    if (type.endsWith(".overview")) return !value;
    if (["asset.table","lineage.graph"].includes(type)) return table.test(value);
    if (type === "asset.column") {
      const [asset, field, extra] = String(value).split(":");
      return table.test(asset) && /^[a-z_][a-z_0-9]*$/i.test(field ?? "") && !extra;
    }
    if (type === "scheduler.log") {
      const [instance, task, extra] = String(value).split(":");
      return numeric.test(instance) && numeric.test(task ?? "") && !extra;
    }
    if (type.startsWith("scheduler.")) return numeric.test(value);
    return id.test(value);
  }

  function fromLocation(url) {
    const p = url.searchParams;
    if (p.has("detail_type")) {
      const saved = {type:p.get("detail_type"), id:p.get("detail_id"), tab:p.get("detail_tab"),
        run:p.get("detail_run"), step:p.get("detail_step")};
      if (valid(saved)) return saved;
    }
    const [,section,asset] = url.pathname.split("/").filter(Boolean);
    let value = {type: defaults[section] || (p.has("run_id") ? defaults.agent : defaults.assets)};
    if (section === "assets" && asset) {
      const field = p.get("field");
      value = field ? {type:"asset.column",id:decodeURIComponent(asset) + ":" + field,tab:"fields"}
        : {type:"asset.table",id:decodeURIComponent(asset),tab:p.get("tab") || "fields"};
    } else if (section === "quality") {
      value = p.has("check_id") ? {type:"quality.check",id:p.get("check_id"),tab:"rules"} : {...value,id:p.get("table")};
    } else if (section === "scheduler") {
      if (p.has("instance")) value = p.has("task") ?
        {type:"scheduler.log",id:p.get("instance") + ":" + p.get("task"),tab:"log"} :
        {type:"scheduler.instance",id:p.get("instance"),tab:"tasks"};
      else if (p.has("workflow")) value = {type:"scheduler.workflow",id:p.get("workflow"),tab:"dag"};
    }
    return valid(value) ? value : {type:defaults[section] || defaults.agent};
  }

  function save() {
    const url = new URL(location.href);
    url.pathname = "/workspace/agent";
    for (const name of ["detail_type","detail_id","detail_tab","detail_run","detail_step","detail_closed"]) url.searchParams.delete(name);
    if (current) {
      for (const key of ["type","id","tab","run","step"]) {
        if (current[key]) url.searchParams.set("detail_" + key, current[key]);
      }
    }
    if (inspector.hidden) url.searchParams.set("detail_closed","1");
    history.replaceState(history.state,"",url);
  }

  function selectNav(section) {
    for (const nav of byId("workspace-nav").querySelectorAll("a")) {
      if (nav.dataset.section === section) nav.setAttribute("aria-current","page");
      else nav.removeAttribute("aria-current");
    }
    for (const button of document.querySelectorAll(".timeline-step-title")) {
      button.setAttribute("aria-pressed", String(button.closest("[data-step-id]").dataset.stepId === current?.step));
    }
  }

  function open(resource, {remember = true, automatic = false, persist = true, scroll = 0} = {}) {
    if (!valid(resource)) return;
    if (!automatic) manual = true;
    const selection = {...resource};
    if (!selection.run && (selection.type.startsWith("query.") || selection.type === "run.step") && selection.type !== "query.overview") {
      selection.run = activeRun?.run_id || new URLSearchParams(location.search).get("run_id");
    }
    const same = current && ["type","id","tab","run","step","date"].every((key) => (current[key] ?? null) === (selection[key] ?? null));
    if (remember && current && !same) historyStack.push({resource:current, scroll:viewport.scrollTop});
    if (!same) current = selection;
    inspector.hidden = false;
    frame.dataset.drawer = String(!automatic || selection.type !== "query.overview");
    byId("show-inspector").hidden = !narrow.matches || frame.dataset.drawer === "true";
    frame.classList.remove("inspector-closed");
    byId("inspector-back").disabled = !historyStack.length;
    if (persist) save();
    selectNav(modules[current.type]);
    if (!same) render(scroll);
    updateResizeHandle();
    if (narrow.matches && frame.dataset.drawer === "true" && !automatic) inspector.focus({preventScroll:true});
  }

  function setHidden() {
    inspector.hidden = true;
    frame.classList.add("inspector-closed");
    byId("show-inspector").hidden = false;
  }

  function close(restoreFocus = true) {
    manual = true;
    if (inspector.classList.contains("inspector-full")) byId("inspector-expand").click();
    setHidden();
    frame.dataset.drawer = "false";
    save();
    if (restoreFocus) byId("show-inspector").focus({preventScroll:true});
  }

  const widthKey = "xiaoxi-inspector-width";
  const layoutNumber = (name) => parseFloat(getComputedStyle(frame).getPropertyValue(name));
  const minimum = () => layoutNumber("--detail-min");
  const maximum = () => Math.max(minimum(), Math.min(layoutNumber("--detail-max"),
    frame.clientWidth - layoutNumber("--rail-width") - layoutNumber("--conversation-min") - 2 * layoutNumber("--workspace-gap")));
  const currentWidth = () => Math.round(inspector.getBoundingClientRect().width);

  function updateResizeHandle() {
    if (narrow.matches || inspector.hidden || inspector.classList.contains("inspector-full")) return;
    const width = currentWidth();
    resizeHandle.setAttribute("aria-valuemin", String(minimum()));
    resizeHandle.setAttribute("aria-valuemax", String(maximum()));
    resizeHandle.setAttribute("aria-valuenow", String(width));
    resizeHandle.setAttribute("aria-valuetext", width + " 像素");
  }

  function setWidth(width) {
    frame.style.setProperty("--detail-width", Math.round(width) + "px");
    updateResizeHandle();
  }

  function rememberWidth() {
    try { localStorage.setItem(widthKey, String(currentWidth())); }
    catch { /* The current view can still resize when storage is unavailable. */ }
  }

  try {
    const saved = Number(localStorage.getItem(widthKey));
    if (saved >= minimum() && saved <= layoutNumber("--detail-max")) setWidth(saved);
  } catch { /* Use the CSS default. */ }

  let drag = null;
  resizeHandle.addEventListener("pointerdown", (event) => {
    if (!event.isPrimary || event.button !== 0) return;
    drag = {pointer:event.pointerId, start:event.clientX, width:currentWidth()};
    resizeHandle.setPointerCapture(event.pointerId);
    resizeHandle.dataset.dragging = "true";
    resizeHandle.focus({preventScroll:true});
    event.preventDefault();
  });
  resizeHandle.addEventListener("pointermove", (event) => {
    if (drag?.pointer === event.pointerId) {
      setWidth(Math.max(minimum(), Math.min(maximum(), drag.width + drag.start - event.clientX)));
    }
  });
  resizeHandle.addEventListener("lostpointercapture", () => {
    if (!drag) return;
    drag = null;
    delete resizeHandle.dataset.dragging;
    rememberWidth();
  });
  resizeHandle.addEventListener("keydown", (event) => {
    const distance = event.shiftKey ? 32 : 12;
    const widths = {ArrowLeft: currentWidth() + distance, ArrowRight: currentWidth() - distance, Home: minimum(), End: maximum()};
    if (!Object.hasOwn(widths,event.key)) return;
    event.preventDefault();
    setWidth(Math.max(minimum(), Math.min(maximum(), widths[event.key])));
    rememberWidth();
  });

  addEventListener("resize", updateResizeHandle);
  narrow.addEventListener("change", () => {
    byId("show-inspector").hidden = !inspector.hidden && (!narrow.matches || frame.dataset.drawer === "true");
  });

  byId("inspector-hide").onclick = () => close();
  byId("show-inspector").onclick = () => open(current || {type:"query.overview"}, {remember:false});
  byId("inspector-expand").onclick = () => {
    const full = inspector.classList.toggle("inspector-full");
    byId("inspector-expand").setAttribute("aria-pressed", String(full));
    byId("inspector-expand").textContent = full ? "退出全屏" : "全屏";
    updateResizeHandle();
  };
  byId("inspector-back").onclick = () => {
    const prior = historyStack.pop();
    if (prior) open(prior.resource,{remember:false,scroll:prior.scroll});
  };
  document.addEventListener("keydown",(event)=>{
    if (event.key !== "Escape" || inspector.hidden) return;
    if (inspector.classList.contains("inspector-full")) byId("inspector-expand").click();
    else if (narrow.matches && frame.dataset.drawer === "true") close();
  });

  document.addEventListener("click",(event)=>{
    const anchor = event.target.closest("a[href]");
    if (!anchor || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const url = new URL(anchor.href);
    if (url.origin !== location.origin) return;
    const run = url.searchParams.get("run_id");
    if (run && run !== activeRun?.run_id) {
      event.preventDefault();
      const params = new URLSearchParams({run_id:run});
      if (window.xiaoxiWorkspace.context) params.set("table", window.xiaoxiWorkspace.context);
      history.replaceState(history.state,"","/workspace/agent?" + params);
      newRun();
      watch(run);
      return;
    }
    if (!url.pathname.startsWith("/workspace/") || run) return;
    // A request to use a table in Agent is an explicit change of question context.
    if (url.pathname === "/workspace/agent" && (url.searchParams.has("table") || anchor.textContent === "移除上下文")) return;
    event.preventDefault();
    const route = fromLocation(url);
    const inputDate = url.searchParams.get("date");
    if (inputDate && route.type === "quality.overview") route.date = inputDate;
    open(route);
  });

  function newRun() {
    activeRun = null;
    manual = false;
    historyStack.length = 0;
    open({type:"query.overview"},{automatic:true,remember:false,persist:false});
  }

  function updateStep(step) {
    if (current && current.run === step.run_id && (current.step === step.step_id || current.id === step.step_id) &&
        modules[current.type] === "agent") render();
  }

  function refresh(run) {
    activeRun = run;
    if (!manual && !inspector.hidden && !narrow.matches && current?.type === "query.overview") {
      const result = run.steps.findLast(({name, detail})=>name === "query" && detail?.status);
      if (result?.detail && run.status !== "running") {
        open({type:"query.result",id:result.step_id,run:run.run_id,step:result.step_id}, {automatic:true,remember:false});
        return;
      }
    }
    if (current?.run === run.run_id && modules[current.type] === "agent" && current.type !== "query.overview") render();
  }

  async function runFor(selection) {
    if (!selection.run || activeRun?.run_id === selection.run) return activeRun;
    const response = await fetch("/api/runs/" + encodeURIComponent(selection.run));
    if (!response.ok) throw new Error("无法读取关联运行。");
    return response.json();
  }

  function listFields(host, fields) {
    const values = element("dl",null,"details-list");
    for (const [name,value] of fields) if (value != null && value !== "") {
      values.append(element("dt",name),window.xiaoxiWorkspace.linkText(element("dd"),String(value)));
    }
    host.append(values);
  }

  function lineageGraph(evidence, target) {
    const view = element("figure", null, "warehouse-lineage");
    view.append(element("figcaption", (target ? target + " 的" : "") + "上游表级血缘"));
    const recorded = evidence.tables || [];
    const edges = recorded.filter(({status}) => status === "verified" || status === "inferred");
    if (!edges.length) {
      view.append(element("p", "目录当前没有可绘制的上游表级关系。", "muted"));
      return view;
    }

    const names = [...new Set(edges.flatMap(({source, target}) => [source, target]))].sort();
    const layerNames = ["ods", "dim", "dwd", "dws", "ads", "spark_ads"];
    const groups = Map.groupBy(names, (name) => name.split(".")[0]);
    const ordered = [...groups.keys()].sort((a, b) => layerNames.indexOf(a) - layerNames.indexOf(b));
    const positions = new Map();
    const columns = new Map(ordered.map((name, i) => [name, i]));
    const skippedLayers = ({source, target}) =>
      Math.abs(columns.get(source.split(".")[0]) - columns.get(target.split(".")[0])) > 1;
    const nodeWidth = 150;
    const width = ordered.length * 190;
    const nodeHeight = 44 + Math.max(...[...groups.values()].map((items) => items.length)) * 48;
    const height = nodeHeight + edges.filter(skippedLayers).length * 10;
    const scroll = element("div", null, "lineage-graph-scroll");
    scroll.tabIndex = 0;
    scroll.setAttribute("aria-label", "表级血缘图，从左向右查看上游表与产出表");
    const stage = element("div", null, "lineage-graph-stage");
    stage.style.width = width + "px";
    stage.style.height = height + "px";
    const draw = (tag, attributes) => {
      const item = document.createElementNS("http://www.w3.org/2000/svg", tag);
      for (const [key, value] of Object.entries(attributes)) item.setAttribute(key, value);
      return item;
    };
    const arrows = draw("svg", {width, height, "aria-hidden": "true"});
    stage.append(arrows);
    ordered.forEach((layer, column) => {
      const x = 12 + column * 190;
      const label = element("span", layer.toUpperCase(), "lineage-graph-layer");
      label.style.left = x + "px";
      stage.append(label);
      groups.get(layer).forEach((name, row) => {
        const y = 38 + row * 48;
        positions.set(name, {x, y});
        const node = window.xiaoxiWorkspace.assetLink(name);
        node.classList.add("lineage-graph-node");
        if (name === target) node.dataset.target = "true";
        node.style.left = x + "px";
        node.style.top = y + "px";
        stage.append(node);
      });
    });
    let crossLayerTrack = nodeHeight - 9;
    for (const edge of edges) {
      const source = positions.get(edge.source);
      const dest = positions.get(edge.target);
      const sameColumn = source.x === dest.x;
      const forward = source.x < dest.x;
      const start = source.x + (forward || sameColumn ? nodeWidth : 0);
      const end = dest.x + (sameColumn || !forward ? nodeWidth : 0);
      const bend = sameColumn ? end + 12 : (start + end) / 2;
      const sy = source.y + 16;
      const dy = dest.y + 16;
      const tip = forward ? end - 6 : end + 6;
      const escape = forward ? 10 : -10;
      const points = skippedLayers(edge)
        ? `${start},${sy} ${start + escape},${sy} ${start + escape},${crossLayerTrack} ${end - escape},${crossLayerTrack} ${end - escape},${dy} ${end},${dy}`
        : `${start},${sy} ${bend},${sy} ${bend},${dy} ${end},${dy}`;
      if (skippedLayers(edge)) crossLayerTrack += 10;
      arrows.append(
        draw("polyline", {points, class: "lineage-edge " + edge.status}),
        draw("polyline", {points: `${tip},${dy - 4} ${end},${dy} ${tip},${dy + 4}`, class: "lineage-edge arrow " + edge.status}),
      );
    }
    scroll.append(stage);
    const legend = edges.some(({status}) => status === "inferred") ? "实线为已核验关系，虚线为候选关系。" : "实线为已核验关系。";
    const skipped = recorded.length - edges.length;
    view.append(scroll, element("p", legend + (skipped ? "另有 " + skipped + " 条关系待确认，请查看证据。" : ""), "muted"));
    return view;
  }

  function lineage(host, evidence) {
    const items = element("ul",null,"record-list");
    for (const relation of evidence.tables || []) {
      const text = relation.source + " → " + relation.target + " ";
      const item = window.xiaoxiWorkspace.linkText(element("li"),text);
      item.append(applyStatus(element("span"),relation.status));
      if (relation.origin === "manual") item.append(element("span","人工登记","ws-badge"));
      if (relation.note) item.append(element("p",relation.note,"muted"));
      items.append(item);
    }
    for (const relation of evidence.fields || []) {
      const item = window.xiaoxiWorkspace.linkText(element("li"),relation.target.table + "." + relation.target.name +
        (relation.expression ? " ← " + relation.expression : "") + " ");
      item.append(applyStatus(element("span"),relation.status));
      items.append(item);
    }
    host.append(items);
  }

  function publications(host, records) {
    for (const record of records || []) {
      const item = element("details",null,"lineage-detail");
      item.append(element("summary",record.business_date + " · " + record.spark_application_id));
      item.append(element("p",record.publication_run_id,"run-code"));
      for (const output of record.outputs) {
        item.append(window.xiaoxiWorkspace.linkText(element("h4"),output.table),
          window.xiaoxiWorkspace.linkText(element("pre"),output.sql));
      }
      host.append(item);
    }
  }

  function queryResource(host, selection, run, actions) {
    const steps = run ? traceSteps(run) : [];
    const active = selection.run === currentId ? cards.get(selection.step || selection.id)?.step : null;
    const chosen = active || steps.find(({step_id})=>step_id === (selection.step || selection.id));
    const query = steps.find(({name,step_id})=>name === "query" && step_id === selection.id)
      || steps.findLast(({name,detail})=>name === "query" && detail?.status);
    const result = query?.detail?.status ? query.detail : null;
    const parentPlan = query?.phases?.find(({name,detail})=>name === "validate" && detail?.plan);
    const planStep = chosen?.detail?.plan ? chosen : parentPlan || steps.findLast(({detail})=>detail?.plan);
    const plan = planStep?.detail?.plan;
    const detail = chosen?.detail || {};
    const metrics = [detail.metric, plan?.metric, result?.catalog?.metric].filter(Boolean);
    const graph = detail.lineage || plan?.lineage || result?.catalog?.lineage;
    const planSql = steps.findLast(({detail})=>detail?.preview_sql);
    const hiveSql = query?.phases?.find(({name})=>name === "hive");
    const sqlStep = chosen?.detail && ["compile","hive","partition"].includes(chosen.name) ? chosen : hiveSql || planSql;
    const tabs = [
      planStep && {type:"query.plan",id:planStep.step_id,step:planStep.step_id},
      metrics.length && {type:"query.metric",id:chosen?.step_id || planStep?.step_id || query?.step_id},
      (sqlStep || result?.sql) && {type:"query.sql",id:sqlStep?.step_id || query?.step_id,step:sqlStep?.step_id},
      query && {type:"query.result",id:query.step_id,step:query.step_id},
      graph && {type:"query.lineage",id:chosen?.step_id || planStep?.step_id || query?.step_id},
      chosen && {type:"run.step",id:chosen.step_id,step:chosen.step_id},
    ].filter(Boolean);
    for (const link of tabs) {
      const item = element("button",captions[link.type]);
      item.type = "button";
      if (link.type === selection.type) item.setAttribute("aria-current","true");
      item.onclick = () => open({...link, run:selection.run, tab:link.type.split(".")[1]});
      actions.append(item);
    }
    if (run?.data_source_id) host.append(element("p",run.data_source_id + " · " + run.run_id,"ws-source"));
    if (!chosen && !query && !planStep) {
      host.append(element("p","此运行目前没有对应的已记录回执。","ws-note"));
      return;
    }
    if (selection.type === "query.plan" && plan) {
      const card = byId("logical-plan-detail").content.firstElementChild.cloneNode();
      queryPlanCard(card,plan,planStep.detail); host.append(card);
    } else if (selection.type === "query.metric" && metrics.length) {
      const metric = metrics[0];
      listFields(host,[["指标",metric.name],["版本",metric.version],["状态",labels[metric.status] || metric.status],
        ["计算口径",metric.definition],["表达式",metric.expression],["输出",metric.output.table + "." + metric.output.name]]);
      const receipt = chosen?.detail?.evidence ? chosen : planStep;
      if (receipt) {
        const evidence = element("div");
        cardEvidence(evidence,receipt);
        host.append(evidence);
      }
    } else if (selection.type === "query.sql") {
      const sql = sqlStep?.detail || {};
      const statements = [
        [sql.sql || result?.sql,"提交的 SELECT"],
        [sql.partition_sql || (sqlStep?.name === "partition" ? sql.prepared_sql : result?.partition_sql),"分区检查 SQL"],
        [sql.preview_sql || (sqlStep?.status === "running" && sqlStep.name !== "partition" ? sql.prepared_sql : null),"编译预览"],
      ];
      for (const [text, title] of statements) if (text) host.append(element("h4",title),
        window.xiaoxiWorkspace.linkText(element("pre"),text));
      const queryId = sql.query_id || result?.query_id;
      if (queryId) host.append(element("p","Hive query_id " + queryId,"ws-source"));
      if (sqlStep) host.append(applyStatus(element("span"),sqlStep.status));
      if (sql.error || result?.error) host.append(element("p",(sql.error || result.error).message || String(sql.error),"ws-note"));
      if (!statements.some(([text])=>text)) host.append(element("p","这个步骤没有已记录的 SQL。","ws-note"));
    } else if (selection.type === "query.result" && result) {
      host.append(applyStatus(element("span"), result.status));
      listFields(host,[["业务日期",rangeText(result.time_range,result.business_date)],["返回行数",result.rows.length],
        ["查询耗时",typeof result.elapsed_ms === "number" ? displayDuration(result.elapsed_ms) : null],
        ["返回范围",result.truncated ? "已截断，分页仅针对返回行" : null],["Hive query_id",result.query_id],
        ["错误",result.error?.message]]);
      if (result.rows.length) chartAndResult(host, result, parentPlan?.detail?.table || plan?.fact_table || query.target_asset);
      publications(host,result.explanation?.facts?.spark_publications);
    } else if (selection.type === "query.lineage" && graph) {
      host.append(lineageGraph(graph, detail.asset || chosen?.target_asset || plan?.metric?.output?.table));
      lineage(host,graph);
      for (const {source,evidence} of detail.evidence || plan?.evidence || []) {
        host.append(element("p", source.path + ":" + evidence.start_line + "–" + evidence.end_line + " · " + evidence.note, "muted"));
      }
      publications(host,detail.spark_publications || result?.explanation?.facts?.spark_publications);
    } else if (chosen) {
      if (chosen.resources?.length > 1) {
        const related = element("div",null,"ws-actions");
        for (const resource of chosen.resources) {
          if (resource.type === "run.step") continue;
          const action = element("button",captions[resource.type] || resource.type);
          action.type = "button";
          action.onclick = () => open({...resource,run:chosen.run_id,step:chosen.step_id});
          related.append(action);
        }
        host.append(related);
      }
      const summary = element("div");
      cardEvidence(summary,chosen);
      host.append(summary);
    }
  }

  function setLoading(busy) {
    viewport.inert = tabBar.inert = busy;
    viewport.setAttribute("aria-busy", String(busy));
    loading.hidden = !busy;
  }

  async function render(scroll = viewport.scrollTop) {
    const selection = current;
    const token = ++revision;
    byId("inspector-title").textContent = captions[selection.type];
    if (selection.type === "query.overview") {
      page.hidden = tabBar.hidden = true;
      overview.hidden = false;
      viewport.scrollTop = scroll;
      rendered = selection;
      setLoading(false);
      return;
    }
    if (rendered !== selection) setLoading(true);
    const stage = element("div",null,"inspector-view");
    const tabs = element("div");
    try {
      const run = await runFor(selection);
      if (token !== revision) return;
      if (modules[selection.type] === "agent") {
        queryResource(stage,selection,run,tabs);
      } else {
        const step = run && traceSteps(run).find(({step_id})=>step_id === selection.step);
        const facts = step?.detail;
        const log = facts?.log;
        const report = facts?.report;
        await window.xiaoxiWorkspace.renderModule(stage,selection,{
          tabs,
          open,
          onTab(tab) { if (selection === current) { current.tab = tab; save(); } },
          recordedLog: log && selection.id === log.instance_id + ":" + log.task_id ? log : null,
          task: facts?.task,
          recordedReport: report?.check_id === selection.id ? report : null,
        });
        if (step) {
          const receipt = element("button","步骤回执");
          receipt.type = "button";
          receipt.onclick = () => open({type:"run.step",id:step.step_id,step:step.step_id,run:step.run_id,tab:"step"});
          tabs.append(receipt);
        }
      }
    } catch (error) {
      stage.replaceChildren(element("p",error.message,"ws-note"));
    }
    if (token !== revision) return;
    overview.hidden = true;
    page.hidden = false;
    page.replaceChildren(stage);
    tabBar.replaceChildren(...tabs.children);
    tabBar.hidden = !tabBar.childElementCount;
    viewport.scrollTop = scroll;
    rendered = selection;
    setLoading(false);
  }

  const url = new URL(location.href);
  const initial = fromLocation(url);
  open(initial,{remember:false,automatic:!url.searchParams.has("detail_type"),persist:false});
  manual = url.searchParams.has("detail_type");
  if (url.searchParams.has("detail_closed")) setHidden();
  document.addEventListener("workspace-assets-ready",()=>{
    if (current && modules[current.type] === "agent" && current.type !== "query.overview") render();
  });
})();
