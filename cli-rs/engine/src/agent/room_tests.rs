//! What a request still knows after its older work gave way to a summary, or could not.
use super::{
    fake::{Fake, Person, World, calls, chat, person, say},
    *,
};
use std::rc::Rc;

const NOTES: &str = "## Requests\nRead the tides.\n## Files\n- The north pier is dry at six.";

/// A request that lists one task and then reads `files`, each of them long, in a window of `context`.
fn reading(files: usize, context: usize, notes: &str) -> (Runtime<Fake>, Rc<World>) {
    let list = json!({"todos":[{"content":"Read each tide table","status":"in_progress"}]});
    let read = |n: usize| calls(&[("read_file", json!({"path":format!("{n}.md")}))]);
    let steps = [calls(&[("todo_write", list)])].into_iter();
    let steps = steps.chain((0..files).map(read)).chain([say("Read.")]);
    let (mut rt, world) = chat(steps.collect());
    rt.abilities.steps = true;
    rt.abilities.checkpoints = true;
    rt.context = context;
    rt.host.notes = Some(say(notes));
    rt.host.runs =
        Box::new(|_, _, args| json!({"ok":true,"text":format!("{args} high water ").repeat(300)}));
    (rt, world)
}

/// Adds words once, after the third step.
struct Adds(Person<fn(&Value) -> &'static str>, Rc<World>, bool);
impl Interaction for Adds {
    fn emit(&mut self, event: Value) {
        self.0.emit(event);
    }
    fn approve(&mut self, _: Value) -> String {
        "once".into()
    }
    fn steer(&mut self) -> Vec<Steer> {
        if self.2 || self.1.asked.borrow().len() < 3 {
            return vec![];
        }
        self.2 = true;
        vec!["Use metres, not feet".to_owned().into()]
    }
}

fn summaries(events: &[Value]) -> Vec<&Value> {
    let events = events.iter();
    events
        .filter(|event| event["type"] == "compacted")
        .collect()
}

#[test]
fn added_words_tasks_and_a_summary_outlive_more_summaries_and_a_restart() {
    let (mut rt, world) = reading(40, 16_384, NOTES);
    let mut ui = Adds(person(|_| "once"), world.clone(), false);
    rt.turn("Read the tides", &AtomicBool::new(false), &mut ui)
        .unwrap();
    assert!(summaries(&ui.0.1).len() >= 2, "{:?}", summaries(&ui.0.1));
    let knows = |body: &Value| {
        let read = body["messages"].to_string();
        for (words, times) in [
            ("Use metres, not feet", 1),
            ("The north pier is dry at six", 1),
            ("Read each tide table", 1),
            // The newest work is there word for word, and the oldest is not.
            ("39.md", 1),
            ("\\\"0.md", 0),
        ] {
            let count = read.matches(words).count();
            assert_eq!(count.min(1), times, "{words}: {read}");
        }
        assert_eq!(read.matches("Use metres, not feet").count(), 1);
    };
    knows(world.asked.borrow().last().unwrap());

    let (_, _, state) = world.kept.take().pop().unwrap();
    let (mut rt, world) = reading(0, 16_384, NOTES);
    rt.host.script.borrow_mut().pop_front(); // the list of tasks was made before
    let since = Since {
        steers: vec!["Use metres, not feet".into()],
        ..Since::default()
    };
    let asked = Asked {
        input: "Read the tides",
        typed: "Read the tides",
        references: &[],
        beside: "",
        overheard: None,
        submission: Submission::default(),
        ran: None,
    };
    let go = AtomicBool::new(false);
    rt.resume(state, since, asked, &go, &mut person(|_| "once"))
        .unwrap();
    knows(&world.asked.borrow()[0]);
}

#[test]
fn work_that_no_summary_covers_stays_whole_while_it_fits() {
    // Due for a summary at a third of the window, and far from filling it.
    let (mut rt, world) = reading(12, 65_536, "It went well.");
    rt.host.settings.compact_percent = 30;
    rt.host.conv.data["summary"] = json!("The user wants the harbour of Brest.");
    let mut ui = person(|_| "once");
    rt.turn("Read the tides", &AtomicBool::new(false), &mut ui)
        .unwrap();
    let told = summaries(&ui.1);
    assert!((1..=3).contains(&told.len()), "{told:?}");
    assert!(told.iter().all(|event| event["failed"] == true), "{told:?}");
    let asked = world.asked.borrow();
    let rows = asked.last().unwrap()["messages"].as_array().unwrap();
    let results = rows.iter().filter(|row| row["role"] == "tool");
    let long = results.filter(|row| row["content"].as_str().unwrap().len() > 8000);
    assert_eq!(long.count(), 12);
    // Neither does the chat before it.
    assert!(json!(rows).to_string().contains("harbour of Brest"));
}
