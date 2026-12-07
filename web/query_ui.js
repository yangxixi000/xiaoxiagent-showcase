"use strict";

const guideMetrics = new Map();
let parameterRun = null;

const windowLabels = {
  active_users_consecutive_nd: "连续",
  active_users_rolling_nd: "滚动",
};

function nextBusinessDay(day, offset) {
  const date = new Date(day + "T00:00:00Z");
  date.setUTCDate(date.getUTCDate() + offset);
  return date.toISOString().slice(0, 10);
}

function inputField(label, attributes) {
  const wrapper = element("label", null, "query-field");
  const control = element("input");
  Object.assign(control, attributes);
  wrapper.append(element("span", label), control);
  return {wrapper, control};
}

function clearParameters() {
  const panel = byId("query-parameters");
  panel.replaceChildren();
  delete panel.dataset.metric;
  show("query-parameters", false);
  parameterRun = null;
}

function guidedQuestion(metric, start, end, windowSize, category) {
  const dates = end && end !== start ? start + " 到 " + end : start;
  const metricText = windowLabels[metric.metric_id] ? windowLabels[metric.metric_id] + windowSize + "日活跃用户数" :
    ({dau: "DAU", pv_1d: "PV", cohort_retention: "首次观察活跃留存",
      cohort_consecutive: "首次观察活跃连续留存"})[metric.metric_id] || metric.name;
  const version = metric.family === "user_activity" ? "" : " " + metric.version;
  return "查询 " + dates + " " + metricText + version + (category === "" ? "" : "，只看分类 " + category);
}

function showParameterForm(metric, {parent = null, intent = null, message = ""} = {}) {
  const panel = byId("query-parameters");
  if (!parent && !parameterRun && metric && panel.dataset.metric === metric.metric_id && panel.querySelector("form")) {
    panel.querySelector('input[type="date"]').focus();
    return;
  }
  panel.replaceChildren();
  panel.dataset.metric = metric?.metric_id || "";
  show("query-parameters", true);
  parameterRun = parent;
  const start = inputField("业务开始日", {type: "date", required: true, value: intent?.time_range?.start_date || ""});
  const end = inputField("业务结束日（含当天）", {type: "date", value: intent?.time_range?.end_date ?
    nextBusinessDay(intent.time_range.end_date, -1) : ""});
  const size = inputField("观察窗口（天）", {type: "number", min: 1, max: 31, required: true,
    value: intent?.activity_options?.window_size ?? ""});
  const category = inputField("商品分类编号（选填）", {
    type: "number", step: 1, min: -2147483648, max: 2147483647, value: intent?.filters?.[0]?.value ?? "",
  });
  const heading = element("h2", metric ? "补全参数 · " + metric.name : "补全查询参数");
  const form = element("form", null, "query-parameter-form");
  const fields = element("div", null, "query-fields");
  const choice = element("select");
  if (!metric) {
    const label = element("label", null, "query-field");
    label.append(element("span", "指标"), choice);
    choice.required = true;
    const empty = element("option", "请选择指标");
    empty.value = "";
    choice.append(empty);
    for (const [id, value] of guideMetrics) {
      if (value.status === "retired") continue;
      const option = element("option", value.name);
      option.value = id;
      choice.append(option);
    }
    fields.append(label);
  }
  fields.append(start.wrapper, end.wrapper, size.wrapper, category.wrapper);
  const actions = element("div", null, "actions");
  const preview = element("button", "预览查询计划");
  preview.type = "submit";
  const cancel = element("button", "取消");
  cancel.type = "button";
  cancel.onclick = clearParameters;
  actions.append(preview, cancel);
  form.append(fields, actions);
  panel.append(heading, element("p", message || "先选择业务日期，再查看将要执行的计划。", "muted"), form);
  const chosen = () => metric || guideMetrics.get(choice.value);
  function sync() {
    const selected = chosen();
    const isWindow = !!windowLabels[selected?.metric_id];
    const requiresRange = ["cumulative", "observed_cohort"].includes(selected?.window_type);
    size.wrapper.hidden = !isWindow;
    size.control.disabled = !isWindow;
    end.wrapper.hidden = isWindow;
    end.control.disabled = isWindow;
    end.control.required = requiresRange;
    category.wrapper.hidden = !selected?.category_filter || !!parent;
    category.control.disabled = category.wrapper.hidden;
    end.control.min = start.control.value;
  }
  choice.onchange = sync;
  start.control.onchange = sync;
  sync();
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const selected = chosen();
    if (!selected) return;
    const first = start.control.value;
    const last = !end.control.disabled && end.control.value ? end.control.value : first;
    if (end.control.required && first === last) {
      showError("该指标需要起止不同的两个业务日期。");
      return;
    }
    const dates = first === last ? first : first + " 到 " + last;
    // A date-only follow-up lets the existing parser retain filters and multiple selected metrics.
    const dateOnly = parent && metric && !intent?.unresolved_qualifier && (size.control.disabled ||
      Number(size.control.value) === intent?.activity_options?.window_size);
    const question = dateOnly ? "改到 " + dates : guidedQuestion(selected, first, last, size.control.value,
      category.control.disabled ? (selected.category_filter ? intent?.filters?.[0]?.value ?? "" : "") : category.control.value);
    submitWarehouse({question, review_query: true, ...(dateOnly ? {follow_up_to: parent} : {})});
  });
  if (!parent) start.control.focus();
}

function showWaiting(run, intent) {
  if (parameterRun === run.run_id) return;
  const known = guideMetrics.get(intent?.metric_id || intent?.requested_metric_ids?.[0]);
  if (intent?.unresolved_qualifier || (intent?.time_range && known && !windowLabels[known.metric_id])) {
    const panel = byId("query-parameters");
    panel.replaceChildren(element("h2", "待补全参数"), element("p", run.message, "muted"));
    show("query-parameters", true);
    parameterRun = run.run_id;
    return;
  }
  showParameterForm(known, {parent: run.run_id, intent, message: run.message});
}

function queryPlanCard(target, plan, details = {}) {
  const data = element("dl", null, "query-plan-fields");
  const request = plan.request;
  const table = details.execution_table || details.table || plan.fact_table;
  const metrics = [plan.metric, ...(plan.companion_metrics || [])];
  const factGrain = plan.fact_grain.map(dimensionName).join(" × ");
  const metricGrains = [...new Set(metrics.map(({grain}) => grain.split(" × ").map(dimensionName).join(" × ")))];
  const pairs = [
    ["指标及版本", metrics.map((metric) => metric.name + " " + metric.version + " · " + (labels[metric.status] || metric.status)).join("、")],
    ["业务日期", rangeText(request.time_range, request.time_range.end_date === nextBusinessDay(request.time_range.start_date, 1) ?
      request.time_range.start_date : null)],
    ["统计粒度", metricGrains.join("、")],
    ["维度", request.dimensions.map(({table, name}) => table + "." + name).join("、")],
    ["筛选条件", categoryFilterText(request.filters) || "无额外筛选"],
    ["数据源", plan.data_source_id || details.execution_context?.data_source_id],
    ["查询表", table],
    ["Catalog 版本", plan.catalog_version],
  ];
  if (metricGrains.length !== 1 || metricGrains[0] !== factGrain) pairs.splice(3, 0, ["查询表粒度", factGrain]);
  if (request.activity?.window_size) pairs.splice(5, 0, ["观察窗口", request.activity.window_size + " 天"]);
  for (const [label, value] of pairs) {
    data.append(element("dt", label), window.xiaoxiWorkspace.linkText(element("dd", null, label === "Catalog 版本" ? "plan-version" : null),
      String(value ?? "未记录")));
  }
  target.replaceChildren(data);
  for (const metric of metrics) {
    const line = element("p", null, "query-definition");
    line.append(element("strong", metric.name + " "), window.xiaoxiWorkspace.linkText(element("span"), metric.definition));
    target.append(line);
  }
}

function renderReview(run, step) {
  const panel = byId("query-review");
  const visible = run.status === "ready_to_execute" && !!step?.plan;
  show("query-review", visible);
  if (!visible || panel.dataset.runId === run.run_id) return;
  panel.dataset.runId = run.run_id;
  const heading = element("h3", "执行前核对");
  const card = element("div");
  queryPlanCard(card, step.plan, step);
  const actions = element("div", null, "actions");
  const confirm = element("button", "执行查询", "ws-button primary");
  confirm.type = "button";
  confirm.onclick = () => submitWarehouse({question: run.question, follow_up_to: run.run_id, confirm_review: true});
  const edit = element("button", "调整参数");
  edit.type = "button";
  actions.append(confirm, edit);
  panel.replaceChildren(heading, card, actions);
  edit.onclick = () => {
    if (panel.querySelector("form")) return;
    confirm.disabled = true;
    const {request, metric} = step.plan;
    const dateOnly = ["active_users_consecutive_nd", "active_users_rolling_nd"].some((id) => request.metric_ids?.includes(id)) ||
      (request.metric_id === "dau" && step.plan.fact_table === "ads.dau");
    const start = inputField("业务开始日", {type: "date", required: true, value: request.time_range.start_date});
    const end = inputField("业务结束日（含当天）", {type: "date", required: true,
      value: nextBusinessDay(request.time_range.end_date, -1), min: request.time_range.start_date});
    start.control.onchange = () => { end.control.min = start.control.value; };
    const category = inputField("商品分类编号（选填）", {type: "number", step: 1, min: -2147483648, max: 2147483647,
      value: request.filters?.[0]?.value ?? ""});
    const allowedFilter = !request.activity && metric.filter_fields?.some((field) => field.name === "category_id");
    const form = element("form", null, "query-parameter-form");
    const fields = element("div", null, "query-fields");
    fields.append(start.wrapper);
    if (!dateOnly) fields.append(end.wrapper);
    if (allowedFilter) fields.append(category.wrapper);
    const save = element("button", "重新校验");
    save.type = "submit";
    const cancel = element("button", "取消调整");
    cancel.type = "button";
    cancel.onclick = () => { form.remove(); confirm.disabled = false; };
    const formActions = element("div", null, "actions");
    formActions.append(save, cancel);
    form.append(fields, formActions);
    panel.append(form);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const first = start.control.value;
      const last = dateOnly ? first : end.control.value;
      const edits = {time_range: {start_date: first, end_date: nextBusinessDay(last, 1)}};
      if (allowedFilter) edits.category_id = category.control.value === "" ? null : Number(category.control.value);
      submitWarehouse({question: run.question, follow_up_to: run.run_id, review_query: true, edits});
    });
    start.control.focus();
  };
}

function resultGrid(columns, rows, asset) {
  const wrapper = element("div", null, "result-grid");
  const viewport = element("div", null, "result-table-scroll");
  viewport.tabIndex = 0;
  viewport.setAttribute("role", "region");
  viewport.setAttribute("aria-label", "查询结果表");
  const table = element("table");
  viewport.append(table);
  const headings = table.createTHead().insertRow();
  const body = table.createTBody();
  const navigation = element("div", null, "result-pages");
  const previous = element("button", "上一页");
  const next = element("button", "下一页");
  const count = element("span", null, "muted");
  count.setAttribute("aria-live", "polite");
  const pageSize = 10;
  const total = Math.ceil(rows.length / pageSize);
  let page = 0;
  let sorted = null;
  let direction = 1;
  const headingCells = [];
  for (const {name, label = name} of columns) {
    const th = element("th");
    th.scope = "col";
    headingCells.push(th);
    const button = element("button", label, "result-sort");
    button.type = "button";
    const hint = window.xiaoxiWorkspace.fieldHint(name);
    if (hint) button.title = hint;
    button.setAttribute("aria-label", "按" + label + "排序");
    button.onclick = () => {
      direction = sorted === name ? -direction : 1;
      sorted = name;
      page = 0;
      draw();
    };
    th.append(button);
    if (asset) {
      const field = window.xiaoxiWorkspace.assetLink(asset, "↗", {field: name});
      if (field.tagName === "A") {
        field.classList.add("result-field-link");
        field.setAttribute("aria-label", label + "字段说明");
        field.title = hint || "查看字段说明";
        th.append(field);
      }
    }
    headings.append(th);
  }
  previous.type = next.type = "button";
  previous.onclick = () => { page--; draw(); };
  next.onclick = () => { page++; draw(); };
  navigation.append(previous, count, next);
  navigation.hidden = total < 2;
  wrapper.append(viewport, navigation);

  function draw() {
    let ordered = rows;
    if (sorted) {
      ordered = rows.toSorted((left, right) => {
        const a = left[sorted], b = right[sorted];
        if (a == null) return b == null ? 0 : 1;
        if (b == null) return -1;
        return direction * (typeof a === "number" && typeof b === "number" ?
          a - b : String(a).localeCompare(String(b), "zh-CN", {numeric: true}));
      });
    }
    headingCells.forEach((cell, i) => {
      if (columns[i].name === sorted) cell.setAttribute("aria-sort", direction > 0 ? "ascending" : "descending");
      else cell.removeAttribute("aria-sort");
    });
    body.replaceChildren(...ordered.slice(page * pageSize, (page + 1) * pageSize).map((row) => {
      const tr = element("tr");
      for (const {name, display} of columns) {
        const value = display ? display(row[name]) : row[name];
        tr.append(element("td", value ?? "NULL"));
      }
      return tr;
    }));
    previous.disabled = page === 0;
    next.disabled = page + 1 >= total;
    count.textContent = "第 " + (page + 1) + " / " + total + " 页 · 共 " + rows.length + " 行";
  }
  draw();
  return wrapper;
}

const resultStages = {browse: "浏览", cart_add: "加购", order: "下单行为"};

function resultChart(title, rows, labelFor, valueFor, format = Intl.NumberFormat("zh-CN").format) {
  const points = rows.map((row) => [labelFor(row), valueFor(row)])
    .filter(([, value]) => Number.isFinite(value) && value >= 0);
  if (points.length < 2) return null;
  const chart = element("figure", null, "query-chart");
  const chartLimit = 10;
  const caption = title + (points.length > chartLimit ? " · 展示前 " + chartLimit + " 项" : "");
  chart.append(element("figcaption", caption));
  const maxValue = Math.max(1, ...points.map(([, value]) => value));
  for (const [label, value] of points.slice(0, chartLimit)) {
    const bar = element("meter", null, "query-chart-bar");
    bar.max = maxValue;
    bar.value = value;
    bar.setAttribute("aria-label", label + " " + format(value));
    const row = element("div", null, "query-chart-row");
    row.append(element("span", label), bar, element("strong", format(value)));
    chart.append(row);
  }
  return chart;
}

function chartAndResult(target, result, asset) {
  const rows = result.rows.map((row) => Object.fromEntries(result.columns.map((name, i) => [name, row[i]])));
  if (!result.columns.includes("metric_id") || !result.columns.includes("cohort_size")) {
    const metric = result.columns.includes("gmv") ? "gmv" : result.columns.includes("order_cnt") ? "order_cnt" : "dau";
    const title = {gmv: "各分类成交额", order_cnt: "各分类明细数", dau: "日活跃用户数"}[metric];
    const hasCategory = result.columns.includes("category_id");
    const multiDay = new Set(rows.map((row) => row.dt)).size > 1;
    const chart = resultChart(multiDay && hasCategory ? "按日期和分类 · " + title : title, rows,
      (row) => hasCategory ? (multiDay ? row.dt + " / " : "") + "分类 " + (row.category_id ?? "NULL") : row.dt,
      (row) => row[metric]);
    if (chart) target.append(chart);
    target.append(resultGrid(result.columns.map((name) => ({name})), rows, asset));
    return;
  }

  const rate = (value) => value == null ? "—" : (value * 100).toFixed(1) + "%";
  const grouped = Map.groupBy(rows, (row) => row.metric_id);
  for (const [metric, measures] of grouped) {
    const section = element("section", null, "activity-analysis");
    const title = activityLabels[metric] || metric;
    section.append(element("h3", title));
    const funnel = metric === "browse_order_funnel";
    const cohort = metric.startsWith("cohort_");
    const daily = metric === "dau" || metric === "pv_1d";
    const chart = funnel ? resultChart("各阶段人数", measures,
      (row) => row.dt.slice(5) + " · " + (resultStages[row.stage] || row.stage), (row) => row.value)
      : cohort ? resultChart("留存率", measures, (row) => row.start_dt.slice(5) + " · D" + row.bucket, (row) => row.rate, rate)
      : resultChart(daily ? "按日对比" : "窗口对比", measures, (row) => daily ? row.dt : row.start_dt.slice(5) + "–" + row.dt.slice(5),
        (row) => row.value);
    if (chart) section.append(chart);
    const names = (funnel ? [["dt", "业务日期"], ["stage", "阶段", (value) => resultStages[value] || value],
      ["value", "人数"], ["previous_count", "上一阶段"], ["rate", "阶段转化率", rate],
      ["lost", "流失人数"], ["loss_rate", "流失率", rate]]
      : cohort ? [["start_dt", "Cohort 日期"], ["dt", "观察日"], ["bucket", "观察偏移", (value) => "D" + value],
        ["cohort_size", "同群人数"], ["value", "留存人数"], ["rate", "留存率", rate]]
      : daily ? [["dt", "业务日期"], ["value", "数值"]]
        : [["start_dt", "起始日期"], ["dt", "截止日期"], ["value", "去重用户数"]]);
    section.append(resultGrid(names.map(([name, label, display]) => ({name, label, display})), measures, asset));
    target.append(section);
  }
}
