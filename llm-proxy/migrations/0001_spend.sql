-- What each ticket and each UTC day has spent, and each ticket's requests per minute.
CREATE TABLE ticket_spend (ticket TEXT PRIMARY KEY, usd REAL NOT NULL DEFAULT 0, requests INTEGER NOT NULL DEFAULT 0);
CREATE TABLE day_spend (day TEXT PRIMARY KEY, usd REAL NOT NULL DEFAULT 0);
CREATE TABLE ticket_minute (ticket TEXT NOT NULL, minute INTEGER NOT NULL, n INTEGER NOT NULL DEFAULT 0,
                            PRIMARY KEY (ticket, minute));
