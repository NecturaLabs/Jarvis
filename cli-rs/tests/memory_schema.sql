        PRAGMA user_version = 1;
        CREATE TABLE memories (id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, topics TEXT,
            same TEXT, saved REAL, changed REAL, outside INTEGER, recalled TEXT, revision INTEGER);
        CREATE VIRTUAL TABLE memory_words USING fts5(text,topics,content='memories',
            content_rowid='id',tokenize='unicode61 remove_diacritics 2');
        CREATE VIRTUAL TABLE memory_vocab USING fts5vocab(memory_words,row);
        INSERT INTO memory_words(memory_words, rank) VALUES ('secure-delete', 1);
        CREATE TRIGGER memories_added AFTER INSERT ON memories BEGIN
            INSERT INTO memory_words(rowid,text,topics) VALUES(new.id,new.text,new.topics);
        END;
        CREATE TRIGGER memories_changed AFTER UPDATE OF text,topics ON memories BEGIN
            INSERT INTO memory_words(memory_words,rowid,text,topics)
                VALUES('delete',old.id,old.text,old.topics);
            INSERT INTO memory_words(rowid,text,topics) VALUES(new.id,new.text,new.topics);
        END;
        CREATE TRIGGER memories_gone AFTER DELETE ON memories BEGIN
            INSERT INTO memory_words(memory_words,rowid,text,topics)
                VALUES('delete',old.id,old.text,old.topics);
        END;
