-- Runs once when the Postgres container initializes an empty data directory.
-- The app connects as restaurant_app, which has no BYPASSRLS, so row-level security applies.
-- Migrations (run as the owner role) grant it table privileges.
CREATE ROLE restaurant_app LOGIN PASSWORD 'app_password';
GRANT CONNECT ON DATABASE restaurant TO restaurant_app;
