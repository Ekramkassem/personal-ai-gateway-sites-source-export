CREATE TABLE devices (device_id TEXT PRIMARY KEY, digest TEXT NOT NULL, seen INTEGER NOT NULL);
--> statement-breakpoint
CREATE TABLE jobs (job_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, request_id TEXT NOT NULL, challenge TEXT NOT NULL, expires INTEGER NOT NULL, lease TEXT, until_ms INTEGER, completed INTEGER, UNIQUE(device_id,request_id));
--> statement-breakpoint
CREATE INDEX queue ON jobs(device_id,completed,expires);