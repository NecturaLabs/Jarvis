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
            max_steps: self
                .number("chat", "max_steps", built_in.max_steps)
                .min(100),
            max_tool_calls: self
                .number("chat", "max_tool_calls", built_in.max_tool_calls)
                .min(200),
            max_lookups: built_in.max_lookups,
            idle_answers: built_in.idle_answers,
            result_chars: built_in.result_chars,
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

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    fn read(config: &str) -> Settings {
        let profile = Profile {
            config: Default::default(),
            state: Default::default(),
            cache: Default::default(),
            settings: config.parse().unwrap(),
        };
        profile.agent()
    }

    #[test]
    fn an_empty_config_gives_the_built_in_limits() {
        assert_eq!(
            format!("{:?}", read("")),
            format!("{:?}", Settings::default())
        );
        assert_eq!(read("").budget("high"), (8192, 8192));
        assert_eq!(read("").budget("low"), (8192, 1024));
    }

    #[test]
    fn every_limit_comes_from_its_own_key() {
        let set = read(
            "[boundaries.classes]\nweb_read='deny'\nweather='allow'\n\
             [chat]\nthinking_tokens=100\nmax_seconds=20\nmax_steps=3\nmax_tool_calls=4\n\
             auto_compact_percent=50\nmemory_tokens=900\nmemory_detail='brief'\n\
             project_line=false\ntime_format='24h'\nnumber_format='dot'\n\
             [coding]\ntemperature=0.5\nrequest_timeout_s=30\nshell={timeout_s=60}\n\
             chat={reply_tokens=700,thinking_raised_tokens=9000}\n",
        );
        assert!(set.denies("web_read") && !set.denies("weather"));
        assert_eq!(set.budget("low"), (700, 100));
        assert_eq!(set.budget("high"), (700, 9000));
        assert_eq!((set.max_steps, set.max_tool_calls), (3, 4));
        assert_eq!((set.compact_percent, set.memory_tokens), (50, Some(900)));
        assert_eq!(set.max_time, Duration::from_secs(20));
        assert_eq!(set.request_timeout, Duration::from_secs(30));
        assert_eq!((set.command_seconds, set.temperature), (60, Some(0.5)));
        assert!(!set.keep_work && !set.show_tests && set.day_clock);
        assert_eq!(set.number_format, "dot");
    }
}
