# Roadmap

What Jarvis plans, and what it will not do. The detail lives in
[GitHub Issues](https://github.com/NecturaLabs/Jarvis/issues), ordered by priority (`priority:p0-critical` to
`priority:p3-low`); this page names the themes and links them. [docs/plan.md](plan.md) holds the design and
says which parts are built.

## Themes

- **Verification**: tool use on the local model is measured in #17, and speech-to-text models in #28.
  For optional checks on your own hardware, see [Manual checks](playbook/owner-runs.md).
- **Install and maintenance**: the one-line installer (#16), updater and failed-update rollback (#21),
  and `jarvis uninstall` (#118) are built. Desktop session commands live in #22.
- **Operating the PC**: typed PC operations (#9; stats, files, stopping and opening programs, the PC's volume and
  other media players are built; switching the workspace a monitor shows is not), and an off-by-default shell
  operation that refuses serious commands and also runs Omarchy's commands (#19, built; nothing asks before an
  action since ADR 0041).
- **Research**: web search, page reading and Reddit through a local SearXNG are built (#10).
  Setting SearXNG up from the installer remains (#157).
- **Voice polish**: speaking the first sentence while the rest is generated (#12) and follow-up requests
  without the wake word (#11) are built. A bare "Jarvis" wake word (#15) is not planned.
  The [Omarchy bar module](configuration.md#the-omarchy-bar-module-14) is available (#14). Still to build:
  interrupting Jarvis by voice without its own voice waking it (#13).
- **Browser chat**: invited testers use Jarvis from a browser, each in a profile isolated from the PC
  ([web-chat.md](web-chat.md), ADRs 0046 to 0049). Its security audit is #156.
- **Accessibility** (not filed as issues yet): a text-only way to use Jarvis and a screen-reader check of
  the chat window; see [ACCESSIBILITY.md](../ACCESSIBILITY.md).

Anyone who connects Spotify creates their own Spotify developer app (the maintainer's was #8, now done).

## Not planned

These are product decisions, not gaps (see [AGENTS.md](../AGENTS.md#product-rules-from-the-owner-they-shape-the-code) and
[ADR 0005](adr/0005-local-only.md)):

- a hosted model backend or a paid API, even as an optional fallback;
- sending what the owner says, or what the PC plays, to a service other than the one a feature needs;
- subagents, delegation or a second-agent tool: one agent does all the work;
- loading global agent instructions or executing plugin hooks, commands, agents, scripts or MCP servers;
  explicitly enabled marketplace skills are read as text ([ADR 0027](adr/0027-skill-plugins.md));
- desktop notifications: Jarvis replies by voice;
- tool calls that skip the policy engine, or boundaries that are enforced only in the prompt;
- support for operating systems or desktops other than Linux with Omarchy, PipeWire, Voxtype and Strata (a
  port would need its own discussion first).
