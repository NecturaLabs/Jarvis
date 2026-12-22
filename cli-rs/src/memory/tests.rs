//! The cases of `contracts/cases/memory.json`, which `tests/test_memory_cases.py` runs too.
use super::*;

fn cases() -> Value {
    serde_json::from_str(include_str!("../../../contracts/cases/memory.json")).unwrap()
}

fn list<'a>(value: &'a Value, name: &str) -> &'a Vec<Value> {
    value[name].as_array().unwrap()
}

fn store() -> Connection {
    let db = Connection::open_in_memory().unwrap();
    db.execute_batch(include_str!("../../tests/memory_schema.sql"))
        .unwrap();
    db
}

#[test]
fn texts_and_topics_are_kept_or_refused_as_the_shared_cases_say() {
    let cases = cases();
    for case in list(&cases, "lines") {
        let kept = rules::line(case["text"].as_str().unwrap());
        let said = match &kept {
            Ok(line) => ("kept", line),
            Err(why) => ("refused", why),
        };
        assert_eq!(case[said.0], *said.1, "{case}");
    }
    for case in list(&cases, "long_lines") {
        let count = case["count"].as_u64().unwrap() as usize;
        let kept = rules::line(&case["character"].as_str().unwrap().repeat(count));
        assert_eq!(case["kept"], kept.is_ok(), "{case}");
        if let Err(why) = kept {
            assert_eq!(why, "a memory takes at most 300 characters");
        }
    }
    for case in list(&cases, "topics") {
        let given = list(case, "given").iter().map(|t| t.as_str().unwrap());
        match rules::topics(given) {
            Ok(kept) => assert_eq!(case["kept"], json!(kept), "{case}"),
            Err(why) => assert_eq!(case["refused"], why, "{case}"),
        }
    }
}

#[test]
fn equal_texts_and_secrets_are_told_as_the_shared_cases_say() {
    let cases = cases();
    for case in list(&cases, "same") {
        assert_eq!(case["form"], same(case["text"].as_str().unwrap()), "{case}");
    }
    for case in list(&cases, "secrets") {
        let why = rules::secret(case["text"].as_str().unwrap()).unwrap_or_default();
        assert_eq!(case["why"], why, "{case}");
    }
}

#[test]
fn a_search_finds_what_the_shared_cases_say() {
    let cases = cases();
    let memories = list(&cases, "store");
    for case in list(&cases, "searches") {
        let db = store();
        for memory in memories {
            let topics = memory["topics"].as_array().map_or(String::new(), |topics| {
                let topics: Vec<_> = topics.iter().map(|t| t.as_str().unwrap()).collect();
                topics.join("\n")
            });
            db.execute(
                "INSERT INTO memories(text,topics,same,saved,changed,outside,recalled,revision)
                 VALUES(?1,?2,'',0,0,0,'',1)",
                params![memory["text"].as_str().unwrap(), topics],
            )
            .unwrap();
        }
        let query = case["query"].as_str().unwrap();
        let found = search(&db, query, memories.len() as i64).unwrap();
        let ids: Vec<_> = found.iter().map(|row| row.id).collect();
        assert_eq!(case["found"], json!(ids), "{query}");
    }
}

#[test]
fn programs_read_a_memory_as_the_shared_cases_say() {
    for case in list(&cases(), "entries") {
        let (db, row) = (store(), &case["row"]);
        let text = |name: &str| row[name].as_str().unwrap();
        db.execute(
            "INSERT INTO memories VALUES(?1,?2,?3,'',?4,?5,?6,?7,?8)",
            params![
                row["id"].as_i64(),
                text("text"),
                text("topics"),
                row["saved"].as_f64(),
                row["changed"].as_f64(),
                row["outside"].as_bool(),
                text("recalled"),
                row["revision"].as_i64()
            ],
        )
        .unwrap();
        let kept = Row::get(&db, row["id"].as_i64().unwrap()).unwrap().unwrap();
        assert_eq!(kept.data(), case["entry"]);
    }
}
