"use strict";

const byId = (id) => document.getElementById(id);
const labels = {
  running: "执行中", success: "已完成", waiting_for_input: "待补全参数", ready_to_execute: "待确认执行",
  clarification: "待补充", unsupported: "暂不支持", blocked: "BLOCKED · 权限阻断",
  skipped: "已跳过", check_failed: "质检异常",
  empty: "分区存在，结果为空", partition_missing: "分区不存在",
  validation_error: "参数错误", permission_denied: "权限拒绝", timeout: "超时",
  execution_error: "执行失败", model_error: "模型调用失败", candidate: "Candidate · 候选", approved: "Approved · 已批准",
  retired: "Retired · 已停用", verified: "SQL 已核验", inferred: "推断", unknown: "未知",
};
const names = {
  parse: "需求解析", catalog: "指标定义与血缘定位", query: "受控查询", compile: "SQL 编译",
  validate: "查询计划与权限校验", partition: "分区检查", hive: "执行 SELECT", format: "结果整理",
  catalog_lookup: "浏览 Catalog", metric_definition: "指标口径", lineage: "血缘追溯",
  plan: "QueryPlan 生成", history: "历史运行查询", explain: "已记录结果解读",
  workspace_asset: "定位数据资产", workspace_quality: "数据质量检查", workspace_workflow: "读取调度状态",
  workspace_log: "读取任务日志", workspace_error: "工作台操作失败",
  review_confirmed: "用户确认查询计划", llm_decision: "模型选择工具", llm_answer: "最终回答", tool_rejected: "工具请求被拦截",
};
const goalLabels = {
  execute_query: "查询真实数仓数据", prepare_query: "编译并校验查询计划", lookup_catalog: "核对目录中的表和字段",
  get_metric_definition: "核对当前指标口径", get_lineage: "读取已有血缘证据",
  get_run_history: "读取已有运行记录", inspect_result: "解释已取得的查询结果",
};
const failures = new Set(["validation_error", "permission_denied", "timeout", "execution_error", "model_error", "blocked", "check_failed"]);
const example = "查询 2026-07-03 各商品分类的成交额。";
let currentId = null;
let source = null;
let followUpTo = null;
let activeBranch = sessionStorage.getItem("xiaoxi-active-turn");
let displayedRun = null;
let selectedSource = null;
function element(tag, value, className) {
  const node = document.createElement(tag);
  if (value !== undefined && value !== null) node.textContent = value;
  if (className) node.className = className;
  return node;
}

function show(id, visible) { byId(id).hidden = !visible; }

function applyStatus(node, status, text = labels[status] || status) {
  node.className = "status";
  node.dataset.status = status;
  node.textContent = text;
  return node;
}

function showError(message) {
  byId("alert").textContent = message || "";
  show("alert", !!message);
}

function focusQuestion(value) {
  byId("question").value = value;
  byId("question").focus();
}

function resetFollowUp() {
  followUpTo = null;
  activeBranch = null;
  sessionStorage.removeItem("xiaoxi-active-turn");
  show("hint", false);
  show("new-question", false);
  show("resume-context", false);
}

async function loadOverview() {
  try {
    const response = await fetch("/api/catalog/overview");
    if (!response.ok) throw new Error();
    const catalog = await response.json();
    selectedSource = catalog.source.data_source_id;
    if (displayedRun) renderContext(displayedRun);
    const environments = {synthetic: "合成数据演示", isolated_lab: "隔离 Hive 实验室", spark_lab: "Spark 隔离数仓", spark_parallel: "Spark 并行数仓"};
    const env = environments[catalog.source.environment] || "尚未配置查询连接";
    byId("environment").textContent = catalog.source.engine + " · " + env;
    if (catalog.source.environment === "spark_lab") loadSparkWorkflows();
    byId("counts").replaceChildren(...[
      ["已登记表", catalog.table_count, "tables"],
      ["已登记字段", catalog.column_count, "columns"],
      ["已登记指标", catalog.metric_count, "metrics"],
    ].filter(([, value]) => Number.isInteger(value)).map(([label, value, id]) => {
      const box = element("div");
      const count = element("dd", value);
      count.dataset.count = id;
      box.append(element("dt", label), count);
      return box;
    }));
    byId("layers").replaceChildren(...catalog.layers.map((layer) => {
      const item = element("li");
      item.append(element("strong", layer.name), element("span", layer.table_count + " 张表"));
      return item;
    }));
    if (catalog.partition_range) {
      byId("range").textContent = "已登记分区 " + catalog.partition_range.start + " 至 " + catalog.partition_range.end;
      show("range", true);
    }
    const metricCard = (metric) => {
      const card = element("article", null, "asset");
      card.append(element("h3", metric.name), applyStatus(element("span"), metric.status));
      card.append(element("p", metric.metric_id + " · " + metric.version + " · " + metric.output_table, "asset-meta"));
      card.append(element("p", metric.definition));
      if (metric.family === "user_activity") {
        const family = {daily: "每日", consecutive: "连续窗口", rolling: "滚动窗口",
          cumulative: "累积区间", observed_cohort: "同群观察", ordered_funnel: "有序阶段"};
        card.append(element("p", family[metric.window_type] || "", "asset-meta"));
      }
      const use = element("button", "使用此指标");
      use.type = "button";
      use.disabled = metric.status === "retired";
      use.addEventListener("click", () => {
        resetFollowUp();
        showError("");
        window.xiaoxiExecution?.focusConversation();
        showParameterForm(metric);
      });
      card.append(use);
      return card;
    };
    const examples = ["category_gmv", "dau", "browse_order_funnel"]
      .map((id) => catalog.metrics.find((metric) => metric.metric_id === id && metric.status !== "retired"))
      .filter(Boolean);
    const featured = [...new Set([...examples, ...catalog.metrics])].slice(0, 3);
    const others = catalog.metrics.filter((metric) => !featured.includes(metric));
    for (const metric of catalog.metrics) guideMetrics.set(metric.metric_id, metric);
    byId("assets").replaceChildren(...featured.map(metricCard));
    byId("assets-more").replaceChildren(...others.map(metricCard));
    show("asset-toggle", others.length > 0);
    if (catalog.metrics.length === 0) byId("assets").append(element("p", "Catalog 暂无指标。", "muted"));
    show("catalog-notice", false);
    show("overview-data", true);
    if (displayedRun?.status === "waiting_for_input") {
      clearParameters();
      showWaiting(displayedRun, displayedRun.steps.find(({name}) => name === "parse")?.detail);
    }
  } catch {
    byId("environment").textContent = "数据源状态未知";
    byId("catalog-notice").textContent = "暂时无法读取 Catalog。";
  }
}

async function loadSparkWorkflows() {
  show("spark-workflows", true);
  const target = byId("spark-workflow-details");
  target.textContent = "读取运行记录…";
  try {
    const response = await fetch("/api/spark/workflows");
    if (!response.ok) throw new Error();
    const data = await response.json();
    target.replaceChildren(...data.workflows.map((workflow) => {
      const section = element("section");
      const state = {SUCCESS: "成功", FAILURE: "失败"}[workflow.state] || workflow.state;
      section.append(element("h3", "工作流 #" + workflow.instance_id + " · " + state));
      for (const task of workflow.tasks) {
        const step = element("details");
        const application = task.spark?.spark_application_id || "无 Spark application ID";
        step.append(element("summary", task.name.toUpperCase() + " · " +
          (task.exit_code === 0 ? "成功" : "失败") + " · " + application));
        step.append(element("p", "运行 " + task.run_id + " · 退出码 " + task.exit_code));
        for (const output of task.outputs) {
          step.append(element("h4", output.table + " · " + output.total_rows + " 行"));
          step.append(window.xiaoxiWorkspace.linkText(element("pre"), output.sql));
        }
        section.append(step);
      }
      return section;
    }));
  } catch {
    target.textContent = "暂时无法核对 Spark 工作流记录。";
  }
}

const cards = new Map();
let cardTicker = null;

function traceSteps(run) {
  const flatten = (steps) => steps.flatMap((step) => [step, ...flatten(step.phases || [])]);
  return flatten(run.steps);
}

function rangeText(window, singleDay = null) {
  if (singleDay || !window) return singleDay;
  if (window.start_date === window.end_date) return window.start_date;
  return window.start_date + " 至 " + window.end_date + "（不含结束日）";
}

function dimensionName(value) {
  return {category_id: "商品分类 (category_id)", dt: "业务日期 (dt)"}[value] || value;
}

function categoryFilterText(filters) {
  return filters?.length ? filters.map(({value}) => "商品分类编号 = " + value).join("、") : null;
}

function cardEvidence(body, step) {
  body.replaceChildren();
  const facts = step.detail || {};
  const fields = [];
  const add = (label, value) => {
    if (value !== undefined && value !== null) fields.push([label, value]);
  };
  const plan = facts.plan;
  const metric = facts.metric || plan?.metric;
  if (step.name.startsWith("workspace_")) {
    add("工具参数", facts.arguments ? JSON.stringify(facts.arguments) : null);
    add("证据来源", facts.report?.origin || facts.workflow?.source);
    add("检查记录", facts.report?.check_id);
    if (facts.report?.sql?.length) body.append(window.xiaoxiWorkspace.linkText(element("pre"), facts.report.sql.join("\n\n")));
    if (facts.report?.processing_sql) body.append(element("p", "实际 Spark 加工 SQL"),
      window.xiaoxiWorkspace.linkText(element("pre"), facts.report.processing_sql));
    if (facts.log?.log) body.append(element("pre", facts.log.log));
  } else if (step.name === "parse") {
    add("原问题", facts.question);
    add("血缘对象", facts.resolved_subject);
    add("指标", facts.metric_id);
    add("指标版本", facts.metric_version);
    add("业务时间", rangeText(facts.time_range, facts.business_date));
    add("筛选", categoryFilterText(facts.filters));
    add("维度", dimensionName(facts.dimension));
    add("后续工具", facts.tools?.join("、") || null);
    if (facts.tool_goals?.length) add("工具用途", facts.tool_goals.map((goal) => goalLabels[goal] || goal).join("、"));
    add("待补充", facts.clarification_prompt || facts.message);
  } else if (metric) {
    add("指标", metric.name + " · " + metric.metric_id);
    add("版本与状态", metric.version + " · " + (labels[metric.status] || metric.status));
    add("来源字段", metric.output.table + "." + metric.output.name);
    add("口径", metric.definition);
  } else {
    add("目标表", facts.table);
    add("字段", facts.columns?.join(", "));
    add("目标分区", rangeText(facts.time_range, facts.business_date));
    add("只读核验", facts.read_only_verified === true ? "已通过" : null);
    add("核验身份", facts.verified_user);
    if (typeof facts.partition_exists === "boolean") add("分区检查结果", facts.partition_exists ? "存在" : "不存在");
    add("Hive query_id", facts.query_id);
    add("返回行数", facts.row_count);
    if (facts.truncated === true) add("结果范围", "已截断");
  }
  if (plan) {
    add("执行表", plan.fact_table);
    add("查询粒度", plan.fact_grain.join(" × "));
    add("分组维度", plan.request.dimensions.map(({table, name}) => table + "." + name).join("、"));
    add("业务时间", rangeText(plan.request.time_range));
    add("筛选", categoryFilterText(plan.request.filters));
    add("数据源", facts.execution_context?.data_source_id);
    if (plan.companion_metrics?.length) {
      add("同表指标", [plan.metric, ...plan.companion_metrics].map((item) => item.name + " " + item.version).join("、"));
    }
    add("执行关联", plan.joins.length ? plan.joins.map((join) => join.relation_id).join("、") : "直接查询 ADS");
    add("只读核验", facts.read_only_verified === true ? "已通过" : null);
    add("核验身份", facts.verified_user);
  }
  if (facts.provider_requested) {
    add("请求的工具", facts.tool_name);
    add("参数摘要", toolArguments(facts.arguments));
    add("工具返回", facts.observation_summary);
  }
  if (step.name === "llm_decision") add("请求的工具", facts.requested_tools?.join("、") || null);
  if (facts.next_action) add("后续", {
    tools: "执行已请求的工具", model_observation: "将结果交回模型", stop: "本轮模型决策结束",
  }[facts.next_action]);
  if (facts.error) add("错误", facts.error.message || facts.error);
  add("关联校验", facts.relationships?.map(({relationship, scoped_observations}) =>
    relationship.relation_id + " · " + relationship.cardinality + " · 当前源证据 " + scoped_observations.length).join("、") || null);
  const formatTime = (time) => time ? new Date(time).toLocaleString("zh-CN", {timeZone: "Asia/Shanghai", hour12: false}) : null;
  add("步骤状态", labels[step.status] || step.status);
  add("工具", step.tool_name);
  add("目标资产", step.target_asset);
  add("参数摘要", step.input_summary && Object.keys(step.input_summary).length && !facts.provider_requested ?
    JSON.stringify(step.input_summary) : null);
  add("回执摘要", typeof step.output_summary === "string" ? step.output_summary : null);
  add("关联证据", step.evidence_refs?.join("、") || null);
  add("错误代码", step.error_code);
  add("计划预览运行", facts.preview_run_id);
  add("开始时间", formatTime(step.started_at));
  add("完成时间", formatTime(step.finished_at));
  if (typeof step.elapsed_ms === "number") add("执行耗时", displayDuration(step.elapsed_ms));
  if (fields.length) {
    const details = element("dl", null, "details-list");
    for (const [key, value] of fields) details.append(element("dt", key),
      window.xiaoxiWorkspace.linkText(element("dd"), String(value)));
    body.append(details);
  }
  const sql = facts.sql || facts.partition_sql || facts.preview_sql || (step.status === "running" ? facts.prepared_sql : null);
  if (sql) {
    const sqlLabel = facts.sql ? "实际执行的 SELECT" : facts.partition_sql ? "分区检查 SQL" : "编译预览";
    body.append(element("p", sqlLabel, "muted"), window.xiaoxiWorkspace.linkText(element("pre"), sql));
  }
  if (plan?.warnings?.length) {
    const list = element("ul", null, "record-list");
    for (const warning of plan.warnings) list.append(element("li", warning));
    body.append(list);
  }
  const evidenceItems = facts.evidence || plan?.evidence;
  if (evidenceItems?.length) {
    const list = element("ul", null, "record-list");
    for (const {source, evidence} of evidenceItems) {
      list.append(element("li", source.path + ":" + evidence.start_line + "–" + evidence.end_line + " · " + evidence.note));
    }
    body.append(list);
  }
  const relations = facts.lineage?.tables;
  if (relations?.length) {
    const list = element("ul", null, "record-list");
    for (const relation of relations) {
      list.append(window.xiaoxiWorkspace.linkText(element("li"),
        relation.source + " → " + relation.target + " · " + (labels[relation.status] || relation.status) +
        (relation.origin === "manual" ? " · 人工登记" : "")));
    }
    body.append(list);
  }
  const fieldLineage = facts.lineage?.fields;
  if (fieldLineage?.length) {
    const disclosure = element("details");
    disclosure.append(element("summary", "字段血缘"));
    const list = element("ul", null, "record-list");
    for (const relation of fieldLineage) {
      const target = relation.target.table + "." + relation.target.name;
      const formula = relation.expression ? " ← " + relation.expression : "";
      list.append(window.xiaoxiWorkspace.linkText(element("li"), target + formula + " · " + (labels[relation.status] || relation.status)));
    }
    disclosure.append(list);
    body.append(disclosure);
  }
  if (!body.childElementCount) {
    body.append(element("p", step.status === "running" ? "等待本步记录。" : "此步骤已记录状态与时间。", "muted"));
  }
}

function tickCards() {
  let active = false;
  const timerAllowed = !document.hidden && byId("run-progress").dataset.offline !== "true";
  for (const {step, timing} of cards.values()) {
    if (step.status !== "running") {
      timing.textContent = typeof step.elapsed_ms === "number" ? displayDuration(step.elapsed_ms) : "";
    } else {
      active = true;
      if (timerAllowed && step.started_at) {
        const elapsed = Math.max(0, Math.floor((Date.now() - Date.parse(step.started_at)) / 1000));
        if (Number.isFinite(elapsed)) timing.textContent = "已等待 " + elapsed + " 秒";
      }
    }
  }
  if (active && timerAllowed && cardTicker === null) cardTicker = setInterval(tickCards, 1000);
  if ((!active || !timerAllowed) && cardTicker !== null) {
    clearInterval(cardTicker);
    cardTicker = null;
  }
}

function cardSummary(step) {
  const facts = step.detail || {};
  if (step.status === "running") return "";
  if (facts.error) return facts.error.message || facts.error;
  if (facts.observation_summary) return facts.observation_summary;
  if (step.name === "llm_decision") return facts.requested_tools?.join("、") || "本轮模型决策结束";
  if (facts.metric) return facts.metric.name + " · " + facts.metric.version + " · " +
    (labels[facts.metric.status] || facts.metric.status);
  if (typeof facts.partition_exists === "boolean") return facts.partition_exists ? "目标分区存在" : "目标分区不存在";
  if (typeof facts.row_count === "number") return "返回 " + facts.row_count + " 行" + (facts.truncated ? " · 已截断" : "");
  if (facts.read_only_verified === true) return "只读核验通过";
  return facts.clarification_prompt || facts.message || facts.business_date || "";
}

function upsertCard(step, animate = false, target = byId("step-cards"), index = cards) {
  let card = index.get(step.step_id);
  if (card && card.step.status !== "running" && step.status === "running") return;
  if (!card) {
    const node = element("article", null, "step-card");
    node.dataset.stepId = step.step_id;
    if (animate) node.classList.add("step-card-enter");
    const head = element("div", null, "timeline-step-head");
    const label = names[step.name] || step.name;
    const title = element("button", null, "timeline-step-title");
    title.type = "button";
    title.setAttribute("aria-label", label);
    const note = element("span", null, "timeline-step-note");
    title.append(element("span", label), note);
    title.setAttribute("aria-controls", "workspace-inspector");
    const timing = element("span", null, "step-card-time");
    const badge = element("span");
    const outcome = element("span");
    head.append(element("span", null, "progress-dot"), title, badge, outcome, timing);
    const children = element("div", null, "step-cards timeline-children");
    children.hidden = true;
    node.append(head, children);
    card = {node, title, timing, badge, outcome, note, children};
    title.onclick = () => {
      const receipt = card.step;
      const target = receipt.resources?.[0] || {type:"run.step", id:receipt.step_id, tab:"step"};
      window.xiaoxiExecution.open({...target, run:receipt.run_id, step:receipt.step_id});
    };
    index.set(step.step_id, card);
  }
  const parent = index.get(step.parent_step_id);
  const container = parent?.children || target;
  if (card.node.parentNode !== container) container.append(card.node);
  if (parent) parent.children.hidden = false;
  const signature = JSON.stringify([step.status, step.detail, step.resources]);
  if (card.signature !== signature) {
    const summary = cardSummary(step);
    card.note.textContent = summary;
    card.note.hidden = !summary;
    card.signature = signature;
  }
  card.step = step;
  card.node.dataset.status = step.status;
  card.title.setAttribute("aria-pressed", String(window.xiaoxiExecution?.selectedStep === step.step_id));
  applyStatus(card.badge, step.status);
  const failingResource = ["FAILURE", "KILL"].includes(step.resource_status);
  card.outcome.hidden = !failingResource;
  if (failingResource) applyStatus(card.outcome, "execution_error", step.resource_status === "KILL" ? "任务终止" : "调度失败");
  if (index === cards) {
    show("step-cards", true);
    byId("progress-stage").textContent = (names[step.name] || step.name) + " · " + (labels[step.status] || step.status);
    tickCards();
  } else {
    card.timing.textContent = typeof step.elapsed_ms === "number" ? displayDuration(step.elapsed_ms) : "";
  }
}

function restoreCards(run) {
  const steps = traceSteps(run);
  const ids = new Set(steps.map((step) => step.step_id));
  for (const [id, card] of cards) {
    if (!ids.has(id)) {
      card.node.remove();
      cards.delete(id);
    }
  }
  for (const step of steps) upsertCard(step);
  show("step-cards", steps.length > 0);
  if (!steps.length) byId("progress-stage").textContent = "等待执行";
  tickCards();
}

let linkedPreviewRun = null;
async function showLinkedPreview(preview, execution) {
  const host = byId("linked-preview");
  if (linkedPreviewRun === preview) return;
  linkedPreviewRun = preview;
  host.replaceChildren();
  show("linked-preview", !!preview);
  if (!preview) return;
  try {
    const response = await fetch("/api/runs/" + encodeURIComponent(preview));
    if (!response.ok) throw new Error("无法读取关联的计划预览记录。");
    const run = await response.json();
    if (currentId !== execution || preview !== linkedPreviewRun) return;
    const section = element("details", null, "timeline-preview");
    section.open = true;
    const steps = element("div", null, "step-cards");
    section.append(element("summary", "已确认的计划预览"), steps);
    host.replaceChildren(section);
    const index = new Map();
    for (const step of traceSteps(run)) upsertCard(step, false, steps, index);
  } catch (error) {
    if (preview === linkedPreviewRun && currentId === execution) host.textContent = error.message;
  }
}

document.addEventListener("visibilitychange", tickCards);

const activityLabels = {
  dau: "日活跃用户数", pv_1d: "页面浏览量", active_users_consecutive_nd: "连续活跃",
  active_users_rolling_nd: "滚动活跃", active_users_cumulative_td: "累计活跃",
  cohort_retention: "首次观察用户留存", cohort_consecutive: "首次观察用户连续留存",
  browse_order_funnel: "浏览至下单行为漏斗",
};

function displayDuration(milliseconds) {
  return milliseconds >= 1000 ? (milliseconds / 1000).toFixed(2) + " s" : milliseconds.toFixed(1) + " ms";
}

function renderResult(run, result, observed) {
  document.querySelector(".result-panel").dataset.active = String(run.status === "running");
  applyStatus(byId("query-status"), run.status === "running" ? "running" : result?.status || run.status);
  show("query-status", true);
  const summary = byId("result-message");
  const failed = observed.toReversed().find((item) => failures.has(item.status) && item.name !== "query");
  const cause = result?.error?.message || run.message || "";
  summary.textContent = failed ? (names[failed.name] || failed.name) + " · " + cause : cause;
  summary.dataset.kind = failures.has(run.status) ? "error" : "notice";
  show("result-message", !["running", "clarification", "waiting_for_input", "ready_to_execute"].includes(run.status) &&
    !!cause && (result?.status !== "success"));
}

function renderAnswer(run, result) {
  const target = byId("agent-answer");
  const parts = [];
  const parsed = run.steps.find(({name}) => name === "parse")?.detail;
  const clarification = ["clarification", "model_error"].includes(run.status) && parsed?.status === "clarification"
    ? parsed.clarification_prompt || (run.status === "clarification" ? run.message : null) : null;
  if (clarification) {
    target.replaceChildren(element("p", clarification));
    show("agent-answer", true);
    return;
  }
  const last = run.steps.findLast(({name, detail}) => name !== "plan" && (detail?.answer || detail?.tables?.length || detail?.history_run_id));
  for (const step of last ? [last] : []) {
    const data = step.detail;
    if (!data || (!data.answer && !data.tables?.length && !data.history_run_id)) continue;
    const block = element("article");
    if (data.answer) {
      if (step.name === "llm_answer") block.append(element("p", "小犀根据执行记录整理", "muted"));
      for (const paragraph of data.answer.split("\n\n")) block.append(window.xiaoxiWorkspace.linkText(element("p"), paragraph));
    }
    if (data.latest_partition) {
      block.append(element("p", "最近登记分区 " + data.latest_partition.date, "muted"));
    }
    if (data.schema?.length) {
      const schema = element("details");
      schema.append(element("summary", "查看字段"));
      const fields = element("ul", null, "record-list");
      for (const field of data.schema) fields.append(element("li", field.name + " · " + field.hive_type));
      schema.append(fields);
      block.append(schema);
    }
    if (data.report?.rules?.length) {
      const ruleNames = {row_count:"行数", partition:"分区覆盖", schema:"字段结构", null_keys:"粒度键空值",
                         duplicate_rows:"粒度重复行"};
      const ruleStates = {observed:"已记录", passed:"通过", failed:"异常", unchecked:"未检查", no_rows:"视图无行"};
      const checks = element("ul", null, "record-list");
      for (const rule of data.report.rules) {
        const value = ["row_count","null_keys","duplicate_rows"].includes(rule.id) && typeof rule.actual === "number"
          ? " · " + rule.actual : "";
        checks.append(element("li", (ruleNames[rule.id] || rule.id) + " · " + (ruleStates[rule.status] || rule.status) + value));
      }
      block.append(checks);
    }
    if (data.links?.length) {
      const row = element("div", null, "workspace-links");
      for (const link of data.links) {
        if (typeof link.href !== "string" || !link.href.startsWith("/workspace/")) continue;
        const anchor = element("a", link.label); anchor.href = link.href; row.append(anchor);
      }
      block.append(row);
    }
    if (data.history_run_id) {
      const previous = element("a", "打开原运行", "run-code");
      previous.href = "?run_id=" + encodeURIComponent(data.history_run_id);
      const reference = element("p");
      reference.append(previous);
      block.append(reference);
    }
    if (data.tables?.length) {
      const details = element("details");
      details.append(element("summary", "登记表及字段"));
      const listed = element("ul", null, "record-list");
      for (const table of data.tables) {
        const name = table.name + " · " + table.layer + " · " + (table.grain || "");
        listed.append(window.xiaoxiWorkspace.linkText(element("li"), data.tables.length === 1
          ? name + " · " + table.columns.map(({name, hive_type}) => name + " " + hive_type).join("、") : name));
      }
      details.append(listed);
      block.append(details);
    }
    parts.push(block);
  }
  const lineageStep = run.steps.findLast((step) => step.name === "lineage" && step.status === "success" && step.detail?.lineage);
  if (lineageStep) {
    const section = element("section", null, "chat-lineage");
    const data = lineageStep.detail;
    const asset = data.asset || data.metric?.output?.table || lineageStep.target_asset;
    section.append(window.xiaoxiExecution.lineageGraph(data.lineage, asset));
    const view = element("button", "查看字段与血缘证据");
    view.type = "button";
    view.onclick = () => window.xiaoxiExecution.open({
      type: "query.lineage", id: lineageStep.step_id, step: lineageStep.step_id, run: run.run_id, tab: "lineage",
    });
    section.append(view);
    parts.push(section);
  }
  if (result?.status === "success" && result.rows.length) {
    const actual = element("section");
    actual.append(element("p", (selectedSource === "xiaoxi-demo-sqlite" ? "SQLite 返回 " : "Hive 返回 ") + result.rows.length + " 行" +
      (result.truncated ? "（已截断）" : "") + " · " + displayDuration(result.elapsed_ms), "muted"));
    const query = run.steps.findLast((step) => step.name === "query");
    chartAndResult(actual, result, query?.target_asset);
    parts.push(actual);
  }
  target.replaceChildren(...parts);
  show("agent-answer", parts.length > 0);
  if (parts.length && !result) show("result-message", false);
}

function renderContext(run) {
  const available = run.status !== "running" && run.steps.some((step) => step.name === "parse");
  const sameSource = !selectedSource || selectedSource === run.data_source_id;
  followUpTo = available && sameSource && activeBranch === run.run_id ? run.run_id : null;
  show("resume-context", available && sameSource && !followUpTo);
  show("new-question", !!followUpTo);
  const intent = run.steps.find((step) => step.name === "parse")?.detail;
  const context = [rangeText(intent?.time_range, intent?.business_date), categoryFilterText(intent?.filters)]
    .filter(Boolean).join(" · ");
  const hint = followUpTo ? "继续当前对话" + (context ? " · " + context : "") : "";
  byId("hint").textContent = hint;
  show("hint", !!hint);
}

function traceLabel(run, steps) {
  const elapsed = Date.parse(run.finished_at) - Date.parse(run.started_at);
  return "执行过程 · " + steps + " 步" +
    (Number.isFinite(elapsed) && elapsed >= 0 ? " · " + displayDuration(elapsed) : "");
}

function historyTrace(turn) {
  const trace = element("details", null, "chat-trace");
  const summary = element("summary", "执行过程");
  const body = element("div", null, "chat-trace-content");
  const link = element("a", "打开原运行", "run-code");
  link.href = "?run_id=" + encodeURIComponent(turn.run_id);
  const steps = element("div", null, "step-cards");
  const index = new Map();
  let loaded = false;
  body.append(link, steps);
  trace.append(summary, body);
  trace.addEventListener("toggle", async () => {
    if (!trace.open || loaded) return;
    loaded = true;
    steps.textContent = "正在读取执行记录…";
    try {
      const response = await fetch("/api/runs/" + encodeURIComponent(turn.run_id));
      if (!response.ok) throw new Error();
      const run = await response.json();
      steps.replaceChildren();
      const observed = traceSteps(run);
      summary.textContent = traceLabel(run, observed.length);
      for (const step of observed) upsertCard(step, false, steps, index);
    } catch {
      loaded = false;
      steps.textContent = "暂时无法读取。收起后可再试。";
    }
  });
  return trace;
}

async function loadConversation(runId) {
  const list = byId("conversation-turns");
  if (list.dataset.runId === runId) return;
  try {
    const response = await fetch("/api/runs/" + encodeURIComponent(runId) + "/conversation");
    if (!response.ok || runId !== currentId) return;
    const {turns} = await response.json();
    if (runId !== currentId || list.dataset.runId === runId) return;
    const previous = turns.filter((turn) => turn.run_id !== runId);
    list.replaceChildren(...previous.map((turn) => {
      const item = element("li", null, "chat-turn");
      const question = element("div", null, "chat-user");
      const answer = element("div", null, "chat-assistant");
      question.append(element("strong", "你"), element("p", turn.question));
      answer.append(element("strong", "小犀"), historyTrace(turn));
      if (turn.answer || turn.message) answer.append(window.xiaoxiWorkspace.linkText(
        element("p", null, "chat-history-answer"),
        turn.status === "success" ? turn.answer || turn.message : turn.message || turn.answer));
      item.append(question, answer);
      return item;
    }));
    list.dataset.runId = runId;
    show("conversation-history", previous.length > 0);
    if (displayedRun?.status === "running" && previous.length) {
      byId("run-request").scrollIntoView({block: "nearest"});
    }
  } catch {
    // Conversation recovery can retry on the next run state update.
  }
}

function toolArguments(args) {
  if (!args) return null;
  return JSON.stringify(Object.hasOwn(args, "plan_id") ? {...args, plan_id: "[本轮计划]"} : args);
}

function renderEvaluationTrace(run) {
  const decisions = run.steps.filter(({name}) => name === "llm_decision");
  const attempts = run.steps.filter(({detail}) => detail?.provider_requested);
  show("evaluation-trace", decisions.length > 0);
  if (!decisions.length) return;
  const requested = decisions.reduce((total, {detail}) => total + (detail?.requested_tools?.length || 0), 0);
  const duration = run.finished_at ? Date.parse(run.finished_at) - Date.parse(run.started_at) : null;
  const count = attempts.some(({detail}) => !detail.backend) ? "旧记录未采集后端次数" :
    "后端执行 " + attempts.filter(({detail}) => detail.backend === "executed").length + " 次";
  const summary = ["模型请求 " + requested + " 次", count];
  if (Number.isFinite(duration)) summary.push("本轮 " + displayDuration(duration));
  byId("eval-summary").textContent = summary.join(" · ");
  const backend = {executed: "已调用处理函数", blocked: "执行前拦截", reused: "复用已有回执"};
  const rounds = decisions.map((decision, index) => {
    const item = element("li");
    const detail = decision.detail || {};
    const names = detail.requested_tools || [];
    item.append(element("strong", "第 " + (index + 1) + " 轮 · " + (detail.model || "模型")));
    item.append(element("div", names.length ? "模型请求 " + names.join("、") : "无工具请求 · " +
      (labels[decision.status] || decision.status), "muted"));
    if (detail.final_only) item.append(element("div", "生成最终回答 · 已停止调用工具", "muted"));
    if (detail.observed_tool_call_ids?.length) {
      item.append(element("div", "本轮请求携带 " + detail.observed_tool_call_ids.length + " 份工具回执", "muted"));
    }
    if (decision.elapsed_ms != null) item.append(element("div", displayDuration(decision.elapsed_ms), "muted"));
    const associated = attempts.filter((step) => step.detail.decision_id === decision.step_id);
    const results = element("ul", null, "record-list");
    for (const {detail: tool, status} of associated) {
      const line = element("li", tool.tool_name + " · " + (backend[tool.backend] || "等待执行") +
        " · " + (labels[status] || status));
      const args = toolArguments(tool.arguments);
      if (args) line.append(element("pre", args));
      if (tool.observation_summary) line.append(element("div", tool.observation_summary, "muted"));
      results.append(line);
    }
    if (associated.length) item.append(results);
    return item;
  });
  byId("eval-rounds").replaceChildren(...rounds);
  const answer = run.steps.findLast(({name}) => name === "llm_answer")?.detail?.answer;
  byId("eval-answer").textContent = answer ? "最终回答" + String.fromCharCode(10) + answer : "";
  show("eval-answer", !!answer);
}

function renderRun(run) {
  const newTurn = displayedRun?.run_id !== run.run_id;
  displayedRun = run;
  document.querySelector(".result-panel").hidden = false;
  show("chat-empty", false);
  const observed = traceSteps(run);
  const read = (kind) => run.steps.findLast((step) => step.name === kind)?.detail;
  show("run-progress", run.status === "running");
  byId("submit").disabled = run.status === "running";
  byId("preview-query").disabled = run.status === "running";
  if (newTurn) byId("run-execution").open = run.status === "running";
  byId("trace-summary").textContent = traceLabel(run, observed.length);
  if (newTurn) byId("progress-stage").textContent = "正在接收请求…";
  show("run-request", true);
  byId("recorded-question").textContent = run.question;
  const runLink = byId("run-link");
  runLink.href = "?run_id=" + encodeURIComponent(run.run_id);
  runLink.textContent = run.run_id;
  restoreCards(run);
  showLinkedPreview(read("review_confirmed")?.preview_run_id || null, run.run_id);
  const result = read("query")?.status ? read("query") : null;
  renderResult(run, result, observed);
  renderReview(run, read("plan"));
  if (run.status === "waiting_for_input") showWaiting(run, read("parse"));
  renderAnswer(run, result);
  renderEvaluationTrace(run);
  renderContext(run);
  loadConversation(run.run_id);
  window.xiaoxiExecution?.refresh(run);
}

async function watch(runId, initial) {
  if (source) { source.close(); source = null; }
  currentId = runId;
  cards.clear();
  byId("step-cards").replaceChildren();
  show("step-cards", false);
  delete byId("run-progress").dataset.offline;
  tickCards();
  show("stream-notice", false);
  if (initial) renderRun(initial);
  let sequence = 0;
  let lastEventId = 0;

  async function update() {
    const request = ++sequence;
    const beforeEvent = lastEventId;
    const response = await fetch("/api/runs/" + encodeURIComponent(runId));
    if (!response.ok) throw new Error("无法读取这次运行。");
    const run = await response.json();
    if (currentId !== runId || request !== sequence) return;
    if (run.status === "running" && beforeEvent !== lastEventId) return run.status;
    renderRun(run);
    if (run.status !== "running") {
      source?.close();
      source = null;
      show("stream-notice", false);
    }
    return run.status;
  }

  try {
    if (!initial) {
      const status = await update();
      if (status !== "running" || currentId !== runId) return;
    }
    const stream = new EventSource("/api/runs/" + encodeURIComponent(runId) + "/events");
    source = stream;
    function refresh() {
      update().catch((error) => {
        if (currentId === runId) showError(error.message);
      });
    }
    stream.onmessage = ({data}) => {
      if (source !== stream) return;
      const event = JSON.parse(data);
      if (event.run_id !== runId || event.event_id <= lastEventId) return;
      lastEventId = event.event_id;
      const step = event.step;
      if (step) {
        upsertCard(step, step.status === "running");
        byId("trace-summary").textContent = traceLabel(displayedRun, cards.size);
        window.xiaoxiExecution?.updateStep(step);
        if (step.name === "review_confirmed" && step.detail?.preview_run_id) showLinkedPreview(step.detail.preview_run_id, runId);
      }
      if (event.kind === "run_finished") {
        stream.close();
        source = null;
        refresh();
      }
    };
    stream.onopen = () => {
      if (source !== stream) return;
      delete byId("run-progress").dataset.offline;
      show("stream-notice", false);
      tickCards();
    };
    stream.onerror = () => {
      if (source !== stream) return;
      byId("run-progress").dataset.offline = "true";
      tickCards();
      byId("stream-notice").textContent = "执行事件连接中断，正在恢复。";
      show("stream-notice", true);
      refresh();
    };
  } catch (error) {
    if (currentId === runId) showError(error.message);
  }
}

byId("asset-toggle").addEventListener("click", (event) => {
  const expanded = byId("assets-more").hidden;
  show("assets-more", expanded);
  event.currentTarget.setAttribute("aria-expanded", String(expanded));
  event.currentTarget.textContent = expanded ? "收起" : "展示全部";
});

byId("example").addEventListener("click", () => {
  clearParameters();
  resetFollowUp();
  focusQuestion(example);
});
byId("new-question").addEventListener("click", () => {
  clearParameters();
  resetFollowUp();
  focusQuestion("");
});
byId("resume-context").addEventListener("click", () => {
  if (!displayedRun) return;
  activeBranch = displayedRun.run_id;
  sessionStorage.setItem("xiaoxi-active-turn", activeBranch);
  renderContext(displayedRun);
  byId("question").focus();
});
byId("question").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  if (!byId("submit").disabled) byId("question-form").requestSubmit(byId("submit"));
});
byId("question-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const question = byId("question").value.trim();
  if (!question) {
    byId("question").focus();
    return;
  }
  const review = event.submitter?.id === "preview-query" || (followUpTo && displayedRun?.status === "waiting_for_input");
  submitWarehouse({question, ...(review ? {review_query: true} : {conversational: true}), ...(followUpTo ? {follow_up_to: followUpTo} : {})});
});

let requestPending = false;
async function submitWarehouse(body) {
  if (requestPending || displayedRun?.status === "running") return;
  requestPending = true;
  showError("");
  const input = byId("question");
  if (window.xiaoxiWorkspace.context) body.context_table = window.xiaoxiWorkspace.context;
  byId("submit").disabled = true;
  byId("preview-query").disabled = true;
  try {
    const response = await fetch("/api/runs", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(typeof payload.detail === "string" ? payload.detail : "提交失败，请检查问题后重试。");
    }
    const { run_id, status } = await response.json();
    const params = new URLSearchParams({run_id});
    if (window.xiaoxiWorkspace.context) params.set("table", window.xiaoxiWorkspace.context);
    history.replaceState(null, "", "/workspace/agent?" + params);
    window.xiaoxiExecution?.newRun();
    activeBranch = run_id;
    sessionStorage.setItem("xiaoxi-active-turn", run_id);
    input.value = "";
    clearParameters();
    await watch(run_id, { run_id, status, question: body.question, steps: [] });
  } catch (error) {
    showError(error.message);
  } finally {
    requestPending = false;
    byId("submit").disabled = displayedRun?.status === "running";
    byId("preview-query").disabled = displayedRun?.status === "running";
  }
}

loadOverview();
const fromUrl = new URLSearchParams(location.search).get("run_id");
if (fromUrl) watch(fromUrl);
document.addEventListener("workspace-assets-ready", () => {
  if (!displayedRun) return;
  byId("query-review").dataset.runId = "";
  renderRun(displayedRun);
});
