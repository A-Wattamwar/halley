# Session cassettes

> **Design.** No command on this page is built yet. Three pieces of `record` are, in
> `sdk-py/halley_sdk/session/`: the cassette's directory (`cassette.py`), deriving the
> events file and the view from it (`stage.py`, `derive.py`), and how a plugin is found
> (`plugin.py`). The page says what will be built, in what order, and what it will not do.

## Goal

Record a whole coding-agent session, play it back, and continue from any point in it.

- **Record everything:** each prompt, reply and reasoning entry; each tool call with its
  arguments and result, MCP tools included; each permission decision; and the memory the agent
  held.
- **Play:** step through a recorded session in order.
- **Fork:** start a new session from a chosen point of a recorded one, with the conversation
  and the memory as they were at that point.

A cassette cannot hold all of that for every harness. What it does not hold is listed under
[What a session cassette does not hold](#what-a-session-cassette-does-not-hold).

Halley's existing cassettes record the model calls of an application and replay them in CI
([fixture format](fixture-format.md)). A session cassette records a session of a harness such as
Kiro CLI, Claude Code or Cursor. The two are separate, and both stay.

## What a session cassette is

A directory, one for a session and the forks made from it. It is named by the id of the first
of them, the root session:

```
<root session id>/
  raw/<session id>/       kept: the harness's own files of each session, byte for byte
    grows/<name>            a file that only grows: one copy, added to
    rewritten/<name>/       a file the harness rewrites: each version, as <number>-<sha256>
  blobs/sha256/           kept: files read from disk, such as memory files, stored by content
  halley.jsonl            kept: Halley's own entries: file snapshots, savepoints and forks
  .lock                   an empty file that a run locks while it adds to the cassette
  session.atif-e.jsonl    derived: ATIF v2.0 events, in order
  session.atif.jsonl      derived: a view of the events, steps with their tool actions
```

The format is the [Agent Trajectory Interchange Format](https://github.com/harbor-framework/atif),
an open format for agent runs, read and written with its `atif` Python package. Halley adds
only what ATIF leaves open, as extension records under its own namespace. There is one
exception, the parent of a fork, described under [Fork](#fork).

Four rules:

- **What is kept is never rewritten.** `raw/`, `blobs/` and `halley.jsonl` are only added to.
  A correction to one of Halley's entries is a new entry that points at the one it corrects.
- **What is derived can be derived again.** The events file is made from `raw/` by the
  plugin's adapter, with Halley's entries placed in it: as extension records, and for a fork
  as a trajectory event that names its parent. The view is made from the events. Neither
  holds anything that is not in what is kept, so when the mapping improves, both are made
  again. `record` derives them each time it has added something. The events file holds
  the root session's events first, then each other session's, in the order of the
  session ids.
- **An event is named the same way every time.** An event that comes from a line of a log
  names that line, by file, line number and digest. One that comes from a file the harness
  rewrites names the file and the version, by its number and its digest: a file changed back
  to what it was has two versions of one digest, and a version's number does not change once
  it is kept. An adapter makes the id of an
  event, and of a trajectory, from what the harness's files hold for it, such as the line's
  own id, and not from the order in which it was read. So an id is the same however much a
  log has grown since, in this version of the adapter and in later ones. An entry of
  Halley's names its event by trajectory id and event id.
- **Files read from disk are stored once**, under the SHA-256 of their content, at
  `blobs/sha256/<first two hex digits>/<64 hex digits>`. That is where ATIF's archive layout
  puts a blob, so a blob reference resolves from the cassette's directory, where the view
  is. What came from the harness's own files stays in `raw/` and is not copied to `blobs/`.

Deriving is checked before it replaces anything. If an entry of Halley's would name an event
that is no longer there, the new events file is not put in place, the last one stays, and the
command names those entries. What is kept is not touched, so nothing is lost and `record`
goes on adding to it. The way on is a correction: a new entry that names the event the old
one now belongs to. The check reads corrections.

Both files are made before either is put in place. If the adapter fails, or what it wrote
is not ATIF events, or `atif` cannot make the view from them, neither is replaced and the
command says why. Then the events file is put in place, and the view straight after it. A
run stopped between the two, by a kill or by an error, leaves the new events beside the
last view until a later run derives. What the adapter or `atif` reports without failing
does not stop the files from being made; the command passes it on.

These are git's techniques: content addressing, parent pointers and named references.

| Git | Session cassette |
| :-- | :-- |
| Object named by its hash | A blob under `blobs/sha256/` |
| Commit with a parent | An event after the one before it; a fork that names the event it left from |
| Branch | A fork: an ATIF trajectory with a parent trajectory |
| Tag | A savepoint: a name and a note on one event |
| History is not rewritten | What is kept is only added to |

## Memory

Memory is the text a harness loads into an agent from files: instructions, rules, notes the
agent writes for later sessions.

A cassette records two things about it, and they are not the same.

- **Held memory:** the memory as the harness loaded it into the agent. A harness may load its
  files once and use that text for the whole session, read them again as the session goes on,
  or do some of each. Halley does not assume which. Where the harness's log holds what was
  loaded, the plugin's adapter reads it from the log. Held memory is then derived, as any
  event is, and its bytes are in `raw/`.
- **A file snapshot:** the name and digest of each memory file as it was on disk at a moment.
  It is one of Halley's entries, and its bytes go to `blobs/`. It names the last event of the
  session that `record` had brought in at that moment, and the time it was taken. `record`
  takes one each time it runs; run from the harness's hook, that is the end of every turn.
  `savepoint` takes one when it names the last event of its session. A file can change
  without the session doing it, so what was on disk cannot be worked out afterwards; it has
  to be read when it is.

A fork gets the memory the session held at the point it leaves from, as far as the cassette
has it. The plugin says what that was:

- **Where the log holds what was loaded,** the fork gets that. For a harness that loads its
  files once, it is the same memory at every point of the session, however the files have
  changed since.
- **Where the harness reads its files again and its log does not hold what it read,** the
  cassette has only file snapshots. The fork gets the earliest one that names the point's
  event or a later one: the first taken after the point. That is what was on disk then,
  which is not always what the harness had last read. If there is none, `fork` stops.
- **Where the plugin cannot say,** `fork` stops and says so. A harness that loads its files
  once and logs nothing of them is such a case. For that harness a file snapshot is not what
  the session held; for one that reads its files again it is the nearest thing there is.

Starting a fork from the files as they are now is a different thing. `fork` does it only when
told to, by an option that says so.

## Commands

| Command | What it does |
| :-- | :-- |
| `halley session record` | Imports a session from a harness into a cassette, and takes a file snapshot. Run again, it adds what is new. |
| `halley session play` | Prints a cassette in order: prompts, reasoning, tool calls and results, replies. Can stop at an event. |
| `halley session savepoint` | Names an event, with a required note. On the last event of its session it also takes a file snapshot. |
| `halley session fork` | Starts a new session from a savepoint or an event, with the conversation up to it and the memory the session held there, as far as the cassette has it. |

Recording is meant to run from a harness hook at the end of each turn, so it does not depend on
anyone remembering, and so every turn has a file snapshot from when it ended. Two runs on one
cassette do not overlap: the second waits for the first to finish.

The files a harness keeps for a session are of two kinds, and the plugin says which is which.
Some only grow, as a log does: `record` copies such a file and, run again, adds what it has
gained. Others the harness rewrites, such as a file of settings: `record` copies such a file
again whenever it has changed, each version under its digest. The versions are numbered from
1 in the order `record` saw them, and the number is in each version's name, so their order
needs no index. A file changed back to what it was is a version of its own. Each file keeps
the name it has in its session, under `grows/` or `rewritten/`. The adapter reads both kinds.

A harness that writes a file in place can be part-way through when `record` reads it. So a
rewritten file that has changed is read twice, with a short pause between, and kept only if
the two readings are the same. If they keep differing, the file is left for a later run, and
`record` says so. A file that never holds still for the length of the pause is never kept.
This makes a part-written version unlikely and does not rule it out: a file left part-written
for longer than the pause, such as one cut to nothing and not yet written, is kept as a
version. The whole file follows as the next version when `record` runs again.
If a file that only grows no longer begins with what `raw/` holds, because the harness cut or
rewrote it, `record` leaves its copy as it is, adds nothing to it, and says so. It still
takes its file snapshot.

## Harness support

The session commands are the same for every harness. What differs by harness lives in a plugin:
a separate Python package that Halley finds once it is installed. It is found by an entry
point in the group `halley.session_plugins`, named for the harness, which names a class or a
function that gives the plugin. If two installed packages give different plugins for one
harness, Halley stops and names both. A plugin does not have to import Halley. A plugin gives
four things.

- **The files of a session:** where the harness keeps them, which only grow, and which it
  rewrites. The plugin's `session_files` gives, for a session's id, each file's name in the
  session and the absolute path it is at now, or `None` for a session the harness does not
  have. The files are laid out for the adapter in one directory, so Halley refuses an answer
  in which two files have one name, or one file is named where the directory of another
  would be.
- **An adapter** that turns the harness's files into ATIF events. It is an adapter for the `atif`
  package, so it also works with that package on its own. The `atif` package ships adapters for
  other harnesses, among them Claude Code, Codex CLI and Cursor. Halley calls it once for each
  session of a cassette, through `import_path`, the call by which an `atif` adapter reads a
  path. The adapters `atif` ships do not have that call, so a plugin for one of their
  harnesses adds it. The adapter is given four things:
  - a directory that holds the session's files as the harness keeps them, each under the
    name it has in its session, and a file the harness rewrites as its newest version. The
    files are the cassette's own under other names, so the adapter reads them and does not
    write to them. Halley compares each file's size, modification time and mode before and
    after the call, and stops if one differs;
  - a file to write the session's events to. It has to open with the line that says it
    holds ATIF events and then hold one JSON object on each line, not compressed. That is
    less than `atif` reads, because the sessions' events are joined into one file;
  - the session's id, in `options.session_id`;
  - which version of each rewritten file it was given, in
    `options.adapter_options["halley.versions"]`: by the file's name, the version's `number`
    and its `sha256`. An event made from such a file names the version with them. Its id
    stays what it was at the version before, so an entry that names it still finds it.

  In one events file a trajectory's id is its own, so the trajectories of a session have
  ids that no other session of the cassette uses. Halley stops if two sessions share one.
- **The memory:** which files to snapshot, when the harness reads them, and what memory the
  session held at an event.
- **A launcher** that fixes the id of a new session and starts it from a fork point.

### What a plugin looks like

Of the four things, Halley asks for two today: the files of a session and the adapter. A
plugin that gives them is an object with two methods, `session_files` and `adapter`. Its
package names it in `pyproject.toml`, under the harness's name:

```toml
[project.entry-points."halley.session_plugins"]
some-harness = "some_package:SomePlugin"
```

```python
from pathlib import Path
from types import SimpleNamespace


class SomePlugin:
    def session_files(self, session_id):
        directory = Path.home() / ".some-harness" / "sessions" / session_id
        if not directory.is_dir():
            return None  # the harness has no such session
        return SimpleNamespace(
            growing={"log.jsonl": directory / "log.jsonl"},  # files that only grow
            rewritten={"settings.json": directory / "settings.json"},  # files the harness rewrites
        )

    def adapter(self):
        return SomeAdapter()


class SomeAdapter:  # in a real plugin, an adapter written for the `atif` package
    def import_path(self, source, destination, *, options=None):
        ...
```

`session_files` gives an object with the attributes `growing` and `rewritten`. Each is a
mapping from a file's name in the session to the absolute path it is at. The two are read as
attributes, so a dict with `growing` and `rewritten` as its keys is refused. `adapter()` gives
the adapter, which has to have `import_path`.

The first plugin is for Kiro CLI. It is a separate, private package and is not in this
repository.

## Play is not replay

`halley ci` replays an application: it runs the code again and answers its model calls from the
cassette. A session is not re-run that way: replay needs the model's raw requests and
responses, and a harness's log is not assumed to hold them. `halley session play` shows what
happened. To get new output from an earlier point, fork.

## Fork

A fork is a new session of the harness, with files of its own. It is recorded in the cassette
of the session it was made from. Its files go under `raw/` beside its parent's. Its events go
into the same events file, as a trajectory that names its parent trajectory and the event it
left from. A fork of a fork goes into that cassette too. The parent is not changed.

One cassette holds a session and its forks because ATIF resolves a parent only inside one
file. Tried with `atif` 2.0.0:

- **Both in one events file:** the view fills the fork's `parent_step_id` and lists the fork
  in its parent's `child_trajectory_ids`. This holds when the two have different session ids,
  when the parent's events go on after the fork's begin, and for a fork of a fork.
- **The fork in a file of its own:** the events file validates, but in the view
  `parent_step_id` is not filled and no parent lists the fork. If the fork is marked as
  leaving out its parent's steps (`parent_steps_excluded`), the view fails validation.

ATIF reads a fork's parent from fields of a trajectory event of the fork, not from an
extension record. So the entry for a fork in `halley.jsonl` holds the new session's id, the
parent trajectory and the event left from, and deriving adds a trajectory event for the fork
that names its parent, with an id made from the entry. This is the one place where Halley
writes ATIF's own fields. ATIF does not report a parent that is not in the file, so the check
before a new events file is put in place covers a fork's parent too.

Starting the forked session differs by harness, so it is the work of the plugin's launcher.
The launcher fixes the new session's id before the session starts, and `fork` writes its entry
with that id first. `record` then knows the session is a fork from its first turn. Halley gives
the launcher the conversation up to the fork point and the memory for that point, and it
starts the harness from them. If the launcher fails, the entry stays and names a session
with no events. A session started as a fork by any other means has no entry, and `record`
gives it a cassette of its own. A launcher can break when its harness changes; the cassette
does not depend on it.

## What a session cassette does not hold

What a harness logs differs from one harness to the next. This page claims nothing about any
one of them; each plugin says what its harness's log holds. A cassette does not hold:

- **The model's full reasoning**, where the harness stores a summary.
- **The model's raw requests and responses**, where the harness does not log them.
- **Who answered a permission prompt**, where the harness records only the answer.
- **Changes made outside the session** to files the agent later reads.
- **The memory a session held**, where the harness's log does not hold what was loaded. For a
  harness that loads its files once, `fork` stops. For one that reads them again, a fork gets
  a file snapshot, and a file that changed between the harness's last read and that snapshot
  is wrong in it.
- **The files as they were at an event.** A file snapshot is the disk when `record` or
  `savepoint` ran, which is after the event it names. The time it was taken is in it.

## Not designed yet

- **What a fork's own log repeats.** A harness may write the conversation a fork started from
  into the fork's log. Whether those lines become steps of the fork's trajectory, or are left
  out and the fork marked as leaving out its parent's steps, is open.
- **A harness that gives a session its id only once it has started.** Its hook could run
  `record` before `fork` has written its entry, and the fork would get a cassette of its own.
- **A file that only grows, cut or rewritten by its harness.** `record` adds nothing to its
  copy of such a file. How to bring in what the harness wrote in its place is open.
- **The earlier versions of a file the harness rewrites.** The adapter is given the newest.
  The versions before it stay in `raw/`, and nothing is derived from them yet.
- **Removing one thing from a cassette and keeping the rest,** such as a credential. What is
  kept is only added to, so the whole cassette has to go, forks included.

## Privacy

A recording holds everything typed or read in the session, credentials included.

- Cassettes are written under `~/.halley/sessions/`, or the directory named by
  `HALLEY_SESSIONS_DIR`. That directory can be inside a git work tree. `record` then refuses
  to write, unless git ignores the path. It checks each time it runs, and it checks the
  default directory as it does any other, since a home directory can be a work tree. Where it
  cannot ask git, it refuses a directory that has a `.git` above it.
- The work tree is one that shows from the directory, by a `.git` in it or above it. When
  `GIT_DIR` or `GIT_WORK_TREE` is set, it is also the tree git works on where `record` is
  run, with those variables. A tree that only a repository somewhere else names, by its
  `core.worktree` or a `--work-tree` option, shows in neither way and is not refused.
  Someone who keeps a home directory in git that way has to have that repository ignore the
  sessions directory.
- `HALLEY_SESSIONS_DIR` has to hold an absolute path. A `~` in it is not expanded.
- A cassette's directories are made with mode 700 and its files with 600, whatever the umask
  is, so only the user who recorded can read them.
- Nothing is uploaded.
- To remove what a recording holds, delete its cassette. That removes the session and every
  fork recorded in it; a fork that got a cassette of its own has to be deleted too. The
  harness's own log still holds the text, and while the hook runs, the next `record` brings
  the session back from it. ATIF can mark a field as redacted in the events and the view, but
  the text would still be in `raw/`, so that is not removal.
- The fixtures in this repository's tests are written by hand. No recorded session is committed.

## Requirements

The session commands are Python. They are an optional extra of the Python package,
`halley-sdk[session]`, which brings in the `atif` package and needs Python 3.12. A plugin is a
package installed beside it.

So `halley session` needs an environment: a Python 3.12 or later with the extra and the
harness's plugin installed. The `halley` command runs it with the interpreter named by
`HALLEY_PYTHON`, or with `python3` from `PATH`. If that Python is too old, or lacks the extra
or a plugin for the harness, the command stops and says which.

Cassettes are kept on a file system that has hard links and tells case apart. Where names that
differ only in case are one path, as on macOS by default, two sessions or two files of a
session so named are taken for one, and nothing says so. The same holds for names that differ
only in the Unicode form of a letter, as `é` in one code point and in two. A plugin's answer
with such a pair of names is not refused.

Today's commands do not need the SDK installed. They put its source directory on `PYTHONPATH`,
and the two that run Python themselves use `python3` from `PATH`. They stay as they are, and
the record/replay shim keeps working on Python 3.10.

## Build order

One pull request each, stacked. The Kiro CLI plugin is built beside them, in its own package.

1. This page.
2. `record`: the cassette directory, blobs, the view, and how a plugin is found. It is a stack
   of pull requests of its own. The cassette directory is the first, deriving the events
   file and the view is the second, and how a plugin is found is the third.
3. `play`.
4. `savepoint`, and file snapshots at a savepoint and at each `record`.
5. `fork`.
6. The hook that records at the end of each turn.
