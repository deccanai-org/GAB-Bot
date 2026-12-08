# Production operations

## Supported target and release gates

One Discord server, one active instance, SQLite on a persistent filesystem with
reliable locking. The bot owns its output directory through an OS lock. Horizontal
replicas and a production Slack rollout are outside this release target.

Use Python 3.11. The hashed locks target Linux x86_64; ordinary requirements remain
available for local Windows development. Run:

```sh
python -m pip install --require-hashes --only-binary=:all: -r requirements-dev.lock
python scripts/verify_release.py --full
python -m pip_audit --strict --progress-spinner off
docker build -t gab-faq:release-candidate .
docker run --rm --read-only --network none \
  --tmpfs /tmp:rw,size=256m \
  --tmpfs /app/output:rw,uid=10001,gid=10001,size=64m \
  --memory 1536m --cpus 1.5 \
  gab-faq:release-candidate python scripts/smoke_image.py
```

Full acceptance prohibits skipped tests, requires a real model, checks the
67-question retrieval evaluation (at least 90%, no critical failures), and runs
100 concurrent-search requests through four workers with a p95 budget of five
seconds. This is a local-search gate, not a promise about external-provider latency.
Known evaluation misses must still be reviewed; uncertain answers are escalated.
Keep a separate set of paraphrases and actual pilot failures for future regression
cases instead of weakening the evaluator to make a release pass.

CI performs these gates with immutable action references and a pinned base image.
Passing local checks does not mean a GitHub workflow or live deployment has run.

For a trusted corporate TLS interception environment, provide its approved public
CA bundle as a BuildKit secret:

```sh
docker build --secret id=build_ca,src=/path/to/approved-ca-bundle.pem -t gab-faq:release-candidate .
```

The bundle is used only while installing dependencies and fetching model files.
It is not copied into the image. Never disable TLS or package hash verification.
If runtime Discord/provider traffic also requires that CA, have the platform owner
mount the approved bundle and configure SSL_CERT_FILE/REQUESTS_CA_BUNDLE explicitly.

## Test-server pilot

Use a separate Discord application, token, and server. Configure channel/category
names, enabled Message Content Intent, staff contacts, and private staff channels.
Keep GAB_ENVIRONMENT=staging during the pilot. Verify:

- startup, slash-command sync, reconnect, and restart without duplicate panels;
- representative FAQ questions for each role, off-topic queries, and QM isolation;
- private exports from a requester with limited channel access;
- long replies, escalation ownership, delivery failure, retry, and cooldowns;
- task/throttle requests, attachment limits, and plaintext credential redaction;
- reminder delivery, replies after a reminder, and recovery of old pending cards;
- SIGTERM during an active request, committed data recovery, and backup restore.

Production readiness additionally validates one guild, resolved answer/staff
channels, required bot permissions, a staff destination hidden from the default
role, synchronized commands, writable query/ticket state, and an initialized FAQ
engine with its required Alibaba key or, in search mode, real local embeddings.
Review all other roles allowed into staff channels;
checking the default role alone cannot prove every role assignment is private.

## Deploy and roll back

Jenkins (`Jenkinsfile`, agent `backend`) runs the standard flow used by the other
services: build, offline image smoke test, push to ECR `gab-bot-prod` tagged with the
build number, then apply `k8s-manifests/prod/` to the `prod-cluster` EKS cluster in
namespace `gab-bot`, pinning the image by digest. A rollout that is not ready within
12 minutes is undone automatically. `ACTION=Rollback` takes a previous build number;
`ACTION=Restart` restarts the pod. Secrets come from AWS Secrets Manager `prod/gab-bot`
(`DISCORD_TOKEN`, `DASHSCOPE_API_KEY`) through the `gab-bot-prod` ExternalSecret.
The job checks out GitHub with the Jenkins credential `github-gab-bot`.

The manual steps below describe the same release by hand.

1. Save and verify current state before replacing an existing pod. Old emptyDir
   data must be copied out first; PVC configuration does not migrate it.
2. Provision `k8s-manifests/prod/output-pvc.yaml` with the cluster's StorageClass.
   Confirm the volume is writable by UID/GID 10001 and supports SQLite locking.
3. Create/update the existing Kubernetes secret through the organization's secret
   manager. Keep tokens out of source, image build arguments, and shell history.
   Qwen requires `DASHSCOPE_API_KEY` with access to Qwen3-Omni-Flash in Singapore.
   The old `ANTHROPIC_API_KEY` is unused and is never reused for Alibaba.
4. Publish the tested image to the existing registry and obtain its registry digest.
5. Render the actual manifest, replacing the intentionally unusable template tag:

```sh
python scripts/render_release.py \
  --image REGISTRY/REPOSITORY@sha256:VERIFIED_DIGEST \
  --output artifacts/deployment.yaml
```

Apply the rendered deployment through the approved delivery pipeline and wait for
readiness. The rollout is Recreate, so expect a brief interruption; two consumers
must not run concurrently with the same token/output directory. Set contact mention
IDs when staff pings are required. The template enables GAB_ENVIRONMENT=production.

For rollback, render/apply the previous verified digest. Preserve the PVC. The
current schema changes are additive; future destructive migrations need their own
backup and compatibility plan. Do not restore a database over an active process.

## Model provider settings

Environment variables (secrets as for the other keys: ignored `.env` or the `/app/secrets` files).
Unset means the production defaults, unchanged.

| Variable | Default | Meaning |
| --- | --- | --- |
| `DASHSCOPE_API_KEY` | none | Key for Alibaba Model Studio (Singapore). Used when `GIGI_LLM_API_KEY` is empty. |
| `GIGI_LLM_API_KEY` | none | Key for the endpoint in use. Wins over `DASHSCOPE_API_KEY`. A value alone is enough for Gigi to start answering. |
| `GIGI_LLM_ENDPOINT` | `https://dashscope-intl.aliyuncs.com/compatible-mode/v1/chat/completions` | Full chat/completions URL. HTTPS only; the key is sent here. |
| `GIGI_LLM_MODEL` | `gab_faq.model` (`qwen3-omni-flash`) | Model name sent to the provider. Setting it lifts the check that `gab_faq.model` is `qwen3-omni-flash`. |
| `GIGI_LLM_ZDR` | `1` (on) | Zero data retention for Command Code (`x-cmd-zdr: 1`). `0`/`false`/`off`/`no` turns it off; `1`/`true`/`on`/`yes` or unset keeps it on; any other value stops Gigi at start. Ignored for other providers. |
| `GAB_CONFIG` | `config.yaml` next to `bot.py` | Path of the config file to load (process environment, read at start; not from `.env`). Mount a dev config and point this at it; no rebuild. |

The DashScope-only body fields `enable_thinking` and `modalities` are sent only when the endpoint
host contains `dashscope`; other providers get the plain OpenAI-style body (streaming with usage).
The shared provider quota and the `model_limits` caps apply to every provider. Run `gigi check` to see
the endpoint host, model and whether a key is set. Example for the Command Code provider
(`GET https://api.commandcode.ai/provider/v1/models` lists the model ids):
`GIGI_LLM_ENDPOINT=https://api.commandcode.ai/provider/v1/chat/completions`.

Requests to a `commandcode.ai` host carry `x-cmd-zdr: 1` (zero data retention) unless `GIGI_LLM_ZDR=0`: Command Code
then routes only to upstreams that keep nothing and do not train on prompts. A model with no such
upstream answers `422 cmd_zdr_no_providers`, so pick a ZDR-capable model (`gigi ping` shows it).
`gigi check` prints whether zero data retention is on.

## Health, alerts, and capacity

- `/health/live`: event loop is serving requests. A gateway outage alone does not
  make this fail.
- `/health/ready`: gateway, initialization, command sync, storage writes, production
  routes, and admission/draining state.
- `/metrics`: aggregate, low-cardinality counters/gauges; no questions, tokens,
  or user labels. Metrics reset on process restart.

The health port is internal; no public Service or ingress is created. Configure
your Prometheus target's job as `gab-faq`, or adapt the sample rules in
`monitoring/alerts.yaml`. Deliver alerts through the existing incident system.
The repository does not provision a monitoring server or notification account.

Initial resource budgets are 250m/512Mi requests and 1500m/1536Mi limits. Confirm
these on the actual node during the pilot. Watch queue saturation, timeouts, gateway
disconnects, disk space, failed staff operations, and unresolved-ticket age. Native
inference has fixed worker limits even when callers time out. A native library
that hangs cannot be force-killed safely inside its Python thread; the pod's
termination grace period is the final process boundary.

For gateway outages, inspect connectivity and permissions before restarting. For
storage errors, stop rollout, inspect free space/mount health, and retain the PVC.
For FAQ quota exhaustion, the bot sends a local limit reply without another
lookup or staff-card flood. Qwen errors escalate without retries or provider
fallback. Missing embedding weights in explicit search mode use uncertain keyword
retrieval. Keep quota state on the output PVC
and include it in backup/restore. Do not increase workers before measuring load.

### Provider capacity for 700 freelancers

Planning figures, measured or taken from Alibaba's model page on 15 Nov 2026:

| Item | Value |
| --- | --- |
| Demand | 700 freelancers x 20 questions = at most 14,000 provider requests a day (about 10 a minute if spread over 24 hours, about 23 over a 10-hour day; bursts are higher) |
| Alibaba account limit, qwen3-omni-flash, Singapore | 60 requests and 100,000 tokens a minute, shared by every key in the account |
| One request (measured live) | about 1,650 input and 11 output tokens, so the token and request limits both bind at about 60 a minute |
| Latency (measured live) | about 0.7 s a request, so 4 workers can send far more than 60 a minute: Alibaba's limit, not the bot, is the ceiling |
| Cost ceiling | 14,000 x 1,650 tokens at the printed USD 0.43 per million input and 1.66 per million output is about USD 10 a day if everyone uses their full allowance |

The bot keeps its own whole-bot cap, `model_limits.provider_requests_per_minute`
(50). Past it a question waits up to 10 seconds for a slot, then receives a "busy,
ask again in about a minute" reply. That reply is not an escalation, sends nothing
to Alibaba, and is refunded from the user's 20-a-day allowance. Without the cap, a
burst above Alibaba's limit would be rejected, and every rejected question would
become a staff card and DMs. A request that Alibaba rejects anyway (for example
because other applications share the account) still escalates, as before.

If the freelancers will ask in bursts (for example at onboarding), ask Alibaba to
raise the account limit first, then raise `provider_requests_per_minute` to stay
below the new limit. Watch the log line "Qwen request turned away: provider
request cap reached"; frequent occurrences mean the cap is the bottleneck.

## Work OS integration

`gab_faq.workos` in `config.yaml` (all off until `enabled: true`). It also needs the environment
values `WORKOS_API_KEY` (service-account key with a write grant on the `discord` area; read from the
environment or `/app/secrets/WORKOS_API_KEY`), `WORKOS_API_BASE` and `WORKOS_APP_BASE`. If any is
missing the integration stays off and a warning is logged at start-up (never the key).

| Setting | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` | Master switch. |
| `poll_seconds` | `15` | Outbox poll interval (5 to 3600). |
| `channel_refresh_minutes` | `10` | `GET /discord/channels` refresh (1 to 1440). |
| `report_doubts` | `true` | `POST /discord/doubts` after each staff card, `/throttle-request` and `/task-issue`. |
| `use_on_duty` | `true` | Name the people from `GET /discord/on-duty` on the card; Work OS pings them, this bot does not DM them. |
| `outbox` | `true` | Perform the queued actions (`thread_message`, `dm`, `card_update`, `control_panel_post`) and ack them. |
| `disable_local_reminder_when_live` | `true` | Skip the 60-minute reminder while the outbox poll is succeeding; reply detection continues. |
| `clock_commands` | `true` | Register `/clockin`, `/break`, `/resume`, `/clockout`, `/oncall` and `/rota`. Set `false` once every Gigi-served project is switched to the Work OS app, which registers the same commands. |

Multi-bot: Work OS serves several bots and scopes channels and the outbox to the calling bot's
service-account key. A key with no bot record gets 403 `not_registered` (one warning is logged, then
the bot behaves as if the integration were off until an admin registers it); intake into a channel
another bot serves gets 409 `wrong_bot` (logged, the staff card is unaffected).

Slash commands (only while the integration is on): `/clockin`, `/resume`, `/clockout` call
`POST /discord/clock-links` and reply privately with a link button that works once for 5 minutes;
`/break` calls `POST /discord/clock/pause`. Each person can use a command once every 10 seconds.
Work OS 403 reasons are explained to the user: `not_linked`, `not_eligible`, `not_registered`.

Fail-safe behaviour: reporting, button events and the outbox run in the background and never delay an
answer; on-duty is tried once with a 2 second limit and skipped for 30 seconds after a failure; every
failure falls back to `support.contacts` and the local reminder. The outbox cursor (`workos:outbox`) and
the Work OS doubt id of each ticket are kept in `faq_state.sqlite3` on the output volume. Mentions in
outbox text come only from `mention_user_ids`; `@everyone`, `@here` and role mentions are removed.
Metrics: `gab_workos_requests_failed_total`, `gab_workos_doubts_reported_total`,
`gab_workos_doubts_refused_total` (a doubt Work OS refused with a 4xx; logged at error level),
`gab_workos_outbox_delivered_total`, `gab_workos_outbox_failed_total`.

### Channels handed to the Work OS app (`role: handoff`)

Work OS decides this per channel (`GET /discord/channels` rows carry `role`; missing means `intake`).
An admin switches a project to the Work OS app; this bot picks it up on its next channel refresh.
In `intake` and unmapped channels the bot behaves as before, except that every doubt it reports
carries a `classification` (category, confidence, topic, summary; categories from
`GET /discord/categories`, refreshed with the channel map).

In a `handoff` channel (`gab_faq/handoff.py`):

- The bot still answers first. An answer is reported with `POST /discord/faq-answers` (`kind: first`)
  before it is posted; it is not posted when Work OS answers `post: false` (it already took the
  message in).
- Anything it cannot resolve becomes a Work OS doubt and the bot posts nothing: `POST /discord/doubts`
  with `handoff_reason` (`unanswered`, `not_enabled`, `ask_person`, `faq_limit`, `repeat`, `followup`,
  `support_command`) and the classification. No staff cards, topic cards, reminders or "contact the
  team" text. "Ask a person", `/throttle-request` and `/task-issue` confirm privately ("Sent to the
  team", with the ticket id when Work OS returns one).
- Messages in a doubt's thread or replies to it: the bot asks `GET /discord/doubts/context` first and
  answers only when `gigi_may_answer` is true (untaken doubt, or a staff member mentioned the bot),
  again report-before-post (`kind: followup` or `staff_request`). Answers to the asker carry a
  "This solved it" button (`POST /discord/faq-answers/feedback`). Unanswered follow-ups stay silent.
- "Ask Gigi" in Work OS arrives as the outbox action `faq_request`: answered in the doubt's thread
  (report-before-post), or reported `outcome: handed_off` when there is no answer.
- "+1" messages, bot and webhook authors, and messages with sensitive information
  (`gab_faq/sensitive.py`, the Work OS contract rules) are ignored; the Work OS app removes and
  reports sensitive messages, the bot never does.
- Doubts and answer reports that fail on a network error or 5xx are kept in `workos_queue.sqlite3`
  (output volume) and retried with backoff for 24 hours.

Rollback is a channel switch in Work OS (`role` back to `intake`); nothing changes in this bot.

## Backups, restore, and retention

```sh
python scripts/manage_data.py backup --source output --destination /backup/unique-snapshot
python scripts/manage_data.py verify --source /backup/unique-snapshot
# Stop the bot first; destination must be a new empty directory:
python scripts/manage_data.py restore --source /backup/unique-snapshot --destination restored-output
```

Backups use SQLite's online backup API and include query/ticket databases and panel
IDs, with SHA-256 verification and SQLite integrity checks. Each database is
consistent individually; the two databases are not one cross-file transaction.
JSONL audit files are not included by this tool; archive those separately if needed.
Test restoration regularly and store encrypted backups off the bot's PVC with
appropriate access controls. A backup on the same disk does not protect against
volume loss. The operator must configure the schedule and external destination.

Existing records are preserved; automatic deletion is disabled pending an explicit
retention decision. Resolved tickets, audit logs, and backups contain operational
metadata and must follow that decision. Disk-pressure alerts are provided. Never
silently purge user data to satisfy a storage target.

## Reference semantics

Probe behavior follows the [Kubernetes probe documentation](https://kubernetes.io/docs/concepts/configuration/liveness-readiness-startup-probes/).
Container restrictions follow the [Kubernetes security-context documentation](https://kubernetes.io/docs/tasks/configure-pod-container/security-context/).
