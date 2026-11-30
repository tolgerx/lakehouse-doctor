-- DWS ETL: Daily user order aggregation using CTE (clean SQL)
INSERT INTO dws_user_order_1d (dt, user_id, vip_level, order_cnt, total_gmv)
WITH valid_orders AS (
    SELECT
        dt,
        user_id,
        vip_level,
        order_id,
        pay_amount
    FROM dwd_order_detail
    WHERE dt >= '2026-11-01'
      AND dt < '2026-12-01'
      AND order_status = 'PAID'
)
SELECT
    dt,
    user_id,
    vip_level,
    COUNT(order_id) AS order_cnt,
    SUM(pay_amount) AS total_gmv
FROM valid_orders
GROUP BY dt, user_id, vip_level;
