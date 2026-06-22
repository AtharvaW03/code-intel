-- endpoints inventory: structured HTTP route catalogue across repos/frameworks.
-- Load-bearing table — every future inventory extractor (Spring, Ktor, SvelteKit) writes here.
CREATE TABLE IF NOT EXISTS endpoints (
    id                BIGSERIAL PRIMARY KEY,
    repo              TEXT        NOT NULL,          -- github.com/gin-gonic/gin
    language          TEXT        NOT NULL,          -- go
    framework         TEXT        NOT NULL,          -- gin
    http_method       TEXT        NOT NULL,          -- GET/POST/.../ANY/UNKNOWN
    route_path        TEXT,                          -- /v1/users/:id ; NULL if dynamic/unresolved
    handler           TEXT,                          -- handler ref, <anonymous>, x... (variadic), or NULL
    file_path         TEXT        NOT NULL,          -- relative to repo root
    line              INT         NOT NULL,          -- 1-based line of the call
    group_prefix      TEXT,                          -- resolved group prefix when known, else NULL
    resolved          BOOLEAN     NOT NULL DEFAULT TRUE,  -- false when method/path/prefix not statically resolvable
    notes             TEXT,                          -- why unresolved / variadic / anonymous
    extractor_version TEXT,                          -- provenance, e.g. gin-extractor/0.1
    extracted_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS endpoints_repo_idx        ON endpoints (repo);
CREATE INDEX IF NOT EXISTS endpoints_framework_idx   ON endpoints (framework);
CREATE INDEX IF NOT EXISTS endpoints_method_path_idx ON endpoints (http_method, route_path);
