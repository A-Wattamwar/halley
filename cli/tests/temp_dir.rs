//! A run of `halley` leaves nothing in the temporary directory, however it ends (#7).
//!
//! Each test runs the binary in a project of its own, with `TMPDIR` set to a directory of
//! its own, and looks at what is in that directory afterwards. The agent is `python3`, which
//! loads the shim from the run's `sitecustomize.py`, as a real agent does. It calls no
//! provider, so no test needs an HTTP library or a network.

use std::path::{Path, PathBuf};
use std::process::{Command, Output};

/// A project with a config, one fixture with no observations, and a `TMPDIR` of its own.
/// Both are removed when it is dropped.
struct Project {
    root: PathBuf,
    tmp: PathBuf,
}

impl Project {
    /// `agent_exit` is the status the agent exits with.
    fn new(name: &str, agent_exit: i32) -> Self {
        Self::with_agent(name, &format!("import sys; sys.exit({agent_exit})"))
    }

    /// `agent` is the Python the agent runs.
    fn with_agent(name: &str, agent: &str) -> Self {
        use std::hash::BuildHasher;
        let token = std::collections::hash_map::RandomState::new().hash_one(name);
        let root = std::env::temp_dir().join(format!("halley-cli-test-{name}-{token:016x}"));
        let tmp = root.join("tmp");
        std::fs::create_dir_all(root.join("fixtures")).unwrap();
        std::fs::create_dir_all(&tmp).unwrap();
        std::fs::write(
            root.join("fixtures/empty.json"),
            r#"{"fixture_format_version": 1, "observations": [], "invariants": {}}"#,
        )
        .unwrap();
        let config = serde_json::json!({
            "agent": {
                "command": ["python3", "-c", agent],
                "fixture_slug": "recorded",
            },
            "shim": {"provider": "openai", "replay_env_var": "HALLEY_MODE"},
            "fixtures_dir": "fixtures",
            "tools": [],
            "replay": {"mode": "pure", "headroom": 1.2},
        });
        std::fs::write(root.join("halley.config.json"), config.to_string()).unwrap();
        Self { root, tmp }
    }

    fn halley(&self, args: &[&str]) -> Output {
        self.halley_in(&self.tmp, args)
    }

    /// Run the binary with `TMPDIR` set to `tmp`.
    fn halley_in(&self, tmp: &Path, args: &[&str]) -> Output {
        let sdk_py = Path::new(env!("CARGO_MANIFEST_DIR")).join("../sdk-py");
        Command::new(env!("CARGO_BIN_EXE_halley"))
            .args(args)
            .current_dir(&self.root)
            .env("TMPDIR", tmp)
            .env("HALLEY_SDK_PY_PATH", sdk_py)
            .env_remove("PYTHONPATH")
            .output()
            .unwrap()
    }

    /// The names in the project's `TMPDIR`.
    fn left(&self) -> Vec<String> {
        let mut names: Vec<String> = std::fs::read_dir(&self.tmp)
            .unwrap()
            .map(|entry| entry.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        names.sort();
        names
    }
}

impl Drop for Project {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn stderr(output: &Output) -> String {
    String::from_utf8_lossy(&output.stderr).into_owned()
}

#[test]
fn a_replay_that_passes_leaves_nothing() {
    let project = Project::new("ci-pass", 0);
    let done = project.halley(&["ci", "--junit", "results.xml"]);
    assert!(done.status.success(), "{}", stderr(&done));
    assert!(stderr(&done).contains("ALL PASSED"), "{}", stderr(&done));
    assert_eq!(project.left(), Vec::<String>::new());
}

#[test]
fn a_replay_whose_agent_fails_leaves_nothing() {
    let project = Project::new("ci-fail", 3);
    let done = project.halley(&["ci", "--junit", "results.xml"]);
    assert_eq!(done.status.code(), Some(1), "{}", stderr(&done));
    assert!(
        stderr(&done).contains("agent exited with 3"),
        "{}",
        stderr(&done)
    );
    assert_eq!(project.left(), Vec::<String>::new());
}

#[test]
fn a_recording_that_passes_leaves_nothing() {
    let project = Project::new("record-pass", 0);
    let done = project.halley(&["record"]);
    assert!(done.status.success(), "{}", stderr(&done));
    assert_eq!(project.left(), Vec::<String>::new());
}

#[test]
fn a_recording_whose_agent_fails_leaves_nothing() {
    let project = Project::new("record-fail", 3);
    let done = project.halley(&["record"]);
    assert_eq!(done.status.code(), Some(1), "{}", stderr(&done));
    assert!(
        stderr(&done).contains("agent exited with 3"),
        "{}",
        stderr(&done)
    );
    assert_eq!(project.left(), Vec::<String>::new());
}

#[test]
fn a_diff_that_fails_leaves_nothing() {
    let project = Project::new("diff-fail", 0);
    let done = project.halley(&["diff", "no-such-fixture"]);
    assert_eq!(done.status.code(), Some(1), "{}", stderr(&done));
    assert!(
        stderr(&done).contains("Baseline fixture not found"),
        "{}",
        stderr(&done)
    );
    assert_eq!(project.left(), Vec::<String>::new());
}

#[test]
fn a_bisect_that_stops_leaves_nothing() {
    let project = Project::new("bisect-fail", 0);
    // A repository that is not there stops `bisect` before it runs git. A directory that is
    // there could be inside a work tree, and `bisect` would check out that tree's commits.
    let not_there = project.root.join("no-such-repository");
    let done = project.halley(&["bisect", "empty", "--repo", not_there.to_str().unwrap()]);
    assert_eq!(done.status.code(), Some(1), "{}", stderr(&done));
    assert!(
        stderr(&done).contains("canonicalizing --repo path"),
        "{}",
        stderr(&done)
    );
    assert_eq!(project.left(), Vec::<String>::new());
}

#[test]
fn keep_temp_keeps_the_directory_and_says_where_it_is() {
    let project = Project::new("keep", 0);
    let done = project.halley(&["--keep-temp", "ci", "--junit", "results.xml"]);
    assert!(done.status.success(), "{}", stderr(&done));
    let [kept] = project.left().try_into().expect("one directory is kept");
    let path = project.tmp.join(&kept);
    assert!(
        stderr(&done).contains(&format!(
            "kept the run's temporary directory: {}",
            path.display()
        )),
        "{}",
        stderr(&done)
    );
    assert!(path.join("sitecustomize.py").is_file());
    assert!(path.join("run-empty/served.json.d").is_dir());
}

#[test]
fn keep_temp_is_taken_after_the_command_too() {
    let project = Project::new("keep-after", 0);
    let done = project.halley(&["ci", "--junit", "results.xml", "--keep-temp"]);
    assert!(done.status.success(), "{}", stderr(&done));
    assert_eq!(project.left().len(), 1);
}

#[cfg(unix)]
#[test]
fn the_directory_is_the_runs_own_and_its_owners_alone() {
    use std::os::unix::fs::PermissionsExt;

    let project = Project::new("own", 0);
    for _ in 0..2 {
        let done = project.halley(&["--keep-temp", "ci", "--junit", "results.xml"]);
        assert!(done.status.success(), "{}", stderr(&done));
    }
    let left = project.left();
    assert_eq!(left.len(), 2, "two runs share a directory: {left:?}");
    for name in left {
        // `halley-shim-<pid>-<token>`: a later run that is given an earlier one's pid does not
        // get its name.
        let token = name.rsplit('-').next().unwrap();
        assert!(name.starts_with("halley-shim-"), "{name}");
        assert!(
            token.len() == 16 && token.chars().all(|c| c.is_ascii_hexdigit()),
            "{name}"
        );
        let mode = std::fs::metadata(project.tmp.join(&name))
            .unwrap()
            .permissions()
            .mode();
        assert_eq!(mode & 0o777, 0o700, "{name}");
    }
}

#[test]
fn a_temporary_directory_that_is_not_there_yet_is_made() {
    let project = Project::new("tmp-missing", 0);
    let missing = project.root.join("not-made-yet");
    let done = project.halley_in(&missing, &["ci", "--junit", "results.xml"]);
    assert!(done.status.success(), "{}", stderr(&done));
    assert!(stderr(&done).contains("ALL PASSED"), "{}", stderr(&done));
    assert_eq!(std::fs::read_dir(&missing).unwrap().count(), 0);
}

#[test]
fn a_diff_whose_runner_fails_leaves_nothing() {
    let project = Project::new("diff-runner-fail", 0);
    // A current cassette that is not JSON: the diff runner is started, and fails.
    std::fs::write(
        project.root.join("fixtures/empty-hybrid-1.json"),
        "not json",
    )
    .unwrap();
    let done = project.halley(&["diff", "empty"]);
    assert_eq!(done.status.code(), Some(1), "{}", stderr(&done));
    assert!(stderr(&done).contains("Traceback"), "{}", stderr(&done));
    assert_eq!(project.left(), Vec::<String>::new());
}

#[test]
fn a_bisect_that_confirms_no_bad_commit_leaves_nothing() {
    let project = Project::new("bisect-unconfirmed", 0);
    // A repository of two commits, and the fixture passes at both.
    let git = |args: &[&str]| {
        let done = Command::new("git")
            .args([
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.invalid",
            ])
            .args([
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=/dev/null",
            ])
            .args(args)
            .current_dir(&project.root)
            .output()
            .unwrap();
        assert!(done.status.success(), "git {args:?}: {}", stderr(&done));
    };
    git(&["init", "--quiet"]);
    git(&["add", "halley.config.json", "fixtures"]);
    git(&["commit", "--quiet", "-m", "one"]);
    git(&["commit", "--quiet", "--allow-empty", "-m", "two"]);
    let done = project.halley(&["bisect", "empty"]);
    assert_eq!(done.status.code(), Some(1), "{}", stderr(&done));
    assert!(
        stderr(&done).contains("could not confirm a single bad commit"),
        "{}",
        stderr(&done)
    );
    assert_eq!(project.left(), Vec::<String>::new());
}

#[cfg(unix)]
#[test]
fn a_directory_that_cannot_be_removed_stays_and_is_named() {
    use std::os::unix::fs::{MetadataExt, PermissionsExt};

    // The agent makes, in the run's directory, a directory that its owner cannot write to,
    // with a file in it. The run's directory is where the shim's `sitecustomize.py` is.
    let project = Project::with_agent(
        "unremovable",
        "import os, sitecustomize\n\
         held = os.path.join(os.path.dirname(sitecustomize.__file__), 'held')\n\
         os.mkdir(held)\n\
         open(os.path.join(held, 'file'), 'w').close()\n\
         os.chmod(held, 0o500)\n",
    );
    if std::fs::metadata(&project.root).unwrap().uid() == 0 {
        return; // root removes it all the same
    }
    let done = project.halley(&["ci", "--junit", "results.xml"]);
    let left = project.left();
    // So that the project can be removed, whatever the test finds.
    for name in &left {
        let held = project.tmp.join(name).join("held");
        let _ = std::fs::set_permissions(held, std::fs::Permissions::from_mode(0o700));
    }
    let [kept] = left.try_into().expect("the directory stays");
    let said = format!(
        "could not remove the run's temporary directory {}",
        project.tmp.join(&kept).display()
    );
    assert!(stderr(&done).contains(&said), "{}", stderr(&done));
}
