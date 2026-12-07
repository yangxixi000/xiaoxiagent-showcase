"""Recognize the registered activity concepts before permitting typed tool arguments."""

from datetime import datetime, timedelta
import re
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from app.query.activity import (
    ACTIVITY_DATE, ACTIVITY_GRAIN, COHORT_METRICS, WINDOW_METRICS, ActivityOptions, ActivityRequest,
)
from app.query.models import TimeRange


N = r"([1-9][0-9]?|[一二两三四五六七八九十]+)"
DAYS = N + r"\s*(?:个)?(?:日|天)"
WINDOW = re.compile(r"(?:连续|滚动|最近|近)\s*" + DAYS)
AMBIGUOUS = re.compile(r"(?:" + DAYS + r"|n\s*(?:日|天))\s*(?:活跃|日活)", re.I)
DAU = re.compile(r"(?<![a-z0-9_])dau(?![a-z0-9_])|日活(?:跃用户数?)?", re.I)
PV = re.compile(r"(?<![a-z0-9_])pv(?![a-z0-9_])|页面浏览量|浏览量|浏览次数", re.I)
COHORT = re.compile(r"cohort|留存|首次(?:观察)?活跃|分群", re.I)
FUNNEL = re.compile(r"漏斗|浏览(?:商品)?(?:到|至|→)下单|浏览.*下单转化")
TD = re.compile(r"累计活跃|(?<![a-z0-9_])td(?![a-z0-9_])", re.I)
DATE_REPLY = re.compile(r"[0-9]{4}(?:[-/][0-9]{1,2}[-/][0-9]{1,2}|年[0-9]{1,2}月[0-9]{1,2}日?)")
CONTINUATION = re.compile(r"^\s*那|(?:同一天|同一日)")
FORBIDDEN = re.compile(
    r"注册|登录|支付|会话|session|地区|渠道|退款|转化.*支付|分商品|商品分类|category_id|只看|"
    r"\bsql\b|\bjoin\b|\bselect\b|按(?:用户|商品|城市)|uid\s*=|未经",
    re.I,
)
MODIFIERS = re.compile(
    r"(?i)截止(?:至|到)?|截至|开始|起点|起|为|最近|滚动|连续|累计|至少|每天|每日|逐日|业务日期|"
    r"日活(?:跃用户数?)?|活跃(?:用户(?:数|人数)?|人数|数)?|页面浏览量|浏览量|浏览次数|"
    r"首次(?:观察)?|用户|留存(?:率|人数)?|分群|规模|后续|观察|同(?:一|日)|"
    r"页面?浏览|浏览|加购|下单|商品|行为|转化(?:率)?|漏斗|"
    r"(?<![a-z0-9_])(?:DAU|PV|TD|cohort)(?![a-z0-9_])|查(?:询|看)?|统计|帮我|请|给我|看|展示|"
    r"日期|今天|改成|改为|改到|换成|换到|换为|从|到|至|的|日|天|一?次|"
    r"同一天|同一日|那|呢|吧|一起|同时|以及|和|与|、|[\s，,。!！?？:：~—=>→-]"
)


def window_number(token):
    if token.isascii():
        return int(token)
    digits = dict(zip("一二三四五六七八九", range(1, 10)))
    token = token.replace("两", "二")
    if "十" in token:
        left, _, right = token.partition("十")
        return digits.get(left, 1) * 10 + digits.get(right, 0)
    return digits.get(token)


def recognizes(text, previous=None):
    date_follow_up = (previous and previous.activity_metric_ids
                      and (re.search(r"日期|改成|改到|换成", text) or DATE_REPLY.fullmatch(text.strip(" 。？?")))
                      and not re.search(r"成交额|明细数|GMV", text, re.I))
    return bool(PV.search(text) or COHORT.search(text) or FUNNEL.search(text) or TD.search(text) or
                WINDOW.search(text) or AMBIGUOUS.search(text) or (DAU.search(text) and
                (re.search(r"每天|每日|逐日|今天", text) or len(re.findall(r"\d{4}[-/年]", text)) > 1)) or date_follow_up)



def activity_intent(text, catalog, previous, date_pattern, business_window, Intent, MetricSelection):
    metrics = []
    size = None
    cohort = "first_observed_active" if COHORT.search(text) else None
    funnel = "same_day_sku_browse_cart_order" if FUNNEL.search(text) else None
    windows = list(WINDOW.finditer(text))
    sizes = {window_number(match[1]) for match in windows}
    if len(sizes) == 1:
        size = sizes.pop()
    if DAU.search(WINDOW.sub("", text)):
        metrics.append("dau")
    if PV.search(text):
        metrics.append("pv_1d")
    if cohort:
        metrics.append("cohort_retention")
        if "连续" in text:
            metrics.append("cohort_consecutive")
    elif windows:
        if "连续" in text:
            metrics.append("active_users_consecutive_nd")
        elif "滚动" in text or "至少" in text:
            metrics.append("active_users_rolling_nd")
    if TD.search(text):
        metrics.append("active_users_cumulative_td")
    if funnel:
        metrics.append("browse_order_funnel")
    inherited = False
    if not metrics and not windows and not AMBIGUOUS.search(text) and previous and previous.activity_metric_ids:
        inherited = True
        metrics = list(previous.activity_metric_ids)
        if previous.activity_options:
            size, cohort, funnel = (previous.activity_options.window_size, previous.activity_options.cohort_definition,
                                    previous.activity_options.funnel_definition)
    errors = []
    if FORBIDDEN.search(text):
        errors.append("当前只支持全站、源分区日期和已核验的行为阶段，暂未开放所问筛选或事件")
    if not metrics or (AMBIGUOUS.search(text) and not (windows or cohort)) or (windows and not
            (set(metrics) & WINDOW_METRICS or cohort or re.search(r"(每天|每日|逐日).*?(?:DAU|日活)", text, re.I))):
        errors.append("请说明是连续每天活跃、滚动窗口至少一次，还是每日 DAU")
    matches = list(date_pattern.finditer(text))
    window = business_window(text, None) if matches else None
    if not matches and ("今天" in text or windows and ("最近" in text or "近" in text)) and size is not None:
        window = TimeRange.single_day(datetime.now(ZoneInfo("Asia/Shanghai")).date())
    elif not matches and "今天" in text:
        window = TimeRange.single_day(datetime.now(ZoneInfo("Asia/Shanghai")).date())
    if not matches and window is None and previous and (inherited or CONTINUATION.search(text)):
        window = previous.time_range
    if (window and window.day_count == 1 and size and not (set(metrics) & WINDOW_METRICS)
            and re.search(r"每天|每日|逐日", text)):
        window = TimeRange(start_date=window.last_day - timedelta(days=size-1), end_date=window.end_date)
    needs_start = "active_users_cumulative_td" in metrics or bool(set(metrics) & COHORT_METRICS)
    if inherited and window and len(matches) == 1 and previous.time_range and needs_start:
        if previous.time_range.start_date < window.last_day:
            window = TimeRange(start_date=previous.time_range.start_date, end_date=window.end_date)
    needs_date = not window or (needs_start and window.day_count < 2)
    if needs_date:
        errors.append("请给出有效业务日期；累计及 cohort 需要明确起止日期")
    if set(metrics) & WINDOW_METRICS and (not size or size > 31):
        errors.append("请提供 1 到 31 的窗口天数")
    remaining = MODIFIERS.sub("", WINDOW.sub("", date_pattern.sub("", text)))
    if remaining:
        errors.append("存在未识别的指标、日期描述或筛选，请明确已登记的活跃分析范围")
    if any(catalog.find_metric(metric, "v1") is None for metric in metrics):
        errors.append("当前数据源未登记所需的活跃指标")
    options = None
    request = None
    try:
        options = ActivityOptions(window_size=size if set(metrics) & WINDOW_METRICS else None,
                                  cohort_definition=cohort, funnel_definition=funnel)
        if not errors:
            request = ActivityRequest(metric_ids=metrics, time_range=window, activity=options)
    except (ValueError, ValidationError):
        errors.append("日期窗口、指标或参数不符合已登记范围")
    return Intent(status="ready" if request else "clarification",
                  metric_id=metrics[0] if metrics else None, metric_version="v1" if metrics else None,
                  time_range=window, business_date=window.last_day if window and window.day_count == 1 else None,
                  range_requested=bool(window and window.day_count > 1), dimension="dt", dimensions=(ACTIVITY_DATE,),
                  requested_grain=ACTIVITY_GRAIN, activity_request=request, activity_metric_ids=tuple(metrics),
                  activity_options=options, companion_metrics=tuple(MetricSelection(metric_id=id_, version="v1")
                                                                    for id_ in metrics[1:]),
                  message="。".join(errors) + "。" if errors else None,
                  clarification_prompt=(("你想看哪个业务日期？请给出明确的起止日期。" if needs_start else
                                         "你想看哪一天，或哪段时间？请给出完整业务日期。")
                                        if needs_date and len(errors) == 1 else None))
