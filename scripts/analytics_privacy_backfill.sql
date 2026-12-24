-- One-off clean-up of analytics rows written before the 2026-12-24 privacy fixes.
--
-- Run once, by hand, after `schemas/53_analytics_privileged_access.sql` and after
-- the fixed gateway is live (so nothing new is written the old way meanwhile):
--
--   psql "$WISEFOOD_DB_URL" -v ON_ERROR_STOP=on -f scripts/analytics_privacy_backfill.sql
--
-- Safe to re-run: every statement only touches rows still in the old shape.
-- Sections 1-4 bring stored rows in line with what the gateway now writes.
-- Section 5 is a decision for the data controller and is commented out.

BEGIN;

-- 1. Full IP addresses (AN-4). Written while ANALYTICS_KEEP_FULL_IP=true, for
--    everybody, consenting or not. Truncated to the network the default keeps.
UPDATE analytics.client_session
SET ip_prefix = network(set_masklen(ip_prefix::inet,
        CASE WHEN family(ip_prefix::inet) = 4 THEN 24 ELSE 48 END))::text
WHERE ip_prefix IS NOT NULL
  AND ip_prefix !~ '/'
  AND ip_prefix ~ '^[0-9a-fA-F:.]+$';

-- 2. Search and question text kept for people who never agreed (AN-5). The
--    hash stays, so the counts and trending do not change.
UPDATE analytics.search_query
SET normalized_query = NULL, raw_query = NULL
WHERE user_id IS NULL
  AND (normalized_query IS NOT NULL OR raw_query IS NOT NULL);

-- 3. Click-map addresses that are not a same-origin page under /app (AN-2),
--    and share-link tokens in the ones that are (AN-16).
UPDATE analytics.ui_interaction
SET page_path = NULL
WHERE page_path IS NOT NULL
  AND (page_path !~ '^/app(/|$)'
       OR page_path ~ '//'
       OR page_path ~ '(^|/)\.\.?(/|$)'
       OR page_path !~ '^/[A-Za-z0-9._~%!$&()*+,;=:@/\[\]-]*$');

UPDATE analytics.ui_interaction
SET page_path = regexp_replace(page_path, '/shared/[^/]+', '/shared/[token]')
WHERE page_path ~ '/shared/[^/]+' AND page_path !~ '/shared/\[token\]';

-- 4. Unattributed device rows carry an address and a user agent for a visitor
--    who never agreed to analytics; the gateway no longer writes those rows.
UPDATE analytics.client_session
SET user_agent = NULL, ip_prefix = NULL
WHERE user_id IS NULL
  AND (user_agent IS NOT NULL OR ip_prefix IS NOT NULL);

COMMIT;

-- 5. OPTIONAL — the controller's call (AN-9). Before the fix, every visit was
--    linked by its browser session reference whether or not the person agreed;
--    the gateway now keeps no session reference without consent. Running this
--    brings stored rows into line and empties the session story of every
--    visit by someone who never consented. It cannot be undone.
--
-- BEGIN;
-- UPDATE analytics.event          SET client_session_id = NULL WHERE user_id IS NULL AND client_session_id IS NOT NULL;
-- UPDATE analytics.search_query   SET client_session_id = NULL WHERE user_id IS NULL AND client_session_id IS NOT NULL;
-- UPDATE analytics.llm_usage      SET client_session_id = NULL WHERE user_id IS NULL AND client_session_id IS NOT NULL;
-- UPDATE analytics.feedback       SET client_session_id = NULL WHERE user_id IS NULL AND client_session_id IS NOT NULL;
-- UPDATE analytics.client_error   SET client_session_id = NULL WHERE user_id IS NULL AND client_session_id IS NOT NULL;
-- UPDATE analytics.ui_interaction SET client_session_id = NULL WHERE user_id IS NULL AND client_session_id IS NOT NULL;
-- UPDATE analytics.web_vital      SET client_session_id = NULL WHERE user_id IS NULL AND client_session_id IS NOT NULL;
-- DELETE FROM analytics.client_session WHERE user_id IS NULL;
-- COMMIT;
