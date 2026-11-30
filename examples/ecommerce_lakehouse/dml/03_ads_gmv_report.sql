-- ADS ETL: Daily GMV dashboard report
-- Intentional issues:
--   1. SELECT * inside CTE (LH204)
--   2. Missing partition filter on partitioned table dws_user_order_1d (LH202)
--   3. Top-level ORDER BY without LIMIT (LH207)
INSERT OVERWRITE TABLE ads_gmv_dashboard (dt, vip_level, active_users, total_gmv)
WITH raw_dws AS (
    SELECT * FROM dws_user_order_1d
)
SELECT
    dt,
    vip_level,
    COUNT(DISTINCT user_id) AS active_users,
    SUM(total_gmv) AS total_gmv
FROM raw_dws
GROUP BY dt, vip_level
ORDER BY total_gmv DESC;
