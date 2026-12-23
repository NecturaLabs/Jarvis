-- The tables as Jarvis made them before `cli-rs/memory`: files of theirs must open for good.
CREATE TABLE memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    topics TEXT NOT NULL DEFAULT '',
    same TEXT NOT NULL,
    saved REAL NOT NULL,
    changed REAL NOT NULL,
    outside INTEGER NOT NULL DEFAULT 0,
    recalled TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX memories_same ON memories(same);
CREATE VIRTUAL TABLE memory_words USING fts5(text, topics, content='memories', content_rowid='id', tokenize='unicode61 remove_diacritics 2');
CREATE VIRTUAL TABLE memory_vocab USING fts5vocab(memory_words, row);
INSERT INTO memory_words(memory_words, rank) VALUES ('secure-delete', 1);
CREATE TRIGGER memories_added AFTER INSERT ON memories BEGIN
    INSERT INTO memory_words(rowid, text, topics) VALUES (new.id, new.text, new.topics);
END;
CREATE TRIGGER memories_gone AFTER DELETE ON memories BEGIN
    INSERT INTO memory_words(memory_words, rowid, text, topics)
    VALUES ('delete', old.id, old.text, old.topics);
END;
CREATE TRIGGER memories_changed AFTER UPDATE OF text, topics ON memories BEGIN
    INSERT INTO memory_words(memory_words, rowid, text, topics)
    VALUES ('delete', old.id, old.text, old.topics);
    INSERT INTO memory_words(rowid, text, topics) VALUES (new.id, new.text, new.topics);
END;
PRAGMA user_version = 1;
