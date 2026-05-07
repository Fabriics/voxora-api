-- Database initialization script (local Docker only)
-- In production, Alembic migrations handle all schema changes.

-- Grant privileges to app user
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'voxora_app') THEN
        CREATE ROLE voxora_app LOGIN PASSWORD 'voxora_dev';
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'voxora_admin') THEN
        CREATE ROLE voxora_admin LOGIN PASSWORD 'voxora_dev';
    END IF;
END $$;

-- The voxora user (Docker default) acts as admin
GRANT voxora_admin TO voxora;
