-- 旧线路没有对应行，仍使用原来的全部内容和默认排版。
CREATE TABLE IF NOT EXISTS rule_preferences (
    subscription_id VARCHAR(36) PRIMARY KEY NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
    include_words TEXT NOT NULL DEFAULT '',
    exclude_words TEXT NOT NULL DEFAULT '',
    template TEXT NOT NULL DEFAULT '{text}',
    translate BOOLEAN NOT NULL DEFAULT 0 CHECK (translate IN (0, 1)),
    revision INTEGER NOT NULL DEFAULT 1
);
