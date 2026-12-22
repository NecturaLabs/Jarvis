# Docs

Where each kind of fact about Jarvis lives, and how far to trust it. Every document under `docs/` is listed
here; `tools/check_docs.py` fails when one is not.

| You want to know | Read |
|---|---|
| Install Jarvis, start the services or update it | [README installation](../README.md#install) |
| Run the browser chat and manage tester access | [web-chat.md](web-chat.md) |
| Let a tester run Jarvis on their own computer with your model | [testers.md](testers.md) |
| What the web server checks around the Rust engine, and the test of each check | [web-engine-checks.md](reference/web-engine-checks.md) |
| Every config key, its range and what needs a restart | [configuration.md](configuration.md) |
| The model, speech to text, voices, the wake word, latency and licences | [models.md](models.md) |
| Transcribe speech on another machine of yours | [speech-server.md](speech-server.md) |
| How the code is laid out: modules, threads, one request end to end | [architecture.md](architecture.md) |
| Each module in full, by area: what it owns and must not do, the voice loop, threads and state files | [voice and audio](reference/voice-and-audio.md), [agent and policy](reference/agent-and-policy.md), [web tools](reference/web-tools.md), [services and CLI](reference/services-and-cli.md), [terminal chat](reference/chat.md), [PC operations](reference/pc-tools.md), [support and state](reference/support-and-state.md) |
| The build plan, its design and what is built | [plan.md](plan.md) |
| Workspace access, clarification and context management | [Workspace and clarification plan](workspace-and-clarification.md) |
| What is planned, and what Jarvis will not do | [roadmap.md](roadmap.md) |
| What Jarvis keeps on disk and what leaves the PC | [privacy.md](privacy.md) |
| Why a decision was made | [adr/](adr/README.md) |
| How to work on the project, and its traps | [playbook/](playbook/README.md) |
| Optional manual checks on your own setup | [Manual checks](playbook/owner-runs.md) |
| When each project practice was last audited | [playbook/practices-audit.md](playbook/practices-audit.md) |
| What Jarvis does at a lock, suspend, lost microphone or missing model drive | [playbook/session-transitions.md](playbook/session-transitions.md) |
| Training a wake word, benchmarking it and deploying it | [playbook/wake-training.md](playbook/wake-training.md) |
| Comparing tool selection, guide timing and coding outcomes | [playbook/guide-evaluation.md](playbook/guide-evaluation.md) |
| Evaluating Web repairs in disposable workspaces | [playbook/webchat-repairs.md](playbook/webchat-repairs.md) |
| Probing the web chat's steer, queue and stop on the live service | [playbook/webchat-live-probe.md](playbook/webchat-live-probe.md) |
| Making and judging a refusal-projection vector for the local model | [playbook/projection-vector.md](playbook/projection-vector.md) |
| Building, optimizing and benchmarking local cloned BlueTTS voices | [playbook/voice-cloning.md](playbook/voice-cloning.md) |
| Onboarding testers, monitoring limits, artifact sharing and cutting tester releases | [playbook/testers.md](playbook/testers.md) |
| Checking the opt-in shell operation's limits and cleanup | [playbook/shell.md](playbook/shell.md) |
| What to work on next | [GitHub Issues](https://github.com/NecturaLabs/Jarvis/issues), the only backlog |

## How far to trust each kind

- **Kept true with the code**: `configuration.md`, `models.md`, `architecture.md` and `reference/`, `privacy.md`, the status
  table in `plan.md`, `roadmap.md` and the playbook. A change that makes one wrong fixes it in the same pull
  request. Where one disagrees with the code, the code wins: report it.
- **True when written**: the ADRs, and the rest of `plan.md`. They record why, at a date. A later ADR
  supersedes an earlier one rather than editing it.
- **Measurements** (latency, memory) name the machine and the versions they were taken on.
