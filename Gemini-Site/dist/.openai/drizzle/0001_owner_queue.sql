CREATE TABLE owner_queue (slot INTEGER PRIMARY KEY CHECK(slot=1), queue_hash TEXT NOT NULL UNIQUE, task_id TEXT);
