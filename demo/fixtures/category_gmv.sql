-- Synthetic warehouse transformations for the local SQLite demonstration.
CREATE TABLE dwd.order_detail AS
SELECT order_id, category_id, order_price, order_status, dt
FROM ods.order_info;

CREATE TABLE ads.category_gmv AS
WITH classified AS (
    SELECT category_id, ROUND(SUM(order_price), 2) AS gmv, COUNT(*) AS order_cnt, dt
    FROM dwd.order_detail
    WHERE order_status = 'completed'
    GROUP BY dt, category_id
)
SELECT category_id, gmv, order_cnt,
       ROW_NUMBER() OVER (PARTITION BY dt ORDER BY gmv DESC, category_id ASC) AS gmv_rank,
       dt
FROM classified;
