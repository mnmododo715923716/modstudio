-- Claude Code thinking effort per project (claude --effort). Chosen by the user; default the highest.
ALTER TABLE projects ADD COLUMN effort TEXT NOT NULL DEFAULT 'max' CHECK (effort IN ('low', 'medium', 'high', 'xhigh', 'max'));
