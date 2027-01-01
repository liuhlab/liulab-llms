# Changelog

Every change worth knowing about, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Version numbers are CalVer tags
of the form `vYYYY.M.PATCH`, and the tag is where the version comes from — nothing here
sets one.

## [Unreleased]

## [2027.1.0] - 2027-01-01

### Added

- The lab gateway now serves `"gemini"` and `"openai"` decision models alongside `"typesafe"`
  on `/jev`, for closed-question calls from `Meter.jev` and `Unit.jev`. Questions of type
  `"noul"`, `"choice"` and `"score"` keep one request form and one reply shape across all
  three providers. The gateway reads `GEMINI_API_KEY` for Gemini and `OPENAI_API_KEY` for
  OpenAI. It translates OpenAI's decisions list into Jev's answer shape, and leaves
  unanswered or refused questions out of `answers`. TypeSafe cache keys do not change. This
  arrives with an upgrade of the lab gateway and needs no new client.
- A settings file can price a model for one route alone under `[prices."<route>:<model>"]`,
  such as `[prices."jev:gpt-6-luna"]`. A model that serves both `/chat` and `/jev` can bill
  zero output cost on `/jev` and keep its `/chat` output price. The lab gateway's settings
  now price `gemini-helium`, `gemini-decision-2` and `jev:gpt-6-luna`, and the gateway setup
  steps include `GEMINI_API_KEY`.

## [2026.11.10] - 2026-11-26

### Added

- `TaskReader.holder` says whether another process holds the task. It returns a
  `TaskHolder` with that process's user, process ID, host and start time, or None when no
  process holds it. It judges a holder gone by the rule a writing open uses: its process has
  ended on this host, or its holder file has gone two minutes untouched. Each read looks
  again and writes nothing, so a gone holder's file stays until a writing open deletes it.
  `TaskHolder` is exported from `labllm`.

## [2026.11.9] - 2026-11-26

### Added

- `TaskReader` opens a task only to read it: where each pass stands, and what each unit
  answered. It needs no gateway and no `UnitKind`, since every read takes the kind's name. It
  writes nothing and takes no hold, so it reads while a pass in another process holds the
  task. A folder with no task raises `NoTask`, a state file in an older layout raises
  `UnknownLayout`, and a read kept waiting by a write raises `TaskBusy`. `Task`'s reads take
  the kind's name too.
- `TaskReader` raises `TaskNeedsRepair`, from the open or any read, when a pass was killed in
  the middle of a write. Waiting does not clear it, as it clears `TaskBusy`: open the task
  once with `Task`, which repairs the file, then read again. `TaskNeedsRepair` is exported
  from `labllm`.
- `PASS_ENDINGS`, `ENDINGS` and `NOT_ENDINGS` are exported from `labllm`.
- `reply_json` reads the JSON value out of the text of a chat reply sent with no schema, as a
  call to a DeepSeek model with thinking on must be. It reads the whole text as JSON, or else
  the one fenced block in it, and ignores the prose around that block. Any other reply raises
  `ReplyNotJson`, a `ValueError` whose message says why: no JSON, a block never closed, more
  than one block, or a block that is not JSON. It never picks an object out of prose.

### Changed

- The fake gateway in `labllm.testing` now refuses every chat call the lab gateway refuses
  from the call alone, with the same message, before the provider function runs. The one
  that matters most: a DeepSeek call with thinking on and a schema or tools. A test of such a
  call now fails as the live call does, instead of passing. Both gateways share the check,
  `labllm.wire.check_chat`.
- A chat call with a content part that is not `text`, `image_url` or `file`, such as an
  Anthropic document sent by URL, is now refused before it is sent. The ceiling counted such
  a part only at the bytes of its JSON, which can fall far short of what the provider bills.
  The refusal arrives with an upgrade of the lab gateway; the fake gateway in
  `labllm.testing` refuses it in this version.

## [2026.11.8] - 2026-11-24

### Changed

- A PDF now counts against a meter at its own pages, not at 1,000 pages. Before, each PDF a
  call carried counted as 0.225 US dollars, so a long PDF cut into short parts used up a
  ceiling far faster than DeepSeek's real charge. Word and PowerPoint files, and a PDF that
  is locked or damaged, still count as 1,000 pages. The gateway extra now installs `pypdf`
  to count the pages. The fake gateway in `labllm.testing` counts them the same way when
  `pypdf` is installed, and as 1,000 pages when it is not.

## [2026.11.7] - 2026-11-24

### Added

- A DeepSeek chat call can carry PDF, Word, PowerPoint and Excel files. Build each one's
  content block with `labllm.files.file_part`, and check a file's size before downloading it
  with `labllm.files.max_bytes`. An upgraded lab gateway uploads the file for DeepSeek to read
  and counts what it may cost against the meter's ceiling. A file for another provider, of
  another type, or over DeepSeek's size limit is refused before anything is sent. The fake
  gateway in `labllm.testing` takes file calls by the same rules.
- `Meter.agent` runs an agent: chat calls in a loop with a list of `Tool`s, each a name, a
  description, a JSON Schema of its arguments and your own function. When the model asks for
  a tool, your function runs and its result goes back to the model. The loop ends when the
  model gives its final answer, which DeepSeek's strict mode holds to the `schema` if you
  gave one; as with `chat`, the client does not check it. It raises
  `StepLimitReached` when the model still asks for tools at the step limit you set, and
  `UnknownTool` when it asks for a tool you did not give; neither runs a tool from that step.
  Several agents may run at once on one meter and share its ceiling. Each step is cached like
  any chat call, so a rerun replays a whole agent for free while your tools return the same
  results.
- The fake gateway in `labllm.testing` plays a model asking for tools: its provider function
  returns a list of `ToolCall`.
- The lab gateway sends an agent's tools to DeepSeek in its strict mode, and refuses tools
  for other providers, or a tool named `answer` beside a schema, before a paid call. Agents
  need this upgraded gateway. An older one drops the tools, pays for one step and caches its
  answer; the agent then raises `GatewayUnreachable` on that step, and again whenever the
  upgraded gateway replays it.

## [2026.11.6] - 2026-11-22

### Fixed

- A chat call with an image no longer counts the image's encoded bytes against its meter's
  ceiling, so a large screenshot fits a small ceiling. Each image counts as the most its
  provider charges for one image. A call with an image for a provider the gateway has no
  rule for is refused before it is sent. The fix arrives with an upgrade of the lab gateway
  and needs no new client; the fake gateway in `labllm.testing` follows it in this version.

## [2026.11.5] - 2026-11-22

### Added

- `Meter.chat` takes OpenAI text and image content blocks. For a DeepSeek call with a schema,
  an upgraded lab gateway uses a strict function call with thinking off instead of JSON mode.
  The request form and cache key stay unchanged.

## [2026.11.4] - 2026-11-21

### Added

- `Meter.chat` takes `replicate`, to send the same request again on purpose and get a fresh
  answer. Replicate 1 is the plain request. Each later replicate is kept under its own
  number, so a rerun replays every one as it was first answered. The lab gateway needs no
  upgrade.

## [2026.11.3] - 2026-11-21

### Fixed

- An OpenAI call refused because the account's credit or a spending limit is used up now
  stops at once, as a refusal for `insufficient_quota` already did. The gateway used to take
  these refusals for a busy provider and send the call again. The fix arrives with an
  upgrade of the lab gateway and needs no new client.
- A chat call with a `schema` to a DeepSeek model no longer fails when its prompt lacks the
  word "json". DeepSeek takes no schema, so the gateway asks it for JSON, and DeepSeek refuses
  that unless a message says "json". When none does, the gateway now adds one instruction
  that carries the schema. No cache key changes. The fix arrives with an upgrade of the lab
  gateway and needs no new client.

## [2026.11.2] - 2026-11-18

### Added

- `run_pass` takes `on_end`, a function it calls once for each unit as the unit's outcome is
  recorded, with the unit's key, ending, reason and cost. A progress line can use it.

## [2026.11.1] - 2026-11-18

### Added

- A tutorial that walks one unit kind from its declaration through a pass, a pass with a
  stronger model, and a person's review, with its tests on the fake gateway.
- A page on reaching the lab gateway through an SSH tunnel.
- `Task.passes` reads back every pass of a kind: what it was started with, how it ended, its
  counts and its spend. A pass killed before it ended is listed too.
- `Task.keys` with no endings lists every unit a task has seen, including units that were
  only ever unfinished or held.
- `run_pass` takes a short `note`, kept with the pass and returned by `Task.passes`. State
  files of older layouts upgrade when opened, with no note on their passes.

### Changed

- State files move to layout 3. Opening a task with this version upgrades its file in place,
  and 2026.11.0 can no longer open it, even if this version only read it.
- Tests now have time limits: 2 seconds for one test and 45 seconds for the whole run. A test
  marked `slow` is exempt and runs only with `pixi run test-slow`. CI is one job that runs only
  on pull requests that are ready for review, not on drafts or on pushes to `main`.

### Fixed

- A pass stops at the first request the gateway rejects, such as one for a misspelled model,
  unless the unit kind's code catches the error. Before, every unit sent the same bad request
  and the pass reported that it ran to its end. The stop reason is `rejected`, and the new
  `stop_message` in a pass's result holds the message of the error that stopped it.

## [2026.11.0] - 2026-11-09

The first release.

### Added

- The lab gateway, under the `gateway` extra: one service that holds the provider keys, sends
  every model call, keeps every attempt in PostgreSQL and replays any request it has answered
  before at no cost.
- The engine: declare a unit kind as one plain function, run a pass over many units from your
  own command, stop cleanly at a ceiling, and resume by running the same command again.
- Off-peak-only passes, which send DeepSeek calls only in its half-price hours.
- The call layer: open a meter with a dollar ceiling and make blocking chat and Jev calls through
  the lab gateway, with `labllm.testing.FakeGateway` standing in for it in tests.
- The review queue and reviews: list the units a person must look at, and save a person's
  answer or drop to a file per kind that the repo commits to git.
- The gateway keeps every caller under each provider's rate limits, waiting rather than
  refusing, and tries a busy provider again for a few minutes. Each reply says how many
  attempts it took.
