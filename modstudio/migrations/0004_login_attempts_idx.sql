-- Login throttling per (IP, user) and per IP; cleanup by time (security audit 2026-11-07, finding 1).
CREATE INDEX login_attempts_ts ON login_attempts(ts);
CREATE INDEX login_attempts_ip ON login_attempts(ip, ts);
