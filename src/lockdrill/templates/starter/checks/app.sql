-- Each "-- name:" block is one check. They run in a transaction that is always rolled back.

-- name: sign-up
INSERT INTO accounts (email, plan) VALUES ('new@example.test', 'free');

-- name: plan-report
SELECT plan, count(*) FROM accounts GROUP BY plan;
