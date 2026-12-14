//! The panel's side of a7a-search (tools/board/a7a-search): SearXNG, the web search of the board's own assistant,
//! running on the board (127.0.0.1:8888). Like the Voice tab with a7a-voice, the panel keeps no file of its own here:
//! it reads `a7a-search status` and runs `a7a-search setup` (the guide's and the settings' "Set up web search"), so
//! the setup's progress and the settings file each have one owner.

use crate::voice::Setup;
use serde_json::Value;

const PROGRAM: &str = "a7a-search";
/// What the panel shows when it cannot ask a7a-search at all.
pub const NOT_INSTALLED: &str = "a7a-search is not installed (package a7a-board-tools)";
/// Where a7a-search's SearXNG answers, and where the Assistant looks when its settings name no other address.
pub const BOARD_URL: &str = "http://127.0.0.1:8888";

/// What `a7a-search status` prints: set up or not, the service running and enabled at log-in, the settings file, a
/// setup at work (or why it stopped).
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Status {
    pub ready: bool,
    /// an older SearXNG than the package's is set up (and still answers): a setup updates it
    pub update: bool,
    pub running: bool,
    pub enabled: bool,
    /// ~/.config/a7a-search/settings.yml, as a7a-search names it
    pub settings: String,
    pub setup: Option<Setup>,
    /// why the panel could not ask a7a-search (not installed, its status failed)
    pub error: String,
    /// the panel has asked at least once (until then the guide says nothing it does not know)
    pub known: bool,
}

impl Status {
    /// Tolerant: what is missing or of another type takes its default; text that is not JSON gives the defaults.
    pub fn parse(s: &str) -> Status {
        let v: Value = serde_json::from_str(s).unwrap_or(Value::Null);
        let flag = |k: &str| v[k].as_bool().unwrap_or(false);
        Status {
            ready: flag("ready"),
            update: flag("update"),
            running: flag("running"),
            enabled: flag("enabled"),
            settings: v["settings"].as_str().unwrap_or_default().to_string(),
            setup: Setup::from_json(&v["setup"]),
            error: String::new(),
            known: true,
        }
    }

    pub fn missing(why: &str) -> Status {
        Status { error: why.to_string(), known: true, ..Default::default() }
    }

    /// A setup at work now (its progress, no error).
    pub fn setting_up(&self) -> bool {
        self.setup.as_ref().is_some_and(|s| s.error.is_empty())
    }
}

/// a7a-search's state. Blocking (a Python start, about 0.1 s on the board): through the panel's worker.
pub fn status() -> Status {
    match std::process::Command::new(PROGRAM).arg("status").stdin(std::process::Stdio::null()).output() {
        Ok(o) if o.status.success() => Status::parse(&String::from_utf8_lossy(&o.stdout)),
        Ok(o) => {
            let err = String::from_utf8_lossy(&o.stderr);
            Status::missing(&format!("a7a-search status failed: {}", err.trim().lines().last().unwrap_or("no message")))
        }
        Err(_) => Status::missing(NOT_INSTALLED),
    }
}

/// Downloads SearXNG, writes the recommended settings when there are none, starts it and checks it (a minute or two):
/// its answer, for the panel's log. The progress meanwhile: `status`.
pub fn setup() -> String {
    crate::sys::command(PROGRAM, &["setup"])
}

/// Started again after a log-in where it was switched off (`a7a-search on`).
pub fn on() -> String {
    crate::sys::command(PROGRAM, &["on"])
}

/// The panel's screenshots and --demo: set up and answering.
pub fn demo() -> Status {
    Status { ready: true, running: true, enabled: true, settings: "~/.config/a7a-search/settings.yml".into(), known: true, ..Default::default() }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_what_a7a_search_prints() {
        let s = Status::parse(r#"{"ready": true, "running": true, "enabled": true, "url": "http://127.0.0.1:8888",
                                  "settings": "/home/radxa/.config/a7a-search/settings.yml", "setup": null}"#);
        assert_eq!((s.ready, s.running, s.enabled, s.known), (true, true, true, true));
        assert_eq!(s.settings, "/home/radxa/.config/a7a-search/settings.yml");
        assert!(s.setup.is_none() && !s.setting_up());
    }

    #[test]
    fn a_setup_at_work_and_one_that_stopped() {
        let s = Status::parse(r#"{"ready": false, "setup": {"fraction": 0.35, "step": "installing its Python packages (150 MB)"}}"#);
        assert!(s.setting_up());
        assert_eq!(s.setup.as_ref().unwrap().fraction, 0.35);
        let s = Status::parse(r#"{"setup": {"fraction": 0.0, "step": "", "error": "could not download SearXNG: no connection to github.com"}}"#);
        assert!(!s.setting_up());
        assert!(s.setup.unwrap().error.contains("github.com"));
    }

    #[test]
    fn tolerant_of_anything_else() {
        let s = Status::parse("not json");
        assert_eq!((s.ready, s.running, s.known), (false, false, true));
        assert!(Status::parse(r#"{"ready": false, "update": true, "running": true}"#).update);
        let s = Status::parse(r#"{"ready": "yes", "running": 1, "setup": "half"}"#);
        assert_eq!((s.ready, s.running, s.setup), (false, false, None));
        assert_eq!(Status::missing(NOT_INSTALLED).error, NOT_INSTALLED);
    }
}
