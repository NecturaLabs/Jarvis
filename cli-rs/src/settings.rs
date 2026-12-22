//! What the agent needs from the client's settings.
use crate::Profile;
use jarvis_engine::Settings;

impl Profile {
    pub fn agent(&self) -> Settings {
        let built_in = Settings::default();
        let coding = |key: &str, default| {
            self.setting("coding", "chat")
                .and_then(|table| table.get(key)?.as_integer()?.try_into().ok())
                .unwrap_or(default)
        };
        Settings {
            denied: self
                .setting("boundaries", "classes")
                .and_then(|classes| classes.as_table_like())
                .into_iter()
                .flat_map(|classes| classes.iter())
                .filter(|(_, class)| class.as_str() == Some("deny"))
                .map(|(tool, _)| tool.to_owned())
                .collect(),
            reply_tokens: coding("reply_tokens", built_in.reply_tokens),
            thinking_tokens: self.number("chat", "thinking_tokens", built_in.thinking_tokens),
            thinking_raised_tokens: coding(
                "thinking_raised_tokens",
                built_in.thinking_raised_tokens,
            )
            .max(self.number("coding", "reasoning_budget_tokens", 4096))
            .max(self.number("chat", "thinking_raised_tokens", 4096)),
            temperature: self
                .setting("coding", "temperature")
                .and_then(|value| value.as_float()),
            request_timeout: self.seconds("coding", "request_timeout_s", 600., 1., 86400.),
            command_seconds: self
                .setting("coding", "shell")
                .and_then(|shell| shell.get("timeout_s")?.as_integer())
                .unwrap_or(built_in.command_seconds),
            max_time: self.seconds("chat", "max_seconds", 600., 10., 3600.),
            max_steps: self.number("chat", "max_steps", built_in.max_steps),
            max_tool_calls: self.number("chat", "max_tool_calls", built_in.max_tool_calls),
            compact_percent: self.number("chat", "auto_compact_percent", built_in.compact_percent),
            memory_tokens: self
                .setting("chat", "memory_tokens")
                .and_then(|value| value.as_integer()?.try_into().ok()),
            keep_work: self.text("chat", "memory_detail", "full") == "full",
            show_tests: self
                .setting("chat", "project_line")
                .and_then(|value| value.as_bool())
                != Some(false),
            day_clock: self.text("chat", "time_format", "12h") == "24h",
            number_format: self
                .text("chat", "number_format", &built_in.number_format)
                .to_owned(),
        }
    }
}
