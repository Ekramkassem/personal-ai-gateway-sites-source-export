ALTER TABLE jobs ADD COLUMN operation TEXT;
--> statement-breakpoint
ALTER TABLE jobs ADD COLUMN args_json TEXT;
--> statement-breakpoint
ALTER TABLE jobs ADD COLUMN result_json TEXT;