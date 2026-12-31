//! `shim.base_urls` in `halley.config.json` reaches the agent as `HALLEY_PROVIDER_BASE_URLS` (#5).
//!
//! The agent is `python3`, which writes what it was given to a file. No provider is called.

use std::path::{Path, PathBuf};
use std::process::{Command, Output};

struct Project {
    root: PathBuf,
}

impl Project {
    fn new(name: &str, base_urls: serde_json::Value) -> Self {
        use std::hash::BuildHasher;
        let token = std::collections::hash_map::RandomState::new().hash_one(name);
        let root = std::env::temp_dir().join(format!("halley-cli-base-urls-{name}-{token:016x}"));
        std::fs::create_dir_all(root.join("fixtures")).unwrap();
        std::fs::write(
            root.join("fixtures/empty.json"),
            r#"{"fixture_format_version": 1, "observations": [], "invariants": {}}"#,
        )
        .unwrap();
        let seen = root.join("seen");
        let agent = format!(
            "import os; open({:?}, 'a').write(repr(os.environ.get('HALLEY_PROVIDER_BASE_URLS')) + '\\n')",
            seen.to_str().unwrap()
        );
        let mut shim = serde_json::json!({"provider": "openai", "replay_env_var": "HALLEY_MODE"});
        if !base_urls.is_null() {
            shim["base_urls"] = base_urls;
        }
        let config = serde_json::json!({
            "agent": {"command": ["python3", "-c", agent], "fixture_slug": "recorded"},
            "shim": shim,
            "fixtures_dir": "fixtures",
        });
        std::fs::write(root.join("halley.config.json"), config.to_string()).unwrap();
        Self { root }
    }

    fn halley(&self, args: &[&str], environment: &[(&str, &str)]) -> Output {
        let sdk_py = Path::new(env!("CARGO_MANIFEST_DIR")).join("../sdk-py");
        let mut command = Command::new(env!("CARGO_BIN_EXE_halley"));
        command
            .args(args)
            .current_dir(&self.root)
            .env("HALLEY_SDK_PY_PATH", sdk_py)
            .env_remove("PYTHONPATH")
            .env_remove("HALLEY_PROVIDER_BASE_URLS");
        for (name, value) in environment {
            command.env(name, value);
        }
        command.output().unwrap()
    }

    fn seen(&self) -> String {
        std::fs::read_to_string(self.root.join("seen")).unwrap_or_default()
    }
}

impl Drop for Project {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

#[test]
fn record_and_ci_give_the_agent_the_base_urls() {
    let project = Project::new(
        "given",
        serde_json::json!(["http://localhost:8080/v1", "https://llm.example.invalid/v1"]),
    );
    for args in [&["record"][..], &["ci", "--junit", "results.xml"][..]] {
        let done = project.halley(args, &[]);
        assert!(
            done.status.success(),
            "{}",
            String::from_utf8_lossy(&done.stderr)
        );
    }
    let line = "'http://localhost:8080/v1\\nhttps://llm.example.invalid/v1'\n";
    assert_eq!(project.seen(), line.repeat(2));
}

#[test]
fn without_base_urls_the_agent_keeps_its_own() {
    let project = Project::new("none", serde_json::Value::Null);
    let done = project.halley(
        &["record"],
        &[("HALLEY_PROVIDER_BASE_URLS", "http://mine.example/v1")],
    );
    assert!(
        done.status.success(),
        "{}",
        String::from_utf8_lossy(&done.stderr)
    );
    assert_eq!(project.seen(), "'http://mine.example/v1'\n");
}

#[test]
fn a_base_url_that_is_not_one_url_stops_the_run_before_the_agent() {
    let project = Project::new(
        "bad",
        serde_json::json!(["http://a.example/v1 http://b.example"]),
    );
    let done = project.halley(&["record"], &[]);
    assert_eq!(done.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&done.stderr).contains("shim.base_urls"));
    assert_eq!(project.seen(), "");
}
