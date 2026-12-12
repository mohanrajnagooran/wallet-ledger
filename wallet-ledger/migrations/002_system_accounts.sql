-- 002: the three system accounts. They belong to no user and may go negative.
--   cash-in  : debited on every top-up (money entering the platform)
--   cash-out : credited on every withdrawal (money leaving the platform)
--   revenue  : credited with fees
INSERT INTO accounts (user_id, kind, name) VALUES
    (NULL, 'system_cash_in',  'System cash-in'),
    (NULL, 'system_cash_out', 'System cash-out'),
    (NULL, 'system_revenue',  'System revenue');
