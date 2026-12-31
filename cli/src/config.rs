use anyhow::Result;
use serde::Deserialize;
use std::path::Path;

/// Top-level `halley.config.json` schema.
#[allow(dead_code)]
#[derive(Debug, Deserialize)]
pub struct HalleyConfig {
    /// How to launch the user's agent.
    pub agent: AgentConfig,

    /// Provider interception shim configuration.
    pub shim: ShimConfig,

    /// Relative path to the fixtures directory (default: "halley/fixtures").
    #[serde(default = "default_fixtures_dir")]
    pub fixtures_dir: String,

    /// Tool definitions with safety annotations.
    #[serde(default)]
    pub tools: Vec<ToolConfig>,

    /// Replay-mode defaults.
    #[serde(default)]
    pub replay: ReplayDefaults,
}

#[allow(dead_code)]
#[derive(Debug, Deserialize)]
pub struct AgentConfig {
    /// Command to run the agent, e.g. ["python", "agent.py"].
    pub command: Vec<String>,

    /// Working directory for the agent command (relative to config file).
    #[serde(default)]
    pub cwd: Option<String>,

    /// Slug for the recorded fixture (default: derived from run_id).
    #[serde(default)]
    pub fixture_slug: Option<String>,
}

#[allow(dead_code)]
#[derive(Debug, Deserialize)]
pub struct ShimConfig {
    /// Provider/client to intercept (e.g. "openai").
    pub provider: String,

    /// Environment variable the shim reads to determine mode.
    #[serde(default = "default_replay_env_var")]
    pub replay_env_var: String,

    /// Base URLs of the provider, besides api.openai.com, Azure's hosts and `OPENAI_BASE_URL`:
    /// a gateway, a proxy, a model served on localhost. The shim records and replays every
    /// request under one of them.
    #[serde(default)]
    pub base_urls: Vec<String>,
}

impl ShimConfig {
    /// The value of `HALLEY_PROVIDER_BASE_URLS` for the agent: the base URLs, one per line.
    ///
    /// Each has to be one `http://` or `https://` URL with a host. One with white space or a
    /// control character in it would be read as more than one, or not at all, so it is refused
    /// here, before the agent starts, rather than reported by the shim while it runs.
    pub fn base_urls_env(&self) -> anyhow::Result<Option<String>> {
        for url in &self.base_urls {
            let url = url.trim();
            let lower = url.to_ascii_lowercase();
            let rest = lower
                .strip_prefix("http://")
                .or_else(|| lower.strip_prefix("https://"));
            let has_host =
                rest.is_some_and(|r| !r.is_empty() && !r.starts_with(['/', '?', '#', ':']));
            if !has_host || url.chars().any(|c| c.is_whitespace() || c.is_control()) {
                anyhow::bail!(
                    "shim.base_urls: {url:?} is not one http:// or https:// URL with a host"
                );
            }
        }
        if self.base_urls.is_empty() {
            return Ok(None);
        }
        Ok(Some(
            self.base_urls
                .iter()
                .map(|u| u.trim())
                .collect::<Vec<_>>()
                .join("\n"),
        ))
    }
}

#[allow(dead_code)]
#[derive(Debug, Deserialize)]
pub struct ToolConfig {
    /// Tool name (must match the `tool_name` in observations).
    pub name: String,

    /// If true, this tool has side effects that cannot be safely replayed
    /// without an explicit override. Used in Day 3 tool-effect-safe replay.
    #[serde(default)]
    pub irreversible: bool,
}

#[allow(dead_code)]
#[derive(Debug, Deserialize)]
pub struct ReplayDefaults {
    /// Default replay mode: "pure", "hybrid", or "record".
    #[serde(default = "default_mode")]
    pub mode: String,

    /// Metric headroom factor for invariant evaluation (default: 1.2).
    #[serde(default = "default_headroom")]
    pub headroom: f64,
}

impl Default for ReplayDefaults {
    fn default() -> Self {
        Self {
            mode: default_mode(),
            headroom: default_headroom(),
        }
    }
}

fn default_fixtures_dir() -> String {
    "halley/fixtures".into()
}
fn default_replay_env_var() -> String {
    "HALLEY_MODE".into()
}
fn default_mode() -> String {
    "pure".into()
}
fn default_headroom() -> f64 {
    1.2
}

/// Load and parse `halley.config.json` from the given path.
pub fn load(path: &Path) -> Result<HalleyConfig> {
    let contents = std::fs::read_to_string(path)?;
    let cfg: HalleyConfig = serde_json::from_str(&contents)?;
    Ok(cfg)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_minimal_config() {
        let json = r#"{
            "agent": { "command": ["python", "agent.py"] },
            "shim":  { "provider": "openai" }
        }"#;
        let cfg: HalleyConfig = serde_json::from_str(json).unwrap();
        assert_eq!(cfg.agent.command, vec!["python", "agent.py"]);
        assert_eq!(cfg.shim.provider, "openai");
        assert_eq!(cfg.fixtures_dir, "halley/fixtures");
        assert_eq!(cfg.replay.headroom, 1.2);
        assert!(cfg.shim.base_urls.is_empty());
        assert_eq!(cfg.shim.base_urls_env().unwrap(), None);
    }

    #[test]
    fn parse_base_urls() {
        let json = r#"{
            "agent": { "command": ["python", "agent.py"] },
            "shim":  { "provider": "openai", "base_urls": ["http://localhost:8080/v1", " https://gw.example/openai "] }
        }"#;
        let cfg: HalleyConfig = serde_json::from_str(json).unwrap();
        assert_eq!(
            cfg.shim.base_urls_env().unwrap().as_deref(),
            Some("http://localhost:8080/v1\nhttps://gw.example/openai")
        );
    }

    #[test]
    fn an_upper_case_scheme_is_a_url() {
        let json = r#"{"agent": {"command": ["python"]}, "shim": {"provider": "openai", "base_urls": ["HTTPS://GW.example/v1"]}}"#;
        let cfg: HalleyConfig = serde_json::from_str(json).unwrap();
        assert_eq!(
            cfg.shim.base_urls_env().unwrap().as_deref(),
            Some("HTTPS://GW.example/v1")
        );
    }

    #[test]
    fn a_base_url_that_is_not_one_url_is_refused() {
        for bad in [
            r#""""#,
            r#""http://a.example/v1 http://b.example""#,
            r#""localhost:8080/v1""#,
            r#""ftp://files.example/""#,
            r#""http://""#,
            r#""https:///v1""#,
            r#""http://a.example/\u001fv1""#,
            r#""http://?x""#,
            r#""http://#x""#,
            r#""http://:80/v1""#,
        ] {
            let json = format!(
                r#"{{"agent": {{"command": ["python"]}}, "shim": {{"provider": "openai", "base_urls": [{bad}]}}}}"#
            );
            let cfg: HalleyConfig = serde_json::from_str(&json).unwrap();
            assert!(cfg.shim.base_urls_env().is_err(), "{bad}");
        }
    }

    #[test]
    fn parse_full_config() {
        let json = r#"{
            "agent": { "command": ["python", "agent.py"], "cwd": "examples/reasoning-agent-python" },
            "shim":  { "provider": "openai", "replay_env_var": "HALLEY_MODE" },
            "fixtures_dir": "halley/fixtures",
            "tools": [
                { "name": "calculator", "irreversible": false },
                { "name": "send_email", "irreversible": true }
            ],
            "replay": { "mode": "hybrid", "headroom": 1.5 }
        }"#;
        let cfg: HalleyConfig = serde_json::from_str(json).unwrap();
        assert_eq!(cfg.tools.len(), 2);
        assert!(cfg.tools[1].irreversible);
        assert_eq!(cfg.replay.mode, "hybrid");
        assert!((cfg.replay.headroom - 1.5).abs() < f64::EPSILON);
    }
}
