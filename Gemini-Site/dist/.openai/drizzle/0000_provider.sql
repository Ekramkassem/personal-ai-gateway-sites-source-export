CREATE TABLE tasks (task_id TEXT PRIMARY KEY, capability_hash TEXT UNIQUE, request_hash TEXT NOT NULL, request_json TEXT NOT NULL, inputs_json TEXT NOT NULL, disabled INTEGER NOT NULL DEFAULT 0, response_json TEXT, created TEXT NOT NULL);
--> statement-breakpoint
CREATE TABLE outputs (task_id TEXT NOT NULL, path TEXT NOT NULL COLLATE NOCASE, text TEXT NOT NULL, sha256 TEXT NOT NULL, bytes INTEGER NOT NULL, PRIMARY KEY(task_id,path));
