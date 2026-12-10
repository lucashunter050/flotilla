# Connect a client to Flotilla

Ask the Slack app operator for the server’s WebSocket URL and the release revision. The operator can enable your Slack member ID in the server’s `pairing_allowed_users` list or enable pairing for members of this Slack workspace. Each client gets its own credential. Agent credentials and repository access stay on the machine you pair.

To allow current and future active human members of the server’s Slack workspace to pair, set `pairing_allow_workspace_members = true` in the server config. The app uses its `users:read` scope to verify membership when someone DMs a pairing code. External Slack Connect users, deactivated accounts, and bots cannot pair through this setting. The owner and explicitly allowed member IDs keep their existing access.

## Pair a Mac

Open Conductor, add the repository you want the agent to work in, and sign in to the agent you plan to use. You’ll need Git and uv. Clone the [Flotilla repository](https://github.com/zeddybot/flotilla) and check out the revision your operator supplied. Run these commands from the Flotilla checkout. Substitute your server address and the absolute path of the repository you added to Conductor.

```sh
uv sync --frozen
uv run flotilla --root "$HOME/.config/flotilla" client connect wss://YOUR-SERVER \
  --profile laptop --repo /path/to/your/repo
```

Choose any available profile name. This guide uses `laptop`. Teammates can also use `mac`. For the server owner, `mac` is reserved for the original client.

Send the displayed `connect <code>` in a direct message to Flotilla from your own Slack account. The code expires after ten minutes. Return to the same checkout and finish setup.

```sh
uv run flotilla --root "$HOME/.config/flotilla" client connect --check
```

For Conductor 0.100, add `conductor_control = "accessibility"` at the top of `~/.config/flotilla/config.toml` before starting the service. Keep Conductor open and the Mac unlocked for Slack sends. Then install and check the client.

```sh
uv run flotilla --root "$HOME/.config/flotilla" client install
uv run flotilla --root "$HOME/.config/flotilla" doctor
```

The client starts at login. Allow its Python interpreter under macOS System Settings → Privacy & Security → Accessibility. For a custom Conductor workspace location, pass `--workspace-root /path/to/workspaces` during pairing. Flotilla uses that directory to validate workspaces.

## Pair a headless Daytona client

Run this Codex example in a dedicated, isolated Daytona worker with the repository and its own engine sign-in. The [Flotilla worker image](headless-worker.md) sets `FLOTILLA_ISOLATED_WORKER=1`. The example uses that isolated worker as the execution boundary because Daytona’s standard container can block Codex’s inner sandbox. On other hosts, use a policy supported by the host. The general default is `read-only`.

A headless macOS worker with `engine_permission_policy = "workspace-write"` can run Antigravity under its native ACP sandbox in accept-edits mode. Install and authenticate `agy` as the worker user, and set `agy_binary` if the executable is outside the service's PATH. Set `engine = "agy"` to make it the default. Tools that require additional approval are refused.

An isolated Linux worker with `FLOTILLA_ISOLATED_WORKER=1` and `engine_permission_policy = "external-sandbox"` can also run Antigravity. Install `agy`, authenticate it as the worker user, and configure `agy_binary` if the executable is outside the service's PATH. Set `engine = "agy"` to make it the default. Flotilla relies on the isolated worker as the permission boundary and enables unattended tool execution inside it.

Select a model with `[hydrogen]`, `[neon]`, `[carbon]`, `[argon]`, or an explicit `[model:gemini-4-hydrogen-high]` prefix. Hydrogen, Neon, and Carbon select medium effort. Argon selects `gemini-pro-orchestrator-argon`. Run `agy models` as the worker user to list available IDs. Flotilla uses Antigravity’s Agent Client Protocol (ACP) to steer a running turn when you reply in Slack. Use `[queue]` to wait for the current turn to finish. Later turns resume the same native conversation by its saved ID. Run `flotilla session new --engine agy --model gemini-4-hydrogen-medium "Inspect this repository"` to start a session from the worker CLI. See the [Antigravity ACP documentation](https://antigravity.google/docs/acp/).

```sh
uv run flotilla --root /data/config client connect wss://YOUR-SERVER \
  --profile daytona --runtime-adapter headless --engine codex \
  --engine-permission-policy external-sandbox \
  --repo /data/repos/project --workspace-root /data/workspaces --state-dir /data/state
```

DM the displayed code to Flotilla. Run `uv run flotilla --root /data/config client connect --check`. Use `uv run flotilla --root /data/config client run` to start the worker in the foreground, or use the bundled worker supervisor. Run `doctor` in another shell with the same config root. Each paired client has one runtime and one default engine. [Worker deployment](headless-worker.md)

## Configure a client

A profile points to one client and one repository. Choose a profile name when you pair. For a different repository, clone it on the client host and set the absolute `repo` path in the client's `config.toml`. On a Mac, add the checkout to Conductor as well. Restart the client after editing the file. Existing Slack threads keep their sessions and worktrees. Keep those worktrees accessible or close their sessions before moving them.

To use two repositories side by side, run a second client with its own profile name, config root, state directory and workspace root. Use `--root` consistently when pairing and running each instance. The Mac login installer manages one LaunchAgent per user. Run an additional instance with `client run` or give it a separate service.

| Setting | Where to change it |
|---|---|
| Default profile for new threads | DM `default <profile>` to Flotilla. DM `profiles` to see your choices. |
| Headless engine, model and effort defaults | Set `engine` (`claude` or `codex`), `engine_model` and `engine_effort` in the worker config. Blank model and effort use the native CLI defaults. Sign in to each engine you want to use. |
| Follow-up behavior | Slack follow-ups steer when the session supports it. Prefix an individual Slack message with `[queue]` to run it after the active turn. For CLI sends, set `send_mode = "steer"` or `"queue"` in the client config. |
| Mac model and effort | Pick them when starting a Slack session. Untagged Mac sessions use the Slack server's configured model and effort. |
| Headless tool permissions | Set `engine_permission_policy` on the worker. See the [worker permission modes](headless-worker.md#operate-sessions). |
| Repository tools and credentials | Install and authenticate the tools on the client host. Provision any ignored files a fresh Git worktree needs. Flotilla pairs the client with Slack; it does not copy credentials between machines. |

## Start and share a session

Mention `@flotilla` in a channel where the app is a member. For example, `@flotilla [profile:daytona] summarize the README` starts a thread on your Daytona client. Omit the selector to use your default. In a DM, you can omit the mention.

The first registered person to summon Flotilla owns the session. Other registered people in the thread can send prompts that run with the owner’s agent credentials and repository access. Only the owner can respond to approvals or questions, interrupt work, close the session, or start a replacement. An offline client keeps its outstanding requests. Existing threads keep their original client when you change your default.

DM `sessions` to find the Slack threads you started across profiles, most recently active first. The list records status when you ask. Its **Open thread** links follow newer replies, including when Flotilla replaces a temporary status message. Connected profiles include idle sessions until archived or replaced with `[new]`. If a client is unavailable, the list shows its last recorded status for unfinished Slack work and tells you which profiles could not be checked.

DM `profiles` to list your clients, `default <profile>` to choose the default for new threads (for example, `default laptop` or `default mac` if that profile exists), or `disconnect daytona` to disconnect that credential. Use `[questions]` in the original thread to see outstanding requests on Conductor. Flotilla sends the details to the owner privately. Use `[haiku]`, `[sonnet]`, `[opus]`, `[fable]`, `[luna]`, `[terra]`, `[sol]`, or `[astra]` to select a model on a Mac or headless profile. Model availability depends on the signed-in account. On a headless profile you can also specify a native model ID, such as `[model:gpt-6.2-sol]`. Choose the model and effort when starting a session. To change them in an existing thread, start a fresh session with `[new]`.

```text
@flotilla [profile:daytona][sol][high] investigate the failing test
@flotilla check the timestamp parsing before changing the test
@flotilla [queue] run the focused tests after that
@flotilla [new][opus] inspect the fix in a fresh workspace
```

Steering sends your correction to the running native turn. Queueing saves a separate turn to run afterward. Headless clients support both modes. Interactive session attachment and approval replies require Conductor.

## Hand a discussion off to a work channel

Reply in the original discussion with `@flotilla [code] implement the agreed retry behavior`. Put a profile selector before `[code]` to use a particular client, for example `@flotilla [profile:daytona][code] implement the agreed retry behavior`. Model and effort selectors go after `[code]`.

Flotilla creates a regular `#flotilla-…` channel with the source channel's privacy, invites the requester, and posts one link in the original discussion. The kickoff includes the brief and a link back. Invite any teammates who need to join a private work channel. Start the handoff from a channel in your own workspace.

Flotilla starts a fresh session on the requester's selected or default profile. When Slack makes the source replies available, Flotilla includes a short excerpt in the agent prompt. Mention Flotilla in the new channel to steer or queue follow-ups in its kickoff thread. The requester can send `@flotilla [close]` with an optional summary or PR link to close the workspace and archive the work channel. Slack keeps the archive searchable.

For an existing Slack installation, the app operator applies the updated `slack-manifest.json` and reinstalls the same app to grant `channels:read`, `channels:manage`, `groups:read`, and `groups:write`.

## Mac desktop composer

On Conductor 0.100, set `conductor_control = "accessibility"` in the Mac client's `config.toml` and restart the Flotilla client. Grant Accessibility access to the interpreter running the Flotilla service. Keep the Mac unlocked with Conductor open. Use your existing Slack profile and thread links.

This mode opens the intended native chat for a send and can briefly bring Conductor forward. It verifies the workspace, chat, draft and native message receipt. Reading progress does not navigate the desktop. If you change chats while a message is being staged, Flotilla tries to reopen the original chat once. If Slack asks you to select the original chat, open it in Conductor to let the recorded send finish. Flotilla preserves unrelated drafts. New workspaces use Conductor's normal [async plan link](https://www.conductor.build/docs/reference/deep-links).

For multiline Slack prompts, Flotilla uses Conductor’s Edit → Paste action to preserve code blocks and blank lines. It temporarily uses the Mac’s local clipboard and restores its previous contents if it still owns them. If a password manager is using the clipboard, wait for it to clear and resend the message.

Ordinary Slack follow-ups use Conductor’s Send button to steer the running turn. Conductor may hold a follow-up until the agent can read it. Prefix a message with `[queue]` to have Flotilla hold it until the running turn finishes. If a turn ends while a steer is being staged, check the draft in Conductor before sending it as a new turn. Use `[close]` to archive the mapped workspace. Its row must be visible in Conductor’s sidebar on an unlocked Mac. If Conductor needs confirmation or cannot save the checkpoint, inspect the workspace in Conductor and retry `[close]`. Approvals and stopping a turn run in Conductor itself. A collapsed sidebar can delay Slack’s completion status until the workspace is visible again.
