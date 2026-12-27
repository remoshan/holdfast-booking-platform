-- The two roles a service's processes connect to its database as, so that none of them needs the
-- server's superuser: <database>_owner runs the migrations, and <database>_app is the API and the
-- workers. The Postgres image runs this file as the superuser, once, as it sets up an empty server,
-- if its container has the file in /docker-entrypoint-initdb.d and both passwords in its
-- environment.
\getenv owner_password OWNER_PASSWORD
\getenv app_password APP_PASSWORD
SELECT :'DBNAME' || '_owner' AS owner, :'DBNAME' || '_app' AS app \gset

CREATE ROLE :"owner" LOGIN PASSWORD :'owner_password';
CREATE ROLE :"app" LOGIN PASSWORD :'app_password';

-- Whoever owns the database may create tables in its public schema, and install btree_gist, the
-- extension the booking service's migrations need.
ALTER DATABASE :"DBNAME" OWNER TO :"owner";

-- The app role may read and write the rows of every table the owner ever creates. It owns nothing,
-- so it can neither change a table nor lift a constraint.
ALTER DEFAULT PRIVILEGES FOR ROLE :"owner"
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO :"app";

-- What Postgres lets every role do besides: use the server's own databases, and create temporary
-- tables and large objects.
REVOKE CONNECT ON DATABASE postgres, template1 FROM PUBLIC;
REVOKE TEMPORARY ON DATABASE :"DBNAME" FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION lo_creat(integer), lo_create(oid), lo_from_bytea(oid, bytea) FROM PUBLIC;
