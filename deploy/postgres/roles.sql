-- Creates the two roles of a service's database, so that no process connects as the superuser:
-- <database>_owner runs the migrations, and <database>_app is for the API and the workers. The
-- Postgres image runs this file once, as the superuser, when it initialises an empty server. It
-- needs the file in /docker-entrypoint-initdb.d and both passwords in the environment.
\getenv owner_password OWNER_PASSWORD
\getenv app_password APP_PASSWORD
SELECT :'DBNAME' || '_owner' AS owner, :'DBNAME' || '_app' AS app \gset

CREATE ROLE :"owner" LOGIN PASSWORD :'owner_password';
CREATE ROLE :"app" LOGIN PASSWORD :'app_password';

-- The owner can create tables in the public schema and install btree_gist, the extension that the
-- booking service's migrations need.
ALTER DATABASE :"DBNAME" OWNER TO :"owner";

-- The app role can read and write the rows of every table that the owner creates. It owns nothing,
-- so it can neither alter tables nor drop constraints.
ALTER DEFAULT PRIVILEGES FOR ROLE :"owner"
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"app";

-- Revoke what PostgreSQL allows every role by default: connecting to the built-in databases and
-- creating temporary tables and large objects.
REVOKE CONNECT ON DATABASE postgres, template1 FROM PUBLIC;
REVOKE TEMPORARY ON DATABASE :"DBNAME" FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION lo_creat(integer), lo_create(oid), lo_from_bytea(oid, bytea) FROM PUBLIC;
