# Pipecat Cloud Base Image

Source code for the official Pipecat Cloud base agent image (`dailyco/pipecat-base`).

## Overview

This image provides the foundational runtime environment for running agents on Pipecat Cloud. It includes:

- An HTTP API server based on FastAPI for receiving agent start requests
- Integration with the platform's session management
- Automatic handling of room URLs and tokens
- Logging infrastructure optimized for cloud environments

## Python Version Support

We provide base images for multiple Python versions. See `versions.yaml` for the current list of supported versions.

**Supported Python versions:** 3.11, 3.12, 3.13, 3.14

0.1.32 was the last release with a Python 3.10 image. Its `-py3.10` tags remain
published but no longer update.

**Image naming patterns:**

- `dailyco/pipecat-base:latest-py3.X` - Latest version with a specific Python version
- `dailyco/pipecat-base:VERSION-py3.X` - Pinned version with a specific Python version
- `dailyco/pipecat-base:latest` - Deprecated: latest version with Python 3.12
- `dailyco/pipecat-base:VERSION` - Deprecated: pinned version with Python 3.12

Name the Python in the tag. `latest` and `VERSION` name none, so they stay on
Python 3.12, and are deprecated: on 2027-04-05 `latest` stops building, and
later releases publish no `VERSION` tag without `-py3.X`. Version tags already
published keep building. From 0.4.0, an agent image built from `latest` or a
`VERSION` tag prints a warning in its build, and logs it when it starts. One
built from an earlier version tag, such as `0.3.0`, gets no warning: published
images don't change. To keep Python 3.12, add `-py3.12` to the tag.

## Usage

When creating your own agent, use this base image in your Dockerfile. New
projects use Python 3.14, as `pipecat init` does:

```Dockerfile
FROM dailyco/pipecat-base:latest-py3.14
COPY ./requirements.txt requirements.txt
RUN pip install --no-cache-dir --upgrade -r requirements.txt
COPY ./bot.py bot.py
```

### Versioned Images

For production use, we recommend pinning to a specific version:

```Dockerfile
FROM dailyco/pipecat-base:VERSION-py3.14
```

### Requirements

When using this base image, your project must:

1. Install pipecat-ai 0.0.78 or newer. When the agent starts, the image checks
   that pipecat-ai is installed before importing `bot.py`, and that the session
   arguments it passes to `bot()` build right after; it refuses to start,
   saying why, if either fails. Two kinds are the exceptions. If SmallWebRTC's
   do not build, the agent starts without SmallWebRTC (and WhatsApp, which
   needs it), with a warning saying why. If those for Media over QUIC (MoQ)
   sessions cannot be built, the agent starts without MoQ, with a warning only
   when it installs pipecat-ai's `moq` extra. Releases older than 0.0.91 are
   deprecated: they work, with a warning at startup, and a future release of
   the image will require 0.0.91.

2. Include a `bot.py` file with an async `bot()` function that follows this signature:

   ```python
   async def bot(args: DailySessionArguments):
       """Main bot entry point"""
       # Access: args.room_url, args.token, args.session_id, args.body
       # Your agent implementation here
   ```

3. For WebSocket-based agents (like Twilio), implement an alternate signature:
   ```python
   async def bot(args: WebSocketSessionArguments):
       """WebSocket bot entry point"""
       # Access: args.websocket, args.session_id
       # Your WebSocket agent implementation here
   ```

### How It Works

1. The base image exposes an HTTP API on port 8080 with:
   - `/bot` endpoint for HTTP-based agents (Daily.co integration)
   - `/ws` endpoint for WebSocket-based agents (Twilio, custom WebSocket)
   - `/pcc/capabilities`, which tells Pipecat Cloud which kinds of session the
     agent image rules out, so they can be turned away before they start, and
     which pipecat-ai it installed.
     The path is reserved: the image answers HTTP requests for it before they
     reach your app, so an HTTP route your bot module adds there is never
     called.
2. When Pipecat Cloud receives a request to start your agent, it calls the appropriate endpoint
3. The base image invokes your `bot()` function, passing room details and config
4. Your agent code runs in its own process, managed by the platform
5. When `bot()` returns, the image runs a garbage collection and glibc's
   `malloc_trim(0)`, so the next session on the same pod starts from the
   memory the image needs rather than what earlier sessions left behind. Set
   `PCC_RELEASE_SESSION_MEMORY=false` to turn this off.

When `bot()` returns, the platform treats the pod as free and may give it a new
session or stop it. Finish post-session work, such as uploading a recording,
before `bot()` returns: `await` it in your event handler, or keep the task and
await it at the end of `bot()`. Work handed to a background task or thread that
`bot()` doesn't wait for can be cut off when the pod stops.

A session can carry a configuration for the agent, which the platform delivers
to the bot when the session starts. The bot reads it as
`runner_args.agent_config`: text, as the platform sent it, for the bot
to parse. The attribute is always present, `None` when the session carries
none, whatever pipecat-ai the image is built against. If the platform names a
configuration that the image cannot read, the session is refused before
`bot()` runs. The image cannot tell when a configuration was lost before it
arrived, so a bot that needs one must refuse a session where it is `None`.

A deployment the platform allows to publish content publishes its transcripts,
error messages, and the arguments, result or error of each function call. Two
variables you can set change what it publishes:

- `PCC_EVAL_CONVERSATIONS=true` publishes each session's whole conversation,
  tool arguments included, when its pipeline finishes, so a call can be judged
  after it ends. It needs pipecat-ai 1.13 or later and does nothing unless the
  platform allows the deployment's content to be published. A bot with several
  workers publishes one conversation for each. `bot()` doesn't return until this
  is done, which is normally a fraction of a second. Publishing a conversation
  stops after 10 seconds, and any parts not sent by then are lost.
- `PCC_WITHHOLD_CONTENT=true` keeps all of that, and the conversation above, out
  of what the deployment publishes. Any value but an empty one or `false`
  withholds. It can make the platform's setting stricter, never looser, and
  doesn't change the bot's logs.

The [changelog](./CHANGELOG.md) for 0.2.12 describes how to read the published
records.

### Structured Log Collection

When a region enables log collection (`PCC_LOG_DIR` is set), the image captures
stdout and stderr, including output written while `bot.py` imports. Capture
leaves Loguru's handlers alone: bot modules can remove its default handler or
add console handlers without crashing or feeding captured output back into
the logger.

During import, console output is collected as `stdout` or `stderr` records.
These retain the formatted text but have no separate severity field.
`PIPECAT_LOG_LEVEL` has no effect until after `bot.py` finishes importing;
import-time Loguru messages follow the customer's console handlers' levels
(DEBUG and above for Loguru's default handler). After import, the image
configures its framework logger; `PIPECAT_LOG_LEVEL` controls its console and
structured app records, which carry severity and session context. Its console
sink bypasses capture so these records are collected once. A console handler
added by the bot after this setup produces additional raw records for the
output it writes.

Framework app records are written and flushed synchronously, preserving them
if the process exits immediately after logging. Captured output, including
import-time logging, depends on a background thread reading the pipe and is
best-effort at a hard exit. Both lanes share one file writer, rotating
`bot.jsonl` at 64 MB and retaining one previous file.

If writing the file fails, collection pauses for five seconds. The next
record after that interval retries on a fresh file stream, and collection
resumes once writing succeeds. Records dropped during the pause are not
queued for replay. Failures and recovery are reported on the container's
real stderr; console output continues to pass through during the pause.

### JSON Console Logs

Set `PCC_LOG_CONSOLE_JSON=true` to have the framework logger write each
record to the console as one JSON object per line, in place of its text line.
This is for log collectors that parse JSON log lines into fields. It is off
by default. `true` in any case, with or without surrounding spaces, turns it
on; any other value leaves it off. Set it in the deployment's environment: the
image reads it before `bot.py` runs, so a `.env` file that `bot.py` loads
can't set it. The line goes to stderr, where the text line goes:

```json
{"pcc": {"time": "2026-12-04T15:04:05.123456Z", "stream": "app", "level": "INFO", "source": "bot:run_bot:42", "session_id": "<session id>", "line": "<message>"}}
```

- `time` is when the record was logged, RFC 3339 in UTC.
- `stream` is always `app`.
- `level` is the Loguru level name, cut to 256 characters. `PIPECAT_LOG_LEVEL`
  filters these records as it does the text lines.
- `source` is where the record was logged, `module:function:line` as the text
  line shows it, cut to 256 characters.
- `session_id` is the session the record was logged in, as a string. It is
  omitted outside a session, and when it is longer than 256 characters.
- `line` is the message, followed by the exception when there is one, as a
  standard traceback without the values of variables.

Each line is at most 16,000 bytes, below the size at which container runtimes
split a log line. A longer one keeps the start and the end of `line`, about
8,000 bytes each, with ` ...[truncated]... ` in place of the middle. The end
holds an exception's type and message, unless the exception's own text is
longer than that. When stderr's encoding isn't UTF-8, every character past
ASCII is written as a JSON escape. Only `pcc` sits at the top level, so a
collector that merges the line's keys into its own record keeps its own
timestamp field.

The rest of the console output is unchanged: what the bot prints, logs written
before `bot.py` finishes importing, and output from Loguru handlers the bot
adds itself. A record logged while something else has left an unfinished line
on stderr, such as a progress bar redrawn with `\r`, joins the end of that
line. A collector can't parse that line as JSON, so the record is missing
from structured queries. A record over 4 KiB can go the same way when the bot
forks worker processes, such as with `multiprocessing`: stderr output from
another process can land inside it. With structured log collection on,
`bot.jsonl` is unchanged too, and the JSON line bypasses the capture, so the
file never holds a second copy.

## Releasing New Versions

**The `version` in `pipecat-base/pyproject.toml` is what releases the image.**
When a merge to `main` changes it to a version that has not been released yet,
GitHub Actions publishes that version. Changing `version = "0.2.0"` to
`version = "0.2.1"`, with the steps below, releases 0.2.1.

Every other merge that touches the image builds it and runs its checks, but
pushes nothing. So a change can land over several pull requests and ship in one
release:

- **A change to the image**, anything under `pipecat-base/` or
  `versions.yaml` that changes what the released image contains or does, adds
  its entry under `[Unreleased]` in `CHANGELOG.md` and leaves the version
  alone. A change only to how the image is built, which leaves the released
  image as it was, needs no entry.
- **A release** is a pull request that bumps the version: by hand, as below,
  or from the weekly refresh.

Keep `main` releasable: anything merged ships with the next release, so a
change that is not ready to ship waits on its own branch.

The workflow tags each release `vX.Y.Z` itself, and that tag is how it knows a
version is already out. Do not create or push `v` tags by hand: a tag for a
version that has not been published yet makes the workflow skip publishing it.

### Upstream Images and the Weekly Refresh

Each Python's image is built from the upstream image pinned by digest under
`base_images` in `versions.yaml`, so a release takes the upstream image
recorded there, not whatever its tag points to at build time. A Python added to
`python_versions` needs its pin as well, or the build fails; find the digest
with `docker buildx imagetools inspect ghcr.io/astral-sh/uv:python3.X-trixie-slim`.
The build also fails if `uv.lock` installs a package from anywhere but PyPI,
since a changed host is easy to miss in a lock's diff.

Every Monday the
[Refresh Base Images](../.github/workflows/refresh-base-images.yml) workflow
prepares a release from what upstream has fixed since the last: it moves each
pin to what its tag points to now, upgrades each locked package with a known
vulnerability to the first release that fixes it, raising the floor in
`pyproject.toml` to that release for a direct dependency, and takes the latest
pip and certifi. When that changes anything, it bumps the patch version, writes
the changelog, and opens a pull request from `refresh/base-images`, whose body
lists each change. Its checks run like any other pull request's; merging it
releases the version.

- **Run it on demand** after an upstream fix that should not wait for Monday:
  `gh workflow run refresh-base-images.yml`, or from the Actions tab.
- **Do not push to `refresh/base-images`.** The next run replaces the branch;
  a change belongs in a pull request of its own.
- **Merge a hand-made release first.** The refresh bumps the version from
  `main`, so a refresh pull request opened before another release merges
  carries the same version. Run the refresh again after that merge.
- A release made by hand takes the pinned images as they are; run the refresh
  first to take upstream's latest.

The workflow opens its pull request as a GitHub App, because one opened with
the workflow's own token would run no checks. The app needs read and write
access to contents and pull requests on this repository, its client ID in the
`REFRESH_APP_CLIENT_ID` repository variable, and a private key in the
`REFRESH_APP_PRIVATE_KEY` repository secret. The script runs in a job of its
own, with no secrets and read-only access, because it runs whatever PyPI
serves that day; a second job, which runs only actions pinned by commit,
applies its changes and opens the pull request with the app's key. It accepts
only edits to the four files the script writes, and refuses a patch that
creates, deletes, renames or copies a file. When a run
replaces the branch of a pull request already open, it dismisses that pull
request's approvals, so what merges is what was reviewed.

### Releasing by Hand

To release a new version of the base image:

1. **Bump the version** (from the `pipecat-base` directory):

   ```bash
   cd pipecat-base
   uv version --bump patch --no-sync    # For fixes and new features (0.2.0 → 0.2.1)
   uv version --bump minor --no-sync    # For breaking changes (0.1.32 → 0.2.0)
   ```

   Below 1.0.0, a breaking change bumps the minor version, as
   [Semantic Versioning](https://semver.org/#how-should-i-deal-with-revisions-in-the-0yz-initial-development-phase)
   allows for 0.y.z releases, and everything else bumps the patch version. From
   1.0.0, a breaking change bumps the major version (`--bump major`).

2. **Update the lock file**:

   ```bash
   uv lock
   ```

   The lock records the image's own version, and the image builds with
   `uv sync --locked`, so the two must agree or the build fails and nothing is
   published. `uv version` updates both, which makes this a no-op after step 1;
   it matters if the version was edited in `pyproject.toml` by hand.

3. **Update the changelog**: Rename the `[Unreleased]` section to `[X.Y.Z] - YYYY-MM-DD` in `CHANGELOG.md`, and start a new, empty `[Unreleased]` section above it

4. **Create release PR**:

   ```bash
   git checkout -b release/vX.Y.Z
   git add pyproject.toml uv.lock CHANGELOG.md
   git commit -m "Release vX.Y.Z"
   git push origin release/vX.Y.Z
   ```

   Then open a PR from `release/vX.Y.Z` to `main`. After approval and merge,
   GitHub Actions builds and pushes the images for every Python version, then
   tags the merge commit `vX.Y.Z`. If an image fails to push, there is no tag:
   re-run the failed jobs to finish the release, before merging anything else
   that touches the image. Until the tag exists, the version reads as
   unreleased, and the next such merge would publish it from its own commit.
   A version is published once, so a fix after a release needs a new version.

## Third-Party Software

The image is built on Debian 13 with Python and uv, and includes the Python
packages in `/app/.venv`. Their licenses ship in the image, and
[THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md), also at
`/usr/share/doc/pipecat-base/THIRD_PARTY_NOTICES.md` in the image, says where
to find each license and the Debian source.

## More Information

For detailed documentation on agent development:

- [Agent Images Guide](https://docs.pipecat.ai/deployment/pipecat-cloud/fundamentals/agent-images)
- [Custom Base Image](https://docs.pipecat.ai/deployment/pipecat-cloud/fundamentals/agent-images#using-a-custom-image)
