-- Build DWD order detail from ODS orders and users
INSERT OVERWRITE TABLE dwd_order_detail
SELECT
    o.order_id,
    CAST(o.dt AS DATE) AS dt,
    CAST(o.user_id AS BIGINT) AS user_id,
    u.user_name,
    u.vip_level,
    o.pay_amount,
    o.order_status
FROM ods_orders o
LEFT JOIN ods_users u
    ON o.user_id = u.id
   AND o.dt = u.dt
WHERE DATE_FORMAT(o.dt, '%Y-%m') = '2026-11'
  AND o.order_status = 'PAID';
