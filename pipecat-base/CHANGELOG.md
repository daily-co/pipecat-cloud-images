# pipecat-base Changelog

All notable changes to the **Pipecat Cloud Base Images** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.4.9] - 2026-12-21

### Changed

- Rebuilt on the upstream images' latest builds: uv 0.13.15 to 0.14.0.

### Fixed

- A websocket session whose bot leaves the websocket open now ends with a
  close frame: 1000 when `bot()` returns, and 1011 with the reason
  `Bot error` when it raises or the session otherwise fails. Previously the
  image never closed it, so the connection was dropped without a close frame,
  which the caller sees as an abnormal closure (1006). The exception's text is
  not sent, and it is logged as before. A bot that closes the websocket
  itself keeps its own close code, as do bots on Pipecat's websocket
  transport, which closes with 1000 when its pipeline ends. A caller that has
  already hung up is left alone.

## [0.4.8] - 2026-12-14

### Changed

- Rebuilt on the upstream images' latest builds: uv 0.13.13 to 0.13.15, Debian
  glibc 2.41-12+deb13u5 to 2.41-12+deb13u6 (the 3.14 image), Debian libzstd
  1.5.7+dfsg-1 to 1.5.7+dfsg-1+deb13u1 (the 3.14 image), Debian openssl
  3.5.9-1~deb13u1 to 3.5.10-1~deb13u1 (the 3.14 image), Python 3.14.10 to
  3.14.11.

- Update pip and certifi, which the image keeps at their latest: pip 26.3 to
  26.3.1.

## [0.4.7] - 2026-12-09

### Added

- A session can now carry a configuration for the agent, which Pipecat Cloud
  delivers to the bot when the session starts, as
  `runner_args.agent_config`. It is text, as the platform sent it, for
  the bot to parse. The attribute is always present, `None` when the session
  carries none, so reading it works whatever pipecat-ai the image is built
  against.

  It reaches the bot the way a session's Pipecat Flows config does: in the
  `/bot` request on the HTTP transports, and on the websocket transport
  through a file on a volume the platform mounts in the agent's container. If
  that file cannot be read, the connection is refused and the session does not
  start. A session carries a configuration or a flow, not both, and a start
  that names both is refused. A session that carries no configuration is
  unchanged, and so are flows.

  Pipecat Cloud only sends a configuration to an agent on this version or
  newer.

- `PCC_LOG_CONSOLE_JSON=true` writes the framework logger's console output as
  one JSON object per line instead of text, for log collectors that parse JSON
  log lines into fields. Each line is
  `{"pcc": {"time", "stream", "level", "source", "session_id", "line"}}`:
  `time` in UTC, `stream` always `app`, `source` the `module:function:line`
  the text line shows, `session_id` omitted outside a session, and `line` the
  message plus any exception as a standard traceback without variable values.
  A line longer than 16,000 bytes loses the middle of `line`, keeping about
  8,000 bytes from each end, so the end holds an exception's type and
  message unless that text alone is longer. It goes to stderr, as the text
  line does. It is off by default; `true` in any case turns it on, and it is
  read before `bot.py` runs. With it unset the console is unchanged. What the
  bot prints and logs written while `bot.py` imports stay as they are, and so
  does `bot.jsonl` with structured log collection on.

### Fixed

- A SmallWebRTC session's body, flow and agent configuration now reach only
  that session's bot. Previously, a second WebRTC `/bot` request on a pod
  already waiting for a connection replaced them, and an `/api/offer` request
  for any session took them. Now a second `/bot` request is refused with a 409
  while another waits. An offer takes them only when its `X-Daily-Session-Id`
  names the same session, ignoring case; two requests that name no session
  still match, as in a local run. They are dropped however the wait ends.

## [0.4.6] - 2026-12-07

### Changed

- Rebuilt on the upstream images' latest builds: uv 0.13.10 to 0.13.13.

## [0.4.5] - 2026-11-30

### Changed

- Rebuilt on the upstream images' latest builds: Debian base-files 13.8+deb13u7
  to 13.8+deb13u8, Debian glibc 2.41-12+deb13u4 to 2.41-12+deb13u5, Debian
  openssl 3.5.7-1~deb13u3 to 3.5.9-1~deb13u1, Debian zlib
  1:1.3.dfsg+really1.3.1-1 to 1:1.3.dfsg+really1.3.1-1+deb13u1, uv 0.13.9 to
  0.13.10.

## [0.4.4] - 2026-11-25

### Added

- Each session publishes a `session_end` record when its bot returns, whether
  it returned, raised or was cancelled, so a reader can tell a session that
  ended from one still running. It is the session's last record and carries no
  fields. A session with no `session_end` is still running, was killed, or
  stopped publishing after 10 failures in a row. The record is sent before the
  pod is freed, and holds it for 2 seconds at most if the publisher doesn't
  answer.

## [0.4.3] - 2026-11-23

### Changed

- Rebuilt on the upstream images' latest builds: uv 0.13.8 to 0.13.9.

- Update pip and certifi, which the image keeps at their latest: certifi
  2026.10.23 to 2026.11.20.

## [0.4.2] - 2026-11-16

### Changed

- Rebuilt on the upstream images' latest builds: Debian apt 3.0.3 to 3.0.4,
  Debian tzdata 2026e-0+deb13u1 to 2026f-0+deb13u1, uv 0.13.7 to 0.13.8.
- With structured log collection enabled, import-time console logs are
  collected as raw stdout/stderr records, retaining their formatted text
  without separate severity fields. `PIPECAT_LOG_LEVEL` applies only after
  `bot.py` finishes importing; import-time Loguru messages follow the
  customer's console handlers' levels, DEBUG and above by default. After
  import, framework logging keeps structured severity and session fields. Its
  console output is collected once; additional console handlers added by a
  bot produce their own raw records.

### Fixed

- With structured log collection enabled, bot modules can remove Loguru's
  default handler or add stdout/stderr handlers during import without
  crashing, repeatedly capturing the same output, or stalling startup.
  Captured output is written independently of the bot's logging handlers and
  continues to be collected if they are removed.
- A failed structured-log write pauses collection for five seconds before a
  later record retries, so a transient filesystem error no longer disables
  collection for the rest of the pod's life. Failures and recovery are
  reported to the container's real stderr; records dropped during the pause
  are not queued for replay.

### Security

- Update dependencies to resolve security vulnerabilities: dnspython 2.9.0 to
  2.9.2.

## [0.4.1] - 2026-11-12

### Added

- `function_call_event` records now carry what a call was asked and answered,
  wherever the transcript is published: `arguments` on the records for a call
  starting and going in progress, `result` on a completed call's record, and
  `error` on a failed one's. This starts without any change to a deployment
  that publishes content. One that excludes content, by the platform's
  `PCC_EXCLUDE_CONTENT` or by `PCC_WITHHOLD_CONTENT=true`, publishes none of it.

  Content travels whole when the record has room for it, within the publisher's
  10 KB limit on a record. Arguments or a result that don't fit are left out
  rather than cut, so what arrives always parses, and the record carries
  `arguments_omitted: true` or `result_omitted: true` instead. A result or error
  that is text is cut to fit and ends in `…`.

### Changed

- An `error` record's message is cut to what the record has room for, about
  10 KB, rather than at 2,000 characters.

### Fixed

- An `error` record whose message was mostly characters JSON escapes, such as
  emoji or control characters, could be refused whole, losing the error's
  category and processor too: 2,000 of them could pass the publisher's 10 KB
  limit on a record, or the pod's 16 KB limit on a request. Text is now
  measured as JSON writes it.

## [0.4.0] - 2026-11-11

### Deprecated

- `dailyco/pipecat-base:latest` and the version tags without `-py3.X`, such as
  `dailyco/pipecat-base:0.3.0`, are deprecated. They name no Python, so they
  stay on Python 3.12. On 2027-04-05 `latest` stops building, and later
  releases publish no version tag without `-py3.X`; version tags already
  published keep building. An agent image built from `latest` or `0.4.0`
  prints a warning in its build, and logs it when it starts. One built from an
  earlier version tag, such as `0.3.0`, gets no warning: published images don't
  change. To keep Python 3.12, add `-py3.12` to the tag: `latest-py3.12`, or
  `VERSION-py3.12` to pin a release. New projects use `latest-py3.14`, as
  `pipecat init` does.

## [0.3.1] - 2026-11-11

### Added

- Each session reports the transports and services its pipeline runs, in a new
  `pipeline_info` record: each transport, STT, LLM and TTS service by its
  Pipecat class name, with the model a service was configured with and the
  serializer a websocket transport uses (for example `TwilioFrameSerializer`).
  A developer's own class is reported as the Pipecat class it builds on and
  marked `custom`, so their class names are never published. A pipeline too
  large for the publisher's 10 KB limit reports the components that fit and is
  marked `truncated`. Requires pipecat-ai 0.0.104 or later, as the other
  observers do.

## [0.3.0] - 2026-11-09

### Changed

- The image is less than half its previous size, so a pod on a node that
  doesn't have it yet pulls and unpacks it faster. On arm64, which Daily-hosted
  regions run, it's 109 MB to download instead of 232 MB, and 346 MB on disk
  unpacked instead of 710 MB. On amd64 it's 111 MB to download instead of
  250 MB, and 327 MB on disk instead of 764 MB. System packages are installed
  without the packages they recommend.

- **Breaking:** apt's package lists are no longer kept in the image, so
  `apt-get install` fails with `E: Unable to locate package` unless
  `apt-get update` runs first. In an agent's Dockerfile the build fails: run
  `apt-get update` in the same `RUN` as the install, as the example below
  does. In `pre-app.sh`, which runs each time a container starts, the agent
  starts without the package, or doesn't start at all when the install is the
  script's last command. Install the package in the agent's Dockerfile
  instead, so it's in the image before any container starts.

### Removed

- **Breaking:** removed `libgl1`, and the Mesa, LLVM and X11 packages it
  brought. pipecat-ai 1.6.0 and later don't need it: their `webrtc` extra
  installs `opencv-python-headless`. Older versions install `opencv-python` and
  import it when `SmallWebRTCTransport` loads, which now fails with
  `ImportError: libxcb.so.1: cannot open shared object file`. An agent whose
  `bot.py` imports `SmallWebRTCTransport` at module level doesn't start, so
  every session fails. An agent that creates its transport with the runner's
  `create_transport` starts, and only its SmallWebRTC sessions fail. Upgrade
  pipecat-ai to 1.6.0 or later, or install `libgl1` in the agent's Dockerfile:

  ```dockerfile
  RUN apt-get update && \
      apt-get install -y --no-install-recommends libgl1 && \
      rm -rf /var/lib/apt/lists/*
  ```

- **Breaking:** removed the legacy Krisp SDK, which Pipecat Cloud no longer
  supports: `pipecat_ai_krisp` is no longer linked into the virtual
  environment, and `libopenblas-dev`, `libresample1` and `libresample-dev` are
  no longer installed. On pipecat-ai older than 1.0, importing `KrispFilter`
  now fails with `Missing module: No module named 'pipecat_ai_krisp'`, and an
  agent whose `bot.py` imports it at module level doesn't start. Move to Krisp
  VIVA (`KrispVivaFilter`), which is unaffected.

- **Breaking:** the packages that came with these are gone too, among them
  `libxml2`, `libexpat1`, `libgfortran5` and OpenBLAS. A Python package that
  loads one of them from the system fails to import, with an `ImportError`
  that names the missing `.so` file. Install the Debian package that provides
  it, the same way as `libgl1` above.

## [0.2.13] - 2026-11-09

### Changed

- Rebuilt on the upstream images' latest builds: Debian tzdata 2026c-0+deb13u1
  to 2026e-0+deb13u1 (the 3.11 image), Python 3.11.17 to 3.11.18, uv 0.13.6 to
  0.13.7.

- Update pip and certifi, which the image keeps at their latest: pip 26.2.2 to
  26.3.

## [0.2.12] - 2026-11-04

### Added

- A deployment can publish each session's conversation by setting
  `PCC_EVAL_CONVERSATIONS=true`, so a call can be judged after it ends. It's off
  by default, can't override `PCC_EXCLUDE_CONTENT`, and needs pipecat-ai 1.13 or
  later. Each worker that heard something publishes what its
  `EvalConversationObserver` recorded, tool arguments included, when its pipeline
  finishes, as `eval_conversation` records. A session whose process is killed,
  by a crash or a forced stop, publishes none.

  The conversation's JSON text is cut into parts, numbered from 0, that share a
  `conversation_id` and the `sha256` of the whole text. Every record carries the
  format's version as `v`, 1 for now. A part can arrive twice or not at all, so
  keep one copy of each `part`, join them in order, and trust the result only if
  the hash matches. A conversation that can't be published sends a single record
  with `omitted: true`. Publishing a conversation stops after 10 seconds, and any
  parts not sent by then are lost.

  Other deployments publish nothing new: function call arguments and results
  still stay with the bot.

- A deployment can keep conversation content out of what it publishes by setting
  `PCC_WITHHOLD_CONTENT=true`: transcripts, error messages and the conversation
  above. Any value but an empty one or `false` withholds. It can only make
  `PCC_EXCLUDE_CONTENT` stricter, never looser, and doesn't change the bot's logs.

### Fixed

- A record now names the session that produced it when a websocket pod starts
  its next session while the last one is finishing. Those records could carry
  the newer session's id, and the older session ending could stop the newer one
  publishing.

- `PCC_EXCLUDE_CONTENT` is read before the bot is imported, so a bot calling
  `load_dotenv(override=True)` can't change it.

## [0.2.11] - 2026-11-02

### Changed

- Rebuilt on the upstream images' latest builds: uv 0.13.5 to 0.13.6, Debian
  tzdata 2026c-0+deb13u1 to 2026e-0+deb13u1 (the 3.12, 3.13 and 3.14 images),
  Python 3.12.15 to 3.12.16, Python 3.13.17 to 3.13.18, Python 3.14.9 to
  3.14.10.

### Security

- Update dependencies to resolve security vulnerabilities: dnspython 2.8.0 to
  2.9.0.

## [0.2.10] - 2026-10-23

### Changed

- Update pip and certifi, which the image keeps at their latest: certifi
  2026.10.19 to 2026.10.23.

## [0.2.9] - 2026-10-23

### Changed

- Update the packages those updates required: yarl 1.22.0 to 1.25.1.

### Security

- Update dependencies to resolve security vulnerabilities: aiohttp 3.14.3 to
  3.14.4, multidict 6.7.0 to 6.9.1, nltk 3.10.3 to 3.10.4.

## [0.2.8] - 2026-10-22

### Security

- `/app/.venv` no longer trusts the eMudhra/emSign certificate authorities
  whose private keys were found to be weak enough to forge certificates from
  ([advisory](https://discuss.python.org/t/information-for-python-users-regarding-emudhra-emsign-ca-certificate-security-incident/109576)).
  certifi, the CA bundle httpx and requests verify against, is now 2026.10.19,
  and pip, which keeps its own copy and installs an agent image's
  requirements, is 26.2.2. An agent image picks this up when rebuilt on this
  version; one that pins certifi or pip below these versions in its own
  requirements must raise the pins too. A package that carries its own roots
  keeps its own trust: grpcio through 1.84.0 still includes the affected root,
  so an agent that reaches Google services over gRPC should set
  `GRPC_DEFAULT_SSL_ROOTS_FILE_PATH=/etc/ssl/certs/ca-certificates.crt`, which
  replaces grpcio's roots with the system's.

## [0.2.7] - 2026-10-19

### Added

- `GET /pcc/capabilities` reports the pipecat-ai the agent image installed, as
  a `package.pipecat-ai` entry with the version as its `value`. Pipecat Cloud
  applies its own minimum versions from it: MoQ sessions there need pipecat-ai
  1.13.0 or newer, whose MoQ transport keeps a call going when a relay is lost
  or the browser reconnects. An earlier base image reports no version, so MoQ
  on Pipecat Cloud needs this base image or newer too. The image itself only
  reports the version.

## [0.2.6] - 2026-10-15

### Changed

- An `error` record carries the failing processor's message, where the
  transcript is published. The message is what the processor said went wrong,
  so it can quote the conversation the way a transcript does, and travels
  under the same `PCC_EXCLUDE_CONTENT` switch. A deployment excluding content
  still gets the error's category, exception type and processor. A message
  longer than 2,000 characters is cut there, so a provider error that quotes
  its whole request cannot push the record past the publisher's size limit.

## [0.2.5] - 2026-10-06

### Added

- Session observability is published to the Pipecat Cloud event pipeline when
  `PIPECAT_EVENT_PUBLISHER_ENDPOINT` is set, and dropped when it is not. A
  session reports its startup and transport timing, the latency of each turn
  and the parts that latency was spent on, what each service spent and
  consumed (including LLM token counts), who was speaking and when, the
  function calls the bot made, and the errors it hit. One event carries one
  record, named for the record it carries.

- Each observer is imported on its own and skipped when the import fails, so a
  bot reports whatever its Pipecat version provides rather than failing to
  start. Service metrics, speaking, function calls and errors need Pipecat
  1.9.0; startup timing and latency are reported as before.

  Function call arguments and results are not published: what a bot's tools
  were asked and answered belongs to the bot, not to the platform running it.

- A session's transcript is published too, as a `transcript` record for each
  turn: the role, the text the turn ended up with, when the turn started, and
  whether an assistant turn was interrupted. The text comes from the context
  aggregators, so it is the turn as the LLM received it rather than a stream
  of partial transcriptions, and a turn that produced no words is not
  published. This is the one record that carries the conversation itself, so a
  deployment the platform marks `PCC_EXCLUDE_CONTENT` gets every other record
  without it.

- Each session publishes a `session_info` record naming the runtime it ran on:
  the pipecat-ai and Python versions, the base image version, and the machine
  architecture. It is published by the image rather than the observers, so a
  session on a Pipecat too old for the observers still reports it, and it is
  sent in the background, so an unreachable publisher never holds up the bot.
  The `Starting bot session` and `Stopping bot session` log lines carry the
  same fields.

### Removed

- The `[pcc-observability]` log lines reporting startup timing and turn
  latency. What they reported is published as events instead, and a session's
  timeline in the dashboard is built from Pipecat's own log output rather than
  from these.

### Fixed

- A session no longer logs
  `setup file /app/pcc_observers.py has no setup_worker_runner function` at
  startup on Pipecat 1.3.0 and later.

## [0.2.4] - 2026-10-06

### Changed

- After each session the image hands the session's memory back to the OS: once
  `bot()` has returned and the event loop has finished with its teardown, it
  runs a full garbage collection and then glibc's `malloc_trim(0)`, before the
  pod is freed for its next session. A warm pod's memory no longer climbs from
  one session to the next: on a cascade bot in a 1 GB, 0.5 CPU container it
  stayed between 226 and 282 MB over six sessions instead of rising from 154 to
  377 MB. The release holds the pod for 30-90 ms, and is skipped while another
  session is running in the process. Set `PCC_RELEASE_SESSION_MEMORY=false` to
  turn it off.

## [0.2.3] - 2026-10-01

### Changed

- Bumped minimum `nltk` from `>=3.10.0` to `>=3.10.3` and `pip` from `>=26.1`
  to `>=26.2`, and declared `aiohttp>=3.14.3,<4`, which the image imports
  directly and previously took from `pipecatcloud`.

### Security

- Update dependencies to resolve security vulnerabilities: nltk 3.10.0 to
  3.10.3, anyio 4.12.1 to 4.14.2, aiohttp 3.14.1 to 3.14.3, urllib3 2.7.0 to
  2.8.0, pip 26.1.2 to 26.2.1. These cover the image's own environment; an
  agent image that pins older versions of these packages keeps them.

## [0.2.2] - 2026-10-01

### Added

- Media over QUIC (MoQ) sessions. Pipecat Cloud does not start MoQ sessions
  yet; this release gets agent images ready for them. A MoQ session hands
  your `bot()` pipecatcloud's `MOQSessionArguments`, which pipecat-ai's
  `create_transport` turns into a MoQ transport dialling the session's relay.
  It needs pipecat-ai 1.12.0 or newer with its `moq` extra, and pipecatcloud
  1.3.0 or newer, which the image now ships; an agent image that installs its
  own pipecatcloud needs 1.3.0 or newer too. The session's relay URL carries
  its token, so keep it out of your own log lines.
- The capability document reports `transport.moq`: available when your agent
  image has all of the above, and otherwise unavailable with the reason, such
  as `No module named 'moq'` when the `moq` extra is missing. If your agent
  image installs the extra and MoQ is still unavailable, the image says why in
  a warning at startup.
- A MoQ session that reaches an image which cannot serve it is refused with a
  400 before `bot()` runs, with the same reason, and the image serves every
  other kind of session as before.

### Changed

- The image ships pipecatcloud 1.3.0, up from 1.2.0.

## [0.2.1] - 2026-09-30

### Added

- The image now tells Pipecat Cloud which kinds of session your agent image
  rules out, at `GET /pcc/capabilities`: Daily, WebSocket and SmallWebRTC
  sessions, and WhatsApp. Each is unavailable, with the reason, when the image
  cannot route it to your bot or a module its transport needs is not
  installed, such as daily-python (pipecat-ai's `daily` extra) for Daily. Those
  depend on the pipecat-ai and extras your agent image installs and on its
  configuration. The document is for the platform, so that a session that
  cannot work can be turned away before it starts rather than fail once it
  has. An available entry only means it is not ruled out: the image cannot
  tell which sessions your `bot()` handles. For an agent built with
  pipecat-ai's `daily` extra but not its `webrtc` extra, which WhatsApp also
  needs:

  ```json
  {
    "capabilities": {
      "transport.daily": {"available": true},
      "transport.webrtc": {"available": false, "reason": "No module named 'aiortc'"},
      "transport.websocket": {"available": true},
      "whatsapp": {"available": false, "reason": "Requires SmallWebRTCTransport to be enabled"}
    },
    "version": 1
  }
  ```

  The image builds the document once, when it starts, so it describes the
  configuration your agent started with.

  The path is reserved for the platform: the image answers HTTP requests for
  it before they reach your app, so an HTTP route your bot module adds at
  `/pcc/capabilities` is never called.

## [0.2.0] - 2026-09-29

### Changed

- **Breaking:** the image now requires pipecat-ai 0.0.78 or newer. When the
  agent starts, it checks that pipecat-ai is installed and has runner
  arguments before importing your `bot.py`, and that the session arguments it
  passes to `bot()` build right after. It refuses to start if either fails,
  for example with no pipecat-ai, with a release older than 0.0.77, or with
  0.0.77 under an agent image pinning pipecatcloud 0.4.4. It stops with one
  line saying why, for example:

  ```
  Refusing to start: pipecat-ai 0.0.76 is too old for this image, which needs pipecat-ai 0.0.78 or newer: upgrade pipecat-ai in the agent image and deploy again.
  ```

  The container exits with that line on stderr, after `CRITICAL:`, and as its
  termination message, so the new deployment never becomes ready. Raise
  pipecat-ai in your requirements and deploy again. Before this release,
  pipecat-ai 0.0.77 started but failed every session, and releases older than
  that ran on pipecatcloud's own stand-ins for pipecat's session types, which
  this image no longer accepts.

  SmallWebRTC's session arguments are the exception: if they do not build,
  the agent starts without SmallWebRTC (and WhatsApp, which needs it), with a
  warning saying why, and serves its other transports.

- The image now ships pipecatcloud 1.2.0, up from 0.4.4. If your bot imports
  `SmallWebRTCRunnerArguments` from the top-level `pipecatcloud` package,
  import `SmallWebRTCSessionArguments` from `pipecatcloud.agent` instead. An
  agent image that pins its own pipecatcloud version is unaffected by this
  move.

### Deprecated

- pipecat-ai older than 0.0.91. It works on this image, which logs a warning
  at startup naming the installed version; a future release will require
  0.0.91 or newer.
- An agent image pinning pipecatcloud 0.1.2 to 0.2.0, whose
  `WebSocketSessionArguments` does not take the request body. It works on
  this image, which logs a warning at startup; a future release will require
  0.2.1 or newer.

### Removed

- **Breaking:** the Python 3.10 images, deprecated since 0.1.18. pipecatcloud
  1.x and pipecat-ai 1.x both need Python 3.11, and Python 3.10 reaches end of
  life in October 2026. 0.1.32 is the last release with a Python 3.10 image:
  its `-py3.10` tags remain published but no longer update, so move the agent
  image to Python 3.11 or newer to take this release.

### Fixed

- On pipecat-ai 0.0.78 to 0.0.90, sessions started without a Daily room (a
  plain HTTP start, and SmallWebRTC) failed as soon as they arrived, and so
  did WebSocket sessions on 0.0.78 to 0.0.84, and on any release under an
  agent image pinning pipecatcloud 0.1.2 to 0.2.0: the image passed `body`
  to session-argument types that did not accept it. They now start, and the
  bot reads `runner_args.body` as it does on any other release.
- With the structured log lane on, a bot module that imported `pipecatcloud`
  sent the log capture into a loop: importing pipecatcloud puts a logging
  handler on stderr, which the capture had already redirected into itself, so
  each captured line was logged back into the capture. It flooded stderr and
  could stall the agent's startup for good. The image now imports
  `pipecatcloud` before the capture begins.

## [0.1.32] - 2026-09-28

### Added

- The image now carries a third-party license notice at
  `/usr/share/doc/pipecat-base/THIRD_PARTY_NOTICES.md`, saying where to find
  the license terms and source for the Debian packages, Python, uv, the NLTK
  data, and the Python packages in `/app/.venv`. uv's license texts are
  included beside it.

## [0.1.31] - 2026-09-22

### Added

- A session started with `transport: "websocket"` can now name a Pipecat Flows
  config too, the same way the other transports can since 0.1.30: pass it as
  `flow_config` on the `/start` request and the bot receives it as
  `runner_args.flow_config`. The same read works on every transport:

  ```python
  config = (
      FlowConfig.from_yaml(runner_args.flow_config)
      if runner_args.flow_config
      else FlowConfig.from_file(FLOW_CONFIG_PATH)
  )
  ```

  The flow reaches the bot through a file on a volume the platform mounts in
  the agent's container, not in the connection URL, so it is not limited by
  URL or header size and never appears in the WebSocket request. If that
  file cannot be read, the connection is refused and the session does not
  start, so a session is never quietly run on the flow the image ships with.

  Pipecat Cloud only sends a flow on this transport to an agent on this
  version or newer, and only for an agent deployed with
  `websocket_auth = "token"`. A session that names no flow is unchanged.

### Fixed

- `runner_args.flow_config` is now always present on websocket sessions too,
  `None` when the session named no flow. In 0.1.30 it was set only for
  sessions started over the other transports, so on a pipecat-ai release
  whose `RunnerArguments` predates the field, the read shown above raised
  `AttributeError` for every websocket session.

## [0.1.30] - 2026-09-21

### Added

- A session can now name the Pipecat Flows config it runs, so one deployed
  agent can serve a different flow per session without rebuilding its image.
  Pass the flow as `flow_config` on the `/start` request, as YAML or JSON
  text, and the bot receives it as `runner_args.flow_config`:

  ```python
  config = (
      FlowConfig.from_yaml(runner_args.flow_config)
      if runner_args.flow_config
      else FlowConfig.from_file(FLOW_CONFIG_PATH)
  )
  ```

  A session that names no flow is unchanged, and a bot that ignores the field
  behaves exactly as before. `runner_args.flow_config` is always present —
  `None` when the session named no flow — so the read above works whatever
  version of pipecat-ai your image is built against, including one whose
  `RunnerArguments` predates the field.

  Pipecat Cloud only sends a flow to an agent on this version or newer, so an
  agent on an earlier base image is unaffected and its sessions keep running
  as they do today.

## [0.1.29] - 2026-09-10

### Fixed

- The placeholder record the structured log lane writes when a log line
  cannot be serialised is now shaped like every other record: it carries a
  timestamp, the current session, and a level of `ERROR`. Previously it had
  none of the three, so a log store that files entries by the time they were
  emitted fell back to the time the line was shipped — which, after a
  restart with a backlog to drain, can be hours later and outside any
  time-range query for the session it belonged to — and even inside the
  window, a query scoped to the session could not return it, and a view
  filtered by severity hid it. Nothing in a normal log line is affected.

## [0.1.28] - 2026-09-09

### Fixed

- A stop signal that arrives while the agent is still starting up — anywhere
  in the imports, your `bot.py` included — now terminates the container.
  Previously the process ran as PID 1, where the kernel discards a signal that
  has no handler yet, so a container the platform stopped in that window
  ignored the stop, went on to start, and stayed up until the grace period
  expired. The image now starts under `tini`, which also reaps any process
  left behind by `pre-app.sh`, and `app.py` installs a handler for the startup
  window itself so the fix holds in images that set their own `ENTRYPOINT`.
  The stop is recorded in the agent's logs.

  If your `bot.py`, or something it imports, installs its own `SIGTERM`
  handler at import time, that handler replaces ours and is responsible for
  exiting.

  Shutdown is otherwise unchanged: a running session is still drained for up
  to `SHUTDOWN_TIMEOUT`, and the container's exit code on a normal stop is
  still `0`.

## [0.1.27] - 2026-07-31

### Added

- The maximum session duration configured for your service is now enforced
  inside the bot process. When a session reaches the limit, `bot()` is
  cancelled. Previously the limit closed the platform's own request to the bot,
  which a bot whose session is started by an HTTP request had no way to observe
  — it connects its own media transport (a Daily room, for example) — so the
  session carried on running past its limit.

  **This changes behaviour for sessions that currently overrun.** If your
  agent legitimately runs longer than its configured limit, raise
  `maxSessionDuration` (up to 4 hours) before adopting this version.

  If your bot runs its pipeline through `PipelineRunner`, the runner absorbs the
  cancellation and unwinds the pipeline for you, so each processor's `cleanup()`
  still runs. Otherwise `bot()` sees a `CancelledError` wherever it is awaiting
  and cleanup is up to you. Either way it is not a chance for the bot to say
  goodbye — if you want that, keep your own timer that fires before the limit.

## [0.1.26] - 2026-07-28

### Fixed

- Shutdown now respects `SHUTDOWN_TIMEOUT` end to end. Before, the wait for
  background tasks to finish had no deadline, so a task that never finished
  could hold the pod open past the timeout until Kubernetes SIGKILLed it. The
  wait for background tasks and the application (lifespan) shutdown are both
  bounded by the same deadline now, and each logs a warning when it runs out
  of time instead of hanging.

- `SHUTDOWN_TIMEOUT` is read from the environment as a string, so it is now
  coerced to a float before the deadline math runs.

### Changed

- Shutdown deadlines use a monotonic clock, so a wall-clock (NTP) adjustment
  during shutdown can no longer stretch or shorten the timeout.

## [0.1.25] - 2026-07-27

### Fixed

- Structured log file sink writes synchronously (was queued): the final log
  lines before a hard process death (`os._exit`, SIGKILL) now reach disk and
  ship with the crash tail. Captured stdout/stderr keep one async pump hop and
  remain best-effort in the final microseconds — dying words said through the
  logger are guaranteed.

## [0.1.24] - 2026-07-27

### Changed

- Bumped minimum `nltk` from `>=3.9.4` to `>=3.10.0`. nltk 3.10.0 sandboxes
  file access to directories listed in `nltk.data.path`. The base image's
  pre-downloaded `punkt_tab` data is unaffected, but bots that read or
  download nltk data from a custom directory must now authorize it via
  `nltk.data.path.append(...)` or `NLTK_DATA`, or nltk raises
  `PermissionError`.

### Security

- Update dependencies to resolve security vulnerabilities: nltk 3.9.4 to
  3.10.0, pip 26.1.1 to 26.1.2, pydantic-settings 2.12.0 to 2.14.2.

## [0.1.23] - 2026-07-21

### Added

- Structured log emission for the Pipecat Cloud log-collection lane, active
  only when the platform sets `PCC_LOG_DIR` (no behavior change otherwise).
  The runner writes JSONL records (`@timestamp`, `stream`, `level`,
  `session_id`, `line`) to `$PCC_LOG_DIR/bot.jsonl` for an in-pod shipper to
  tail: framework log lines via a loguru file sink, and raw `print()` /
  stdout / stderr output via file-descriptor capture that passes the original
  bytes through unchanged (`kubectl logs` and existing collectors see exactly
  what they saw before). Captured output is attributed to the active session,
  with a short linger after session end so a bot's final output keeps its
  attribution.

## [0.1.22] - 2026-06-30

### Added

- WhatsApp bots can now access caller information (e.g. the caller's phone number) through the session `body` field. The `connection_callback` accepts an optional `call` parameter introduced on `Pipecat` `1.4.0`; when present, the call object is forwarded as `body` in `SmallWebRTCSessionArguments`.

### Fixed

- WhatsApp sessions that fail during webhook processing (invalid request format or internal errors) are now finalized immediately instead of waiting for the session manager timeout.

## [0.1.21] - 2026-06-20

### Changed

- Renamed the `PIPECAT_SETUP_FILES` observability hook from
  `setup_pipeline_task` to `setup_pipeline_worker` to match Pipecat 1.4.0's
  `PipelineTask` to `PipelineWorker` rename. The old name is kept as an alias,
  so the bot images work without a `DeprecationWarning` on Pipecat 1.4.0+ while
  remaining compatible with earlier versions.

### Security

- Update transitive dependencies to resolve security vulnerabilities:
  aiohttp 3.13.5 to 3.14.1, fastapi 0.127.1 to 0.137.1, idna 3.11 to 3.18,
  python-multipart 0.0.28 to 0.0.32, starlette 0.50.0 to 1.3.1.

## [0.1.20] - 2026-05-12

### Security

- Update transitive dependencies to resolve security vulnerabilities:
  pip 26.0.1 to 26.1.1, python-dotenv 1.2.1 to 1.2.2,
  python-multipart 0.0.26 to 0.0.28, urllib3 2.6.3 to 2.7.0.

## [0.1.19] - 2026-04-16

### Fixed

- Update transitive dependencies to resolve security vulnerabilities:
  aiohttp 3.13.3 to 3.13.5, Pygments 2.19.2 to 2.20.0,
  python-multipart 0.0.22 to 0.0.26.

## [0.1.18] - 2026-04-16

### Added

- Added support for Python 3.14, aligning with Pipecat 1.0.0's supported
  Python versions.

### Changed

- Updated `fastapi` upper bound from `<0.128.0` to `<1`.
- Bumped minimum `pipecatcloud` from `>=0.2.6` to `>=0.4.4`.
- Bumped minimum `nltk` from `>=3.9.3` to `>=3.9.4`.

### Deprecated

- Python 3.10 images are deprecated and will be removed in a future release.
  Pipecat 1.0.0 requires Python 3.11+. Please migrate to Python 3.11 or later.

## [0.1.17] - 2026-03-19

### Changed

- Filter Kubernetes health check probe requests (`/livez`, `/readyz`) from
  uvicorn access logs to reduce log noise.

## [0.1.16] - 2026-03-05

### Added

- Add `StartupTimingObserver` and `UserBotLatencyObserver` to the pipeline  
  to log observability metrics. Configurable via `OBSERVABILITY_OBSERVERS`  
  feature key (defaults to enabled).

## [0.1.15] - 2026-03-05

### Fixed

- Update package dependencies for `pip`, `nltk`, and `python-multipart` to
  security vulnerabilities.

## [0.1.14] - 2026-02-16

### Added

- Added `/readyz` and `/livez` Kubernetes health check endpoints. `/livez`
  always returns 200 OK. `/readyz` returns 200 OK by default, but customers can
  override the readiness check by defining a `readyz()` function in their
  `bot.py` that returns either a `bool` or a `dict` with a `ready` key:

  ```python
  # Simple
  def readyz() -> bool:
      return is_healthy()

  # With details
  def readyz() -> dict:
      if not db_ok():
          return {"ready": False, "reason": "database unavailable"}
      return {"ready": True}
  ```

- Added `daily.co/pipecat-cloud-base-version` OCI label to better track base
  image version and features in downstream images.

## [0.1.13] - 2026-01-19

### Added

- Added support for setting the Pipecat log level via an environment variable,
  `PIPECAT_LOG_LEVEL`.

## [0.1.12] - 2025-12-10

### Changed

- Improved handling for SmallWebRTCTransport; eliminates the need for Pipecat
  application code to handle multiple calls to the `bot()` method in the bot.py
  file.

## [0.1.11] - 2025-11-19

### Added

- Pre-download NLTK punkt_tab in the base image to ensure that the package is
  available at runtime.

## [0.1.10] - 2025-11-17

### Fixed

- Fixed an issue in the `Runner` where, when using `SmallWebRTCTransport`, the
  `request_data` was not being passed to the `SmallWebRTCRunnerArguments` body.

## [0.1.9] - 2025-10-28

### Added

- Adding support for Small WebRTC trickle ice.

### Changed

- Refactoring how we are building the base image. We can now print a
  summary of the features available in the base image, but only if the
  environment variable `PCC_LOG_FEATURES_SUMMARY` is set to `true`.

## [0.1.8] - 2025-10-24

### Added

- Added Python path config to site-packages for locating the `krisp_audio`
  package.

## [0.1.7] - 2025-10-14

### Added

- Added system dependencies for SmallWebRTCTransport to the pipecat-base
  image's Dockerfile.

## [0.1.6] - 2025-10-09

### Added

- Added support for `WhatsApp` in the base image.

## [0.1.5] - 2025-10-02

### Added

- Added support for `SmallWebRTCTransport` in the base image.

## [0.1.4] - 2025-09-12

### Added

- Telnyx and Plivo websocket connections can now optionally receive custom
  `body` information, which is provided via the `WebsocketSessionArguments`.

## [0.1.3] - 2025-09-09

### Added

- Added extra logging after the `bot()` function to tell when the function
  finishes, whether it finishes normally or raises an exception.

## [0.1.2] - 2025-08-29

### Added

- Added the ability to access the `FastAPI` application by extracting it into
  a module named pipecatcloud_system. This allows image developers to implement
  API methods in their bot that are accessible while a session is in progress.

## [0.1.1] - 2025-08-22

### Changed

- Migrated from `pip` to `uv` for dependency management, providing faster
  builds and more reliable dependency resolution.

- Updated base image to a `uv` native version. Updated from `python:3.12-slim`
  to `ghcr.io/astral-sh/uv:python3.12-trixie-slim`.

- Dependencies now installed in virtual environment (`/app/.venv`) for
  optimized Docker layer caching.

## [0.1.0] - 2025-08-18

### Changed

- The default base image now uses Python 3.12. This change brings better
  performance to your bots due to Python performance improvements, namely to
  `asyncio`. This affects the `dailyco/pipecat-base:latest` and
  `dailyco/pipecat-base:0.1.0` tags. Python 3.10 images remain available via
  `dailyco/pipecat-base:latest-py3.10` and `dailyco/pipecat-base:0.1.0-py3.10`.

## [0.0.9] - 2025-07-08

### Added

- Added support for Python 3.11, 3.12, and 3.13 (previously only 3.10)
- New image tags for specific Python versions:
  - `dailyco/pipecat-base:latest-py3.10` / `dailyco/pipecat-base:0.0.9-py3.10`
  - `dailyco/pipecat-base:latest-py3.11` / `dailyco/pipecat-base:0.0.9-py3.11`
  - `dailyco/pipecat-base:latest-py3.12` / `dailyco/pipecat-base:0.0.9-py3.12`
  - `dailyco/pipecat-base:latest-py3.13` / `dailyco/pipecat-base:0.0.9-py3.13`

### Changed

- Default Python version remains 3.10 for backward compatibility
- Existing tags continue to work unchanged:
  - `dailyco/pipecat-base:latest` (Python 3.10)
  - `dailyco/pipecat-base:0.0.9` (Python 3.10)
