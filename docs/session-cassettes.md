# Session cassettes

> **Design.** Nothing on this page is built. It says what will be built, in what order, and
> what it will not do.

## Goal

Record a whole coding-agent session, play it back, and continue from any point in it.

- **Record everything:** each prompt, reply and reasoning entry; each tool call with its
  arguments and result, MCP tools included; each permission decision; and the memory the agent
  started with.
- **Play:** step through a recorded session in order.
- **Fork:** start a new session from a chosen point of a recorded one, with the conversation
  and the memory as they were at that point.

Halley's existing cassettes record the model calls of an application and replay them in CI
([fixture format](fixture-format.md)). A session cassette records a session of a harness such as
Kiro CLI, Claude Code or Cursor. The two are separate, and both stay.

## What a session cassette is

A directory, one per session:

```
<session id>/
  session.atif-e.jsonl    the record: ATIF v2.0 events, appended in order
  session.atif.jsonl      a view: steps with their tool actions, rebuilt from the record
  raw/                    the harness's own log files, byte for byte
  blobs/sha256/<digest>   content-addressed bytes: memory files, large outputs
```

The format is the [Agent Trajectory Interchange Format](https://github.com/harbor-framework/atif),
an open format for agent runs, read and written with its `atif` Python package. Halley adds
only what ATIF leaves open, as extension records under its own namespace.

Three rules:

- **The record is never rewritten.** A correction is a new record that points at the one it
  corrects.
- **Every event that comes from a line of the log names it**, by line number and digest. If
  the mapping improves, the record is rebuilt from `raw/`.
- **Bytes are stored once**, under the SHA-256 of their content.

These are git's techniques: content addressing, parent pointers and named references.

| Git | Session cassette |
| :-- | :-- |
| Object named by its hash | A blob under `blobs/sha256/` |
| Commit with a parent | An event after the one before it; a fork that names the event it left from |
| Branch | A fork: an ATIF trajectory with a parent trajectory |
| Tag | A savepoint: a name and a note on one event |
| History is not rewritten | The record is append-only |

## Memory

Memory is the set of files a harness loads into an agent at the start of a session:
instructions, rules, notes the agent keeps between sessions.

A **memory snapshot** is an extension record: the event it belongs to, and the name and digest
of each file or text it holds. The bytes go to `blobs/`.

- **At the start of a session:** taken from the harness's log when the log holds the opening
  context.
- **At the end of every turn:** taken by reading the files at that moment, when recording runs
  from the harness's hook. A file that has not changed adds no bytes: they are already in
  `blobs/`.
- **At a savepoint:** taken the same way, at the moment the savepoint is named.

A file can change between two events without the session doing it, so the memory at a point
cannot be worked out afterwards; it has to be read when it is. A fork takes the last snapshot
at or before the point it leaves from. With recording run from the hook, that is the memory as
it was at the end of a turn or at a savepoint, and the nearest earlier snapshot for a point
inside a turn.

## Commands

| Command | What it does |
| :-- | :-- |
| `halley session record` | Imports a session from a harness into a cassette, and snapshots the memory files as they are when it runs. Run again, it appends what is new. |
| `halley session play` | Prints a cassette in order: prompts, reasoning, tool calls and results, replies. Can stop at an event. |
| `halley session savepoint` | Names an event, with a required note, and takes a memory snapshot. |
| `halley session fork` | Starts a new session from a savepoint or an event, with the conversation up to it and the memory of the last snapshot at or before it. |

Recording is meant to run from a harness hook at the end of each turn, so it does not depend on
anyone remembering, and so every turn has the memory it ended with.

## Harness support

The session commands are the same for every harness. What differs by harness lives in a plugin:
a separate Python package that Halley finds once it is installed. A plugin gives three things.

- **An adapter** that turns the harness's log into ATIF events. It is an adapter for the `atif`
  package, so it also works with that package on its own. The `atif` package ships adapters for
  other harnesses, among them Claude Code, Codex CLI and Cursor.
- **The memory files** to snapshot: the files the harness loaded into the agent.
- **A launcher** that starts a session from a fork point.

The first plugin is for Kiro CLI. It is a separate, private package and is not in this
repository.

## Play is not replay

`halley ci` replays an application: it runs the code again and answers its model calls from the
cassette. A harness log does not hold the model's raw requests and responses, so a session
cannot be re-run that way. `halley session play` shows what happened. To get new output from an
earlier point, fork.

## Fork

A fork is recorded as a new trajectory that names its parent and the event it left from. The
parent is not changed.

Starting the forked session differs by harness, so it is the work of the plugin's launcher.
Halley gives it the conversation up to the fork point and the memory files of the snapshot, and
it starts the harness from them. A launcher can break when its harness changes; the cassette
does not depend on it.

## What a session cassette does not hold

- **The model's full reasoning**, where the harness stores a summary.
- **The model's raw requests and responses.**
- **Who answered a permission prompt**, where the harness records only the answer.
- **Changes made outside the session** to files the agent later reads.

## Privacy

A recording holds everything typed or read in the session, credentials included.

- Cassettes are written outside any repository, under `~/.halley/sessions/` or the directory
  named by `HALLEY_SESSIONS_DIR`.
- Nothing is uploaded.
- The fixtures in this repository's tests are written by hand. No recorded session is committed.

## Requirements

The `atif` package needs Python 3.12. Session cassettes are an optional extra of the Python
package; the record/replay shim keeps working on Python 3.10.

## Build order

One pull request each, stacked. The Kiro CLI plugin is built beside them, in its own package.

1. This page.
2. `record`: the cassette directory, blobs, the view, and how a plugin is found.
3. `play`.
4. `savepoint`, and memory snapshots at a savepoint and at each `record`.
5. `fork`.
6. The hook that records at the end of each turn.
