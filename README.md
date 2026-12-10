# Flotilla

![Flotilla's three blue boats](assets/flotilla/logo.svg)

Mention **@flotilla** in Slack or send it a DM to start an agent in your configured repository. In a channel, mention **@flotilla** on each follow-up to continue the thread’s session. Flotilla edits its status message as the agent works and delivers the answer and files in that thread.

With the Conductor client, the agent runs on your Mac. With a headless client, it runs Claude, Codex, or Antigravity in its configured repository on a cloud machine. Flotilla routes each new Slack thread to the first summoner’s default or named profile. Sessions are multiplayer: registered teammates can prompt the same agent. Its owner controls approvals, interruption and session replacement.

## Install

Follow the [client setup guide](docs/connect-client.md) to pair your Mac or Daytona worker. The [server deployment guide](docs/client-server-deployment.md) covers hosting, migration and rollback. The server holds the Slack credentials. Clients connect outbound and keep their own agent sign-ins.

For a new Slack app installation, use `slack-manifest.json` and put the variables
from `.env.example` in the server's private `.env`, never on the Mac client.
An existing installation can use the same Slack app and bot user ID. Update its display name and bot name to match the manifest, then upload the [Flotilla app icon](assets/flotilla/slack-icon.png).

## Use

DM Flotilla `sessions` to see your open Slack sessions across profiles. Each entry shows the model, status, opening message, and a link back to the thread.

Invite **Flotilla** to the channel and mention it in a message.

Use [`[code]` in a discussion](docs/connect-client.md#hand-a-discussion-off-to-a-code-channel) to start the work in a dedicated Slack code channel.

```text
@flotilla [fable][high] investigate this bug
@flotilla [queue] also add a focused regression test
@flotilla [steer] inspect the API contract first
@flotilla [new][astra][max][fast] start a session with this model
@flotilla [verbose] include tool activity in the thread
@flotilla [close]
@flotilla [new] start a fresh workspace for the next task
```

For new Mac sessions, the built-in model and effort defaults are Fable 5.2 and high. A follow-up while the agent is working goes into its running turn; `[queue]` waits and starts a separate turn afterward. An idle agent starts either kind immediately. Model tokens include `[fable]` → Fable 5.2, `[haiku]` → Haiku 5.5 (1M), `[opus]` → Opus 5.5, `[astra]` → GPT-6.2 Astra, `[sol]` → GPT-6.2 Sol, `[terra]` → GPT-6.1 Terra, `[luna]` → GPT-6 Luna, `[sonnet]` → Sonnet 5.5, and `[alpha]` → OpenCode Zen's Union Alpha Free. Fable 5.2 supports `[fast]` and effort through `[ultracode]`; Haiku 5.5 supports effort through `[max]` and standard speed. Alpha uses Conductor's OpenCode integration through ACP, independent of picker favorites; effort uses the provider default and fast mode is unavailable. A `[models]` table in the server’s `config.toml` overrides the built-in Mac aliases. Model selection applies when a session starts; use `[new][fable]` or `[new][haiku]` to select the new models from an existing thread. Explicit Fable 5.1 and Haiku 4.5 labels remain supported for existing sessions and custom aliases.

The same model tokens work on headless profiles, except for `[alpha]`, which requires Conductor. Start a GPT-6.2 Sol session with `[profile:daytona][sol]` or an Opus 5.5 session with `[profile:daytona][opus]`. Choose the default repo and model in the [client configuration](docs/connect-client.md#configure-a-client). On an Antigravity-enabled profile, use `[hydrogen]`, `[neon]`, or `[carbon]` for the corresponding Gemini 4 model at medium effort, or `[argon]` for Orchestrator (Argon). On a current headless worker, reply in the thread to steer a running agent. Prefix a reply with `[queue]` to save it for the next turn. Older queue-only workers still queue untagged replies.

The prompt encourages agents to @mention people they address directly or need action from, using real Slack user IDs from the thread or Slack tools. The relevant person may be someone other than the dispatcher.

The tokens must lead the prompt, after an optional bot mention. Model, effort, and fast mode are configured when a session starts; use `[new]` to change them. Verbose stays enabled in the Slack thread. `[queue]` applies to the message it prefixes. The next untagged message steers if the session supports steering. Model/effort/fast selection is best effort; mismatches appear in the status. Unknown bracket tokens remain prompt text. `[close]` archives the mapped workspace and may stop its running agent. `[new]` maps the thread to a new workspace; any older active turn still delivers its own result.

If Conductor cannot save a checkpoint during `[close]`, the workspace stays open. After checking the worktree, send a new `[close]` to retry the safe archive.

On Conductor 0.100, the Mac client can send through the desktop composer using macOS Accessibility. Each Slack thread stays bound to its native Conductor chat. Earlier builds can use the native dispatcher. Headless workers use the Claude, Codex, and Antigravity CLIs directly. [Mac setup](docs/connect-client.md#pair-a-mac)

## Recovery and diagnostics

Every message has an emoji/status header, optional detail, and optional agent content:

```text
⏳ Waiting · preview deployment · 1 background job

The preview is building. I'll verify the fix after it deploys.
```

The header follows Creating workspace, Starting, Thinking, Working, Waiting, Queued, Done, Needs attention, Failed, Reconnecting, Archiving, or Archived. Header changes preserve the latest agent update. Verbose tool messages and long-answer continuations use the same format.

A result with outstanding background jobs is an interim update. The bridge tracks job completion/failure/cancellation and the agent's resumed response, including across restarts. Done requires a result, no outstanding tracked jobs or pending callback, and two seconds at rest. Job failure alone does not mean the agent has failed. A subsequent queued turn may run while the previous turn's final answer is delivered.

After steering pickup is confirmed, the run's status, content, and background-job tracking move into the new acknowledgment below your steering message. The older response is deleted, so the final answer and any continuations appear below the steer. Queued follow-ups keep the previous run's message through Done and get separate messages. Needs attention reports actionable bridge failures and explicit agent question events; blocked states are not inferred from ordinary prose. The native runner also reconciles tracked jobs after a crash: jobs missing from the recovered runner no longer keep Slack waiting. A resumed agent is Working until its new result; an agent that has stopped without a new result needs attention.

This handoff also applies when steering a run that is waiting on background work and Conductor assigns the follow-up a new native turn ID. The bridge checks job/callback state immediately before that follow-up, then transfers ownership before processing its output. A previous run that already finished its work keeps its separate reply, even if its Done update has not reached Slack yet.

In the split deployment, Daytona's private state directory contains `bridge.sqlite`, `remote.sqlite`, upload snapshots, `daemon.lock`, and `daemon.log`. The Mac retains `native.sqlite` (commands and pause intent), `native-heartbeat.json`, `native-attachment.json` (the loopback address and token of the installed frontend), its client log, and launchd startup logs. Treat all logs and state as private because prompts, tool descriptions, and results can contain sensitive information.

Incoming Slack messages are durably deduplicated by workspace/channel/message timestamp, including overlapping mention and message events. Restart recovery resumes queued/running turns and partially delivered results. Native sends have stable IDs and a durable command journal. Recovery checks both accepted messages and the native outbox before resubmitting an interrupted operation; workspace creation also reuses its original identity. Slack and local SQLite cannot commit atomically: deterministic Slack message IDs reduce duplicate posts, but this is not an exactly-once transport.

A heartbeat watchdog declares the Socket Mode connection lost after 120 seconds without a new pong, after a sleep of 30 seconds or more, or after five transport errors. Repeated socket creation does not reset the pong deadline. The Slack service then replaces the connection in-process, with backoff. The server supervisor restarts the process if the service loop cannot replace the connection within 60 seconds or no connection stays stable for 3 minutes. The split deployment keeps the Mac's native attachment separate from Slack reconnection. Persisted turns resume either way.

The server also checks the owner's DM history every minute for missing top-level requests from the last five minutes, allowing ten seconds for normal event delivery. Recovery uses the same durable message identity as Socket Mode, so overlapping delivery and restarts cannot dispatch a second copy. It skips edits, thread replies, and other users; channel mentions and longer outages are not backfilled. History API failures or stale scans appear as `intake_recovery` warnings in server monitoring. Intake logs record message/event IDs and acceptance or rejection reasons without prompts or file URLs. A healthy socket alone does not prove a particular message was received.

Agent content uses Slack's native [Markdown blocks](https://docs.slack.dev/reference/block-kit/blocks/markdown-block/): headings, bold/italics (including nested emphasis), strikethrough, links, ordered/unordered lists, task lists, block quotes, dividers, tables, inline code, and fenced code blocks. All heading levels display at the same size; images become links. Code language tags enable syntax highlighting. The live status header stays above the formatted content, including on edits and continuations. Notification and accessibility fallback text is retained. If Slack rejects a Markdown payload (for example, more than 50 rendered blocks), the full text is delivered using Slack's basic text formatting instead.

Replies split at Markdown boundaries to respect both message length and Slack's rendered-block limit. Headings and ordinary paragraphs stay intact; long lists split between items, and tables split between rows with repeated column headers (up to 99 data rows per table). Oversized paragraphs reopen emphasis, links, and inline code on continuation pages. Long fenced code blocks retain their language tag and split between lines when possible. Each continuation retains its status header and uses the existing resumable delivery bookkeeping. The text fallback above is a last resort for Markdown Slack still rejects, rather than the normal way of handling long or heading-heavy replies. An individual table row or URL larger than a message may not retain its original formatting. Status updates are coalesced to at most one per 1.5 seconds per turn; rate-limit responses honor Slack's retry delay.

Final replies can include files using ordinary Markdown anywhere in the answer:

~~~markdown
Fixed the dashboard:

![Updated dashboard](.context/dashboard.png)

Download the [results](.context/results.csv).
~~~

Relative paths start at the session’s workspace root, even when an agent changes
directories. For example, a report created under `outputs/` can be shared as
`[report.csv](outputs/report.csv)`. Absolute paths and local file URLs also work.
Images using PNG, JPEG, or GIF render inline, and other files get
downloadable Slack links and attachments on the same reply. Web links, source locations
such as app.py:42 or app.py#L42, and examples inside code blocks stay unchanged.
Only link local files intended for everyone in the Slack conversation.

The bridge waits for the final answer and all tracked background work, snapshots the
selected files on the client running the session, transfers them to the server, and shows **📤 Sending · N files** while uploading. Steering follows the
replacement reply; queued requests retain separate files. Upload IDs and progress survive
restarts. Missing files or uploads that fail after bounded retries preserve the answer
and show Needs attention with a reason beside each unavailable file. Limits are 10 distinct
files per reply and 25 MiB per file; unsupported image formats remain downloadable files.
Snapshots are removed after delivery. The app needs **files:write** for uploads and
**files:read** to recover ambiguous finalization and retrieve file links; reinstall the
Slack app after adding these scopes to an existing installation.

## CLI

```sh
flotilla doctor
flotilla server run
flotilla client run
flotilla session new 'investigate the failing test'
flotilla session send SESSION_ID 'add a regression test' --queue
flotilla session tail SESSION_ID --follow
flotilla session archive SESSION_ID
```

Use `flotilla --root CONFIG_DIRECTORY …` to select a config explicitly. The
installed Mac client provides a `flotilla` wrapper in `~/.local/bin`. From a
checkout, run the CLI with `uv run flotilla`. `doctor` checks the configured
server or client. `server run` and `client run` run foreground services.

Session commands operate on the running Mac or headless client. `session new`
uses its configured repository and returns the session ID. On a headless worker,
pass `--engine` and `--model` to select an engine and its native model ID.
CLI sends use the configured send mode unless you pass `--queue` or `--steer`.
For the exact commands and options, run `flotilla --help` or
`flotilla session --help`.

See [the validation record](docs/client-server-validation.md) for test and live deployment evidence. Design and original constraints: [SPEC.md](SPEC.md).

## Native recovery

Queue pause/resume intent is written durably before the native action is acknowledged. Reattachment restores that intent, so a newer stop wins over an older send retry. While the daemon is away the frontend applies your actions directly and reports the latest one per session when a daemon returns. A pre-existing queue with unknown intent is left paused. A new explicit send follows Conductor’s normal resume behavior. Slack shows a paused queued message as Needs attention.

Quitting Conductor may kill its background shell jobs; the bridge does not rerun their commands automatically. It reconciles the live runner and transcript and updates Slack accordingly. Recovering lost plan-mode approval callbacks is out of scope.

The native integration uses Conductor’s internal frontend services and validates them at attachment. App updates are allowed; an incompatible interface reports a reconnect/attachment error instead of switching to UI automation. See [the implementation and validation record](docs/conductor-native-bridge.md).

On Mac, start the client before using session commands. `flotilla client install --prepare-only` builds a separate runtime for inspection. `flotilla doctor` checks native attachment.

## Development

See [Testing and merge protection](docs/testing.md) for the component boundaries,
behavioral coverage, focused local checks, and required-CI configuration.

Planned work is tracked in [next steps](docs/next-steps.md).
