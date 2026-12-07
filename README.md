# XiaoxiAgent 2.0 · 数仓开发工作台

用自然语言查询登记过的指标，在同一页核对查询计划、执行 SQL 和表级血缘。这份离线展示版使用 7 条虚构订单、3 张资产和 1 个候选指标，查询实际运行在 SQLite 上。

![合成数据的查询结果和执行时间线](docs/workbench.png)

## 在本机体验

需要 Python 3.11 或更新版本。安装依赖后可离线启动，无需 API Key、Docker 或外部数仓。

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m demo
```

打开 [小犀工作台](http://127.0.0.1:8038/workspace/agent)，输入「查询 2026-07-03 各商品分类的成交额」，点击「先看查询计划」，然后点击「执行查询」。合成数据的预期结果为分类 11 的 49.75 和分类 22 的 12.75。

- 追问「只看分类 11」，检查日期是否沿用。
- 右侧切换「SQL」和「查询血缘」，查看后端执行的 `SELECT`、来源表和 SQL 证据。
- 从「数据资产」进入 `ads.category_gmv`，浏览字段、登记日期和加工 SQL。刷新可恢复同一次执行。

![合成数仓的 ADS 表详情](docs/assets.png)

## 数据如何流转

1. [合成订单](demo/fixtures/orders.csv)通过[加工 SQL](demo/fixtures/category_gmv.sql)进入 ODS、DWD 和 ADS。取消订单会被排除。统计粒度为业务日期 × 商品分类，`order_cnt` 统计完成的明细行。
2. [Catalog](app/catalog/category_gmv.json)登记指标版本、粒度、字段、血缘及加工 SQL 指纹。商品分类成交额为 `v1 / candidate`。
3. [规划器](app/query/planner.py)检查字段、粒度和筛选条件。[SQL 编译器](app/query/sql_compiler.py)执行数据源绑定，只接受支持的计划。
4. [受控查询](app/query/query_service.py)检查日期覆盖，再通过 [SQLite 适配器](demo/sqlite_client.py)提交有行数和时间限制的只读查询。
5. [工作台 API](app/warehouse/web_api.py)使用 SSE 展示真实步骤，[运行记录](app/warehouse/run_store.py)默认写入本机 `.runtime/`。已完成运行可按 `run_id` 恢复。

## 测试

```sh
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

离线端到端测试运行实际 SQLite 查询，核对结果、缺失日期、空结果、只读约束和历史恢复。Hive 适配器及 Function Calling 测试使用可控测试对象。浏览器验收覆盖计划预览、执行、刷新恢复和资产跳转。

## 展示范围

默认入口使用规则解析日期与分类。本目录保留受控 Hive 适配器和 Function Calling 的核心代码供阅读，Spark、HiveServer2、DolphinScheduler 和在线模型连接均未启用。表详情提供目录元数据及加工证据。运行中进程被强制终止后，未完成的历史记录可能继续显示执行中，已完成记录可恢复。
