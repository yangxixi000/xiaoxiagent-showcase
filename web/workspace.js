"use strict";

(() => {
  const params = new URLSearchParams(location.search);
  const locationParts = location.pathname.split("/").filter(Boolean);
  const section = locationParts[1] || (params.has("run_id") ? "agent" : "assets");
  const endpoint = "/api/workspace";
  const registered = new Map();
  const state = {section, context: null, synthetic: false, linkText, assetLink, renderModule, fieldHint: (field) => fieldHints[field]};
  window.xiaoxiWorkspace = state;
  const layerNames = {ODS:"原始数据", DIM:"维度数据", DWD:"明细数据", DWS:"汇总数据", ADS:"应用指标"};
  const statuses = {blocked:"BLOCKED · 权限阻断", execution_error:"执行失败", SUCCESS:"成功", FAILURE:"失败", OFFLINE:"离线", ONLINE:"上线", RUNNING_EXECUTION:"执行中",
    passed:"通过", failed:"异常", observed:"已记录", unchecked:"未检查", missing:"分区缺失",
    no_rows:"可见视图无行", partial:"部分覆盖", live_hive:"Hive 实测", recorded_spark:"Spark 历史证据",
    catalog:"目录证据", verified:"已核验", inferred:"候选", unknown:"未知"};
  const descriptions = {
    "ods.log":"原始用户行为日志","ods.order_info":"原始订单","ods.sku_info":"原始商品","ods.user_info":"原始用户",
    "dim.sku_info":"商品维表","dim.user_info":"用户维表","dwd.page_log":"用户行为明细","dwd.order_detail":"订单明细",
    "dws.user_action_1d":"用户日行为","dws.sku_action_1d":"商品日行为","dws.order_1d":"交易日汇总",
    "dws.category_order_1d":"分类交易日汇总","ads.dau":"日活跃用户","ads.funnel":"行为漏斗",
    "ads.category_gmv":"商品分类成交额","ads.kpi_summary":"经营指标日汇总","ads.action_dist":"行为分布",
    "ads.user_activity":"用户活跃与留存"
  };
  const fieldHints = {dt:"业务日期", uid:"用户标识", user_id:"用户标识", sku_id:"商品 SKU", category_id:"商品分类标识",
    gmv:"成交额", order_cnt:"订单或明细计数，依资产口径", gmv_rank:"成交额排名", dau:"日活跃用户数",
    event_ts:"事件时间戳", event_time:"事件时间", action_id:"行为类型", metric_id:"指标标识", start_dt:"观察起始日"};
  const el = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text !== null && text !== undefined) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  };
  const add = (node, ...children) => { node.append(...children); return node; };
  const link = (text, href, className) => { const node = el("a",text,className); node.href = href; return node; };
  const badge = (value) => {
    const node = el("span", statuses[value] || value || "待核对", "ws-badge");
    node.dataset.value = value || "";
    return node;
  };
  const assetUrl = (name) => "/workspace/assets/" + encodeURIComponent(name);
  function assetLink(name, label = name, {field} = {}) {
    const value = name.toLowerCase();
    const canonical = registered.get(value) || registered.get(value.replace(/^spark_ads\./,"ads.").replace(/_scheduled$/,""));
    if (!canonical) return el("span", label);
    const suffix = field ? "?" + new URLSearchParams({field}) : "";
    const anchor = link(label, assetUrl(canonical) + suffix, "ws-asset-link");
    return anchor;
  }
  const query = (values) => "?" + new URLSearchParams(values);
  const button = (text, handler, primary = false) => {
    const node = el("button", text, primary ? "ws-button primary" : "ws-button");
    node.type = "button"; node.addEventListener("click", handler); return node;
  };
  const format = (value) => value === null || value === undefined ? "—" :
    (typeof value === "object" ? JSON.stringify(value) : String(value));
  const dateText = (value) => value ? String(value).replace("T"," ").replace(/\.\d+Z$|Z$/, " UTC") : "—";
  const note = (text) => el("p", text, "ws-note");
  const panel = (children = []) => add(el("section", null, "ws-panel"), ...children);
  function chooseTabs(tabs, views, selected, activate, onTab) {
    function choose(id) {
      for (const item of tabs.children) item.setAttribute("aria-current", String(item.dataset.tab === id));
      activate(id);
    }
    for (const [id,name] of Object.entries(views)) {
      const tab = button(name,()=>{ choose(id); onTab(id); });
      tab.dataset.tab = id;
      tabs.append(tab);
    }
    choose(Object.hasOwn(views,selected) ? selected : Object.keys(views)[0]);
  }
  function tabbedPanels(host, views, options, selected) {
    host.append(...Object.values(views).map(({node})=>node));
    const labels = Object.fromEntries(Object.entries(views).map(([id,{title}])=>[id,title]));
    chooseTabs(options.tabs,labels,selected,(tab)=>{
      for (const [id,{node}] of Object.entries(views)) node.hidden = id !== tab;
    },options.onTab);
  }
  const call = async (path, options) => {
    const response = await fetch(endpoint + path, options);
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error(typeof body.detail === "string" ? body.detail : "请求失败，请核对输入或稍后重试。");
    }
    return response.json();
  };
  function linkText(target, text) {
    const matches = text.matchAll(/\b(?:spark_ads|ods|dim|dwd|dws|ads)[._][a-z_0-9]+\b/gi);
    let start = 0;
    for (const match of matches) {
      const anchor = assetLink(match[0]);
      if (anchor.tagName !== "A") continue;
      target.append(text.slice(start, match.index), anchor);
      start = match.index + match[0].length;
    }
    target.append(text.slice(start));
    return target;
  }
  function table(headers, rows) {
    const head = add(el("tr"), ...headers.map((name) => el("th", name)));
    return add(el("div",null,"ws-table-scroll"), add(el("table",null,"ws-table"),
      add(el("thead"), head), add(el("tbody"), ...rows.map((cells) => add(el("tr"),
        ...cells.map((cell) => cell instanceof Node ? add(el("td"),cell) : el("td",format(cell))))))));
  }
  function select(items, label) {
    const control = el("select"); control.setAttribute("aria-label",label);
    for (const [value,text] of items) {
      const option = el("option",text); option.value = value; control.append(option);
    }
    return control;
  }
  function details(title, child) {
    return add(el("details",null,"ws-details"),el("summary",title),child);
  }
  function stat(label,n) {
    return add(el("div",null,"ws-stat"),el("span",label),el("strong",n));
  }

  function explorer(data) {
    const tree = add(el("aside",null,"ws-tree"),el("h2","资产浏览"),el("div",data.source.id,"ws-source"));
    for (const layer of data.layers) {
      if (!layer.tables.length) continue;
      const group = el("details",null,"ws-tree-group");
      group.open = layer.id === "ADS";
      group.append(add(el("summary"),el("b",layer.id),el("span",layerNames[layer.id]),el("small",layer.tables.length)));
      for (const schema of layer.schemas) {
        group.append(el("p","Schema / " + schema,"ws-tree-schema"));
        for (const item of layer.tables.filter((item) => item.name.startsWith(schema + "."))) {
          const a = assetLink(item.name, item.name.split(".")[1]);
          group.append(a);
        }
      }
      tree.append(group);
    }
    return tree;
  }
  function assetIndex(page, data) {
    const all = data.layers.flatMap((layer) => layer.tables);
    const counters = add(el("div",null,"ws-statline"),stat("已登记表",all.length),
      stat("可只读预览",all.filter((item)=>item.preview_enabled).length),stat("分层",data.layers.filter((x)=>x.tables.length).length));
    const input = el("input"); input.placeholder = "搜索表名或业务描述"; input.setAttribute("aria-label", "搜索数据表");
    const filter = select([["全部","全部分层"],...data.layers.map(({id})=>[id,id])],"筛选分层");
    const results = el("div");
    const draw = () => {
      const key = input.value.toLowerCase().trim();
      const selected = all.filter((item) => (filter.value === "全部" || item.layer === filter.value) &&
        [item.name, descriptions[item.name]].some((value) => value?.toLowerCase().includes(key)));
      results.replaceChildren(selected.length ? table(["数据表","分层","数据粒度","字段","数据访问"],selected.map((item) => [
        add(el("div"),assetLink(item.name),el("small",descriptions[item.name],"ws-cell-subtitle")), badge(item.layer),
        item.grain,item.columns,item.preview_enabled ? badge("只读预览") : badge("仅元数据")
      ])) : note("没有匹配的已登记表。"));
    };
    input.addEventListener("input",draw); filter.addEventListener("change",draw); draw();
    page.replaceChildren(counters,add(el("div",null,"ws-layout"), explorer(data),
      panel([add(el("div",null,"ws-panel-title"),el("h2","数仓目录"),add(el("div",null,"ws-actions"),input,filter)),results])));
  }

  function lineage(edges) {
    if (!edges.length) return note("目录暂无与该资产直接相连的血缘证据。");
    return add(el("div",null,"ws-lineage"), ...edges.map((edge) =>
      add(el("div",null,"ws-edge"), assetLink(edge.source), el("span","→","ws-arrow"),
        assetLink(edge.target), add(el("span"), badge(edge.status), ...(edge.origin === "manual" ? [badge("人工登记")] : [])))));
  }
  const assetTabs = {fields:"字段结构", preview:"数据预览", partitions:"发布分区", lineage:"数据血缘",
    sql:"加工 SQL", metrics:"关联指标"};

  function assetDetail(page, asset, params, options) {
    const top = add(el("div"), el("h3", descriptions[asset.name] || asset.name), ...(asset.description ? [note(asset.description)] : []));
    const links = add(el("div",null,"ws-actions"),
      link("在 Agent 中使用", "/workspace/agent" + query({table:asset.name}),"ws-button primary"));
    if (!state.synthetic) links.append(link("检查数据质量","/workspace/quality" + query({table:asset.name}),"ws-button"));
    const intro = add(el("div",null,"ws-detail-meta"), el("code",asset.name),badge(asset.layer),
      el("span",asset.grain), badge(asset.preview_enabled ? "只读预览" : "仅元数据"));
    const out = el("div",null,"ws-tab-content");
    function activate(id) {
      const name = assetTabs[id];
      out.replaceChildren();
      if (name === "字段结构") {
        const filter = el("input"); filter.value = params.get("field") || ""; filter.placeholder = "按字段名或类型搜索"; filter.setAttribute("aria-label","搜索字段");
        const result = el("div");
        const metadata = note("分区键 " + asset.partition_fields.join("、") + " · 登记粒度键 " +
          (asset.grain_keys.join("、") || "待核实") + " · 主键和约束未登记");
        const update = () => {
          const key = filter.value.toLowerCase().trim();
          const fields = asset.fields.filter((field)=>field.name.includes(key) || field.hive_type.includes(key));
          result.replaceChildren(fields.length ? table(["字段","登记类型","字段说明","角色"],fields.map((field)=>[
            el("code",field.name),field.hive_type,fieldHints[field.name] || "目录暂无说明",
            field.partition_key ? badge("分区键") : asset.grain_keys.includes(field.name) ? badge("粒度键") : null
          ])) : note("没有匹配的字段。"));
        };
        filter.addEventListener("input",update); update();
        out.append(add(el("div",null,"ws-panel-title"),metadata,filter),result);
      }
      if (name === "数据预览") {
        if (!asset.preview_enabled) { out.append(note("此资产目前仅开放元数据。")); return; }
        const dates = select(asset.partitions.map(({date})=>[date,date]),"预览业务日期");
        const limits = select([[10,"10 行"],[20,"20 行"],[50,"50 行"]],"预览最大行数"); limits.value = 20;
        const result = el("div",null,"ws-inspection");
        const load = button("读取分区", async () => {
          load.disabled = true; result.replaceChildren(note("正在验证只读身份并读取数据…"));
          try {
            const data = await call("/assets/" + asset.name + "/preview" + query({date:dates.value,limit:limits.value}));
            result.replaceChildren(note(data.query_identity + " · 返回 " + data.rows.length + " 行" +
              (data.truncated ? " · 已截断" : "") + " · " + Math.round(data.elapsed_ms) + " ms"),
              data.rows.length ? table(data.columns,data.rows) : note("Hive 返回空结果。"),
              details("实际查询 SQL",linkText(el("pre"),data.sql.join("\n\n"))));
          } catch(error) { result.replaceChildren(note(error.message)); }
          finally { load.disabled = false; }
        }, true);
        if (!asset.partitions.length) { out.append(note("当前暂无登记的可查询分区。")); return; }
        out.append(add(el("div",null,"ws-actions"),dates,limits,load),result);
      }
      if (name === "发布分区") {
        const proofLabels = {catalog_observed:"目录快照",spark_materialized:"Spark 作业成功",
          verified_publication:"发布后回读已核验",committed_publication:"已提交发布"};
        out.append(asset.partitions.length ? table(["业务日期","证据","回执时间","运行 ID"],asset.partitions.map((d)=>[
          d.date,proofLabels[d.evidence],dateText(d.published_at),el("code",d.run_id || "—")
        ])) : note("暂无登记分区。"));
      }
      if (name === "数据血缘") out.append(lineage(asset.lineage));
      if (name === "加工 SQL") {
        out.append(...asset.sql_sources.map((item)=>details(item.path + " · L" + item.start + "–" + item.end,
          item.sql ? linkText(el("pre"),item.sql) : note("此处仅展示目录中的 SQL 证据位置。"))));
        if (!asset.sql_sources.length) out.append(note("暂无可展示的 SQL 证据。"));
      }
      if (name === "关联指标") {
        out.append(asset.metrics.length ? table(["指标","版本","状态","输出表"],asset.metrics.map((item)=>[
          item.name,item.version,badge(item.status),assetLink(item.table)
        ])) : note("当前没有登记的关联指标。"));
      }
    }
    chooseTabs(options.tabs,assetTabs,params.get("tab"),activate,options.onTab);
    page.replaceChildren(top,intro,links,panel([out]));
  }

  function qualityReport(record, rules, view) {
    const root = panel([add(el("div",null,"ws-panel-title"),add(el("div"),
      add(el("h2"), assetLink(record.asset)),note(record.date + " · " + record.check_id)),
      add(el("div",null,"ws-actions"),badge(record.status),badge(record.origin)))]);
    if (record.message) root.append(note(record.message));
    if (record.query_identity) root.append(note("查询身份 " + record.query_identity + " · " + record.elapsed_ms + " ms"));
    if (record.evidence_run_id) root.append(note("Spark 运行 " + record.evidence_run_id));
    if ((!view || view === "rules") && record.rules.length) root.append(table(["规则","实际结果","检查状态"],record.rules.map((item)=>[
      rules[item.id] || item.id, Array.isArray(item.actual) && !item.actual.length ? "无差异" : item.actual,badge(item.status)
    ])));
    if ((!view || view === "samples") && record.samples?.length) {
      const samples = details("异常键样本",table(record.sample_columns,record.samples));
      samples.open = view === "samples";
      root.append(samples);
    } else if (view === "samples") root.append(note("本次检查没有记录异常键样本。"));
    if ((!view || view === "sql") && record.sql?.length) {
      const sql = details("实际读取语句",linkText(el("pre"),record.sql.join("\n\n")));
      sql.open = true;
      root.append(sql);
    }
    if ((!view || view === "sql") && record.processing_sql) root.append(details("Spark 实际加工 SQL",linkText(el("pre"),record.processing_sql)));
    if (record.related_metrics?.length) root.append(note("关联指标 " + record.related_metrics.join("、")));
    if (record.related_assets?.length) root.append(add(el("div",null,"workspace-links"),el("span","下游资产"),
      ...record.related_assets.map((name)=>assetLink(name))));
    if (record.run_id) root.append(link("查看 Agent 执行", "/workspace/agent" + query({run_id:record.run_id}),"ws-asset-link"));
    return root;
  }
  async function qualityPage(page, data, params, options) {
    const assets = data.layers.flatMap((item)=>item.tables);
    const list = select(assets.map((asset)=>[asset.name,asset.name]),"选择待检查资产");
    list.value = params.get("table") || (registered.has("ads.category_gmv") ? "ads.category_gmv" : assets[0]?.name || "");
    const day = el("input"); day.type = "date"; day.setAttribute("aria-label","选择待检查日期");
    const messages = el("div",null,"ws-inspection"); messages.setAttribute("aria-live","polite");
    const history = el("div",null,"ws-stack");
    let change = 0;
    const run = button("运行检查", async () => {
      run.disabled = true; messages.replaceChildren(note("正在检查所选分区…"));
      try {
        const result = await call("/quality",{method:"POST",headers:{"Content-Type":"application/json"},
          body:JSON.stringify({table:list.value,date:day.value})});
        messages.replaceChildren(qualityReport(result,result.rule_labels));
        await refreshHistory();
      } catch(error) { messages.replaceChildren(note(error.message)); }
      finally { run.disabled = !day.value; }
    }, true);
    async function fillDates() {
      const request = ++change;
      run.disabled = true;
      day.value = "";
      if (!list.value) return;
      const detail = await call("/assets/" + list.value);
      if (request !== change) return;
      day.value = params.get("date") || detail.partitions[0]?.date || "";
      run.disabled = !day.value;
    }
    day.addEventListener("change",()=>{ run.disabled = !day.value; });
    list.addEventListener("change",()=>fillDates().catch((error)=>messages.replaceChildren(note(error.message))));
    async function refreshHistory() {
      const result = await call("/quality");
      const reports = result.records;
      history.replaceChildren(panel([el("h2","检查历史"), reports.length ? table(["资产","业务日期","来源","状态","检查时间"], reports.map((item)=>[
        link(item.asset,"/workspace/quality"+query({check_id:item.check_id}),"ws-asset-link"),item.date,
        badge(item.origin),badge(item.status),dateText(item.checked_at)
      ])) : note("尚无工作台质量记录。")]));
    }
    const check = add(el("div"),panel([el("h2","检查分区"),
      add(el("div",null,"ws-actions ws-form"),list,day,run)]),messages);
    tabbedPanels(page,{
      check:{title:"检查分区",node:check}, history:{title:"检查历史",node:history},
    },options,params.get("tab"));
    await Promise.all([fillDates(),refreshHistory()]);
  }

  function drawDag(workflow, instance, onLog) {
    const nodeByCode = new Map(workflow.nodes.map((node)=>[node.code,node]));
    const taskByCode = new Map((instance?.tasks || []).map((task)=>[task.taskCode,task]));
    const parents = new Map(workflow.nodes.map((node)=>[node.code, workflow.edges.filter((edge)=>edge.to===node.code).map((edge)=>edge.from)]));
    const levels = new Map();
    for (let i=0; i < workflow.nodes.length; i++) {
      for (const node of workflow.nodes) {
        if (!levels.has(node.code) && parents.get(node.code).every((id)=>levels.has(id))) {
          levels.set(node.code, Math.max(-1,...parents.get(node.code).map((id)=>levels.get(id)))+1);
        }
      }
    }
    const canvas = el("div",null,"ws-dag");
    const positions = [...new Set(levels.values())].sort((a,b)=>a-b);
    for (const level of positions) {
      const group = el("div",null,"ws-dag-column");
      for (const node of workflow.nodes.filter((x)=>levels.get(x.code)===level)) {
        const previous = parents.get(node.code).map((id)=>nodeByCode.get(id).name);
        const task = taskByCode.get(node.code);
        group.append(add(el("div",null,"ws-dag-node"),el("span",node.taskType,"ws-type"),
          task ? button(node.name,()=>onLog(task)) : el("strong",node.name), task ? badge(task.state) : note("工作流定义"),
          previous.length ? el("small","依赖 " + previous.join("、")) : el("small","入口节点")));
      }
      canvas.append(group);
    }
    if (levels.size !== workflow.nodes.length) canvas.append(note("定义含无法排序的依赖，请检查调度定义。"));
    return canvas;
  }

  async function schedulerPage(page, params, options) {
    let data;
    try {
      data = await call("/scheduler");
    } catch(error) {
      page.replaceChildren(panel([note(error.message)]));
      if (options.recordedLog) page.append(logReceipt(options.recordedLog, options.task));
      return;
    }
    const flows = add(el("aside",null,"ws-tree"),el("h2","工作流"),el("p",data.total + " 个定义 · 隔离环境","ws-source"));
    const list = el("div",null,"ws-flow-list");
    flows.append(list);
    const main = el("div",null,"ws-stack");
    const flowPicker = details("选择工作流",flows);
    page.replaceChildren(flowPicker,main);
    let token = 0;

    for (const flow of data.workflows) {
      const item = link(flow.name,"/workspace/scheduler"+query({workflow:flow.code}),"ws-flow-item");
      item.append(el("small","v" + flow.version)); list.append(item);
    }

    const startInstance = params.get("instance");
    let currentInstance = null;
    if (startInstance) {
      try { currentInstance = await call("/scheduler/instances/"+encodeURIComponent(startInstance)); }
      catch(error) {
        main.append(panel([note(error.message)]));
        if (options.recordedLog) main.append(logReceipt(options.recordedLog, options.task));
        return;
      }
    }
    const selected = currentInstance?.workflowDefinitionCode || params.get("workflow") ||
      data.workflows.find((item)=>item.name==="user_activity_daily")?.code || data.workflows[0]?.code;
    if (!selected) { main.append(panel([note("隔离项目中暂无工作流。")])); return; }
    for (const item of list.children) if (new URL(item.href).searchParams.get("workflow") === String(selected)) item.setAttribute("aria-current","page");

    try {
      const workflow = await call("/scheduler/workflows/"+encodeURIComponent(selected));
      const taskRoute = (task) => options.open({type:"scheduler.log", id:currentInstance.id + ":" + task.id, tab:"log"});
      const dag = drawDag(workflow,currentInstance,taskRoute);
      const definition = panel([add(el("div",null,"ws-panel-title"),el("h2",workflow.name),
        add(el("div",null,"ws-actions"),badge(workflow.releaseState),badge(workflow.scheduleReleaseState || "未登记日程"))),dag]);
      const instances = panel([el("h2","运行实例")]);
      const inspection = el("div");
      const views = {dag:{title:"工作流 DAG",node:definition}, instances:{title:"运行实例",node:instances}};
      if (workflow.instances.length) instances.append(table(["实例","业务日期","状态","开始","结束","耗时"],
        workflow.instances.map((row)=>[
          link("#"+row.id,"/workspace/scheduler"+query({instance:row.id}),"ws-asset-link"),row.business_date,badge(row.state),
          dateText(row.startTime),dateText(row.endTime),row.elapsed_seconds===null ? "—" : row.elapsed_seconds+" s"
        ])));
      else instances.append(note("此工作流暂无实际运行记录。"));
      if (currentInstance) {
        const instance = currentInstance;
        const logArea = el("div",null,"ws-log-area");
        const selectedTask = instance.tasks.find(({id})=>String(id) === params.get("task"));
        const assetGroup = (items) => add(el("div",null,"ws-inline-assets"), ...items.map((name)=>assetLink(name)));
        async function showLog(task, offset=0) {
          const current = ++token;
          logArea.replaceChildren(note("正在读取任务日志…"));
          try {
            const archived = options.recordedLog;
            const result = offset === 0 && archived?.instance_id === instance.id && archived?.task_id === task.id ?
              archived : await call("/scheduler/instances/"+instance.id+"/tasks/"+task.id+"/log"+query({offset}));
            if (current!==token) return;
            logArea.replaceChildren(logReceipt(result,task));
            if (result.next_offset!==null) logArea.append(button("下一页",()=>showLog(task,result.next_offset)));
            if (offset) logArea.append(button("上一页",()=>showLog(task,Math.max(0,offset-100))));
          } catch(error) { if (current===token) logArea.replaceChildren(note(error.message)); }
        }
        if (params.has("task") && !selectedTask) throw new Error("该任务没有出现在所选实例中。");
        inspection.append(panel([add(el("div",null,"ws-panel-title"),el("h2","实例 #"+instance.id),badge(instance.state)),
          note("隔离演练 · 业务日期 " + format(instance.business_date) +
            (instance.injected_fault ? " · 注入故障 " + instance.injected_fault : "")),
          table(["任务","状态","业务日期","开始 / 结束","耗时","输入","输出","日志"],instance.tasks.map((task)=>[
            add(el("div"),el("strong",task.name),task.error ? note(task.error) : el("small","")),
            badge(task.state),task.business_date,dateText(task.startTime)+" / "+dateText(task.endTime),
            task.elapsed_seconds===null ? "—" : task.elapsed_seconds+" s",assetGroup(task.inputs),assetGroup(task.outputs),
            button("查看日志",()=>taskRoute(task))
          ]))]));
        views.tasks = {title:"实例 #" + instance.id,node:inspection};
        if (selectedTask) {
          await showLog(selectedTask);
          views.log = {title:"任务日志",node:logArea};
        }
      }
      tabbedPanels(main,views,options,params.get("tab") || (currentInstance ? "tasks" : "dag"));
    } catch(error) { main.replaceChildren(panel([note(error.message)])); }
  }

  function logReceipt(result, task) {
    return add(el("section",null,"ws-log-receipt"),
      add(el("div",null,"ws-panel-title"),el("h3",(task?.name || "实际任务日志") + " · #" + result.task_id),
        task ? badge(task.state) : note("DolphinScheduler 日志回执")),
      task?.error ? note(task.error) : el("span"),
      add(el("div",null,"ws-inline-assets"), ...(task?.inputs || []).map((name)=>assetLink(name))),
      linkText(el("pre"),result.log || "该页没有日志。"));
  }

  const catalog = call("/assets").then((data) => {
    for (const row of data.layers.flatMap((layer)=>layer.tables)) {
      registered.set(row.name,row.name); registered.set(row.name.replace(".","_"),row.name);
    }
    const bannerText = {isolated_spark: "隔离 Spark 数仓 · 只读查询", synthetic: "SQLite · 合成数据演示"};
    document.getElementById("environment").textContent = bannerText[data.source.environment] || "Catalog 元数据";
    state.synthetic = data.source.environment === "synthetic";
    if (state.synthetic) {
      document.getElementById("workspace-main").classList.add("synthetic-demo");
      for (const name of ["quality", "scheduler"]) {
        document.querySelector(`#workspace-nav [data-section="${name}"]`).hidden = true;
      }
    }
    const context = params.get("table");
    if (registered.has(context)) {
      state.context = registered.get(context);
      const banner = document.getElementById("asset-context");
      banner.hidden = false;
      banner.replaceChildren(el("span","当前资产"),assetLink(state.context),link("移除上下文","/workspace/agent","ws-asset-link"));
      const input = document.getElementById("question");
      if (!params.has("run_id") && !input.value) input.value = state.synthetic
        ? "查看 " + state.context + " 的字段。" : "检查一下 " + state.context + " 最近一个分区。";
    }
    document.dispatchEvent(new Event("workspace-assets-ready"));
    return data;
  }).catch((error)=>{
    document.getElementById("environment").textContent = "Catalog 暂不可用";
    return {error, layers:[]};
  });

  async function renderModule(page, resource, options) {
    const params = new URLSearchParams({tab:resource.tab || ""});
    try {
      const data = await catalog;
      if (resource.type.startsWith("scheduler.")) {
        if (resource.type === "scheduler.workflow") params.set("workflow", resource.id);
        if (resource.type === "scheduler.instance") params.set("instance", resource.id);
        if (resource.type === "scheduler.log") {
          const [instance, task] = resource.id.split(":");
          params.set("instance", instance);
          params.set("task", task);
        }
        await schedulerPage(page, params, options);
      } else if (resource.type === "quality.check" || resource.type === "quality.sample") {
        const result = await call("/quality"+query({check_id:resource.id}));
        const report = result.records[0] || options.recordedReport;
        if (!report) throw new Error("找不到此数据源的质量记录。");
        const choices = {rules:"检查结果"};
        if (report.sql?.length || report.processing_sql) choices.sql = "实际 SQL";
        if (report.samples?.length || resource.type === "quality.sample") choices.samples = "异常样本";
        chooseTabs(options.tabs,choices,resource.tab,(tab)=>{
          page.replaceChildren(qualityReport(report,result.rules,tab));
        },options.onTab);
      } else if (resource.type === "quality.overview") {
        if (data.error) throw data.error;
        if (resource.id) params.set("table",resource.id);
        if (resource.date) params.set("date",resource.date);
        await qualityPage(page,data,params,options);
      } else {
        if (data.error) throw data.error;
        if (resource.type === "asset.overview") { assetIndex(page,data); return; }
        const [asset, field] = resource.id.split(":");
        if (field) params.set("field",field);
        const detail = await call("/assets/"+encodeURIComponent(asset));
        assetDetail(page,detail,params,options);
      }
    } catch(error) {
      page.replaceChildren(panel([note(error.message)]));
      if (options.recordedLog) page.append(logReceipt(options.recordedLog, options.task));
    }
  }
})();
