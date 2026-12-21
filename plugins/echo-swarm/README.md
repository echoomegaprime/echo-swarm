# Echo Swarm plugin for Claude and GPT

One plugin folder, packaged for both hosts. Both connect to the same MCP server,
`https://swarm-app.echo-op.com/api/plugin/mcp`, over OAuth.

| File | Host |
|---|---|
| `.claude-plugin/plugin.json`, `.mcp.json` | Claude Code |
| `plugin.json`, `mcp.json` (portable Agent Plugins format) | ChatGPT desktop (Work mode / Codex) |
| `.codex-plugin/plugin.json`, `codex.mcp.json` | Codex CLI (compatibility manifest) |
| `skills/echo-swarm/SKILL.md` | All hosts |

Marketplaces at the repo root list this folder:

- `.claude-plugin/marketplace.json` for Claude Code;
- `.agents/plugins/marketplace.json` for ChatGPT and Codex.

## Tools

The server exposes these tools:

- `swarm_convene` and `swarm_ping` run the live council.
- `swarm_maximalist_*` runs fusion over 40 seats, and the top-3 Trinity fuses the result.
- `swarm_brain_*` reaches the recovered Swarm Brain.
- `swarm_certificate_status` and `swarm_certificate_artifact` return the signed release certificate.

The skill tells the model when to use each one and what it must not claim.

## Install

**Claude Code**

```
/plugin marketplace add echoomegaprime/echo-swarm
/plugin install echo-swarm@echo-swarm
```

Then sign in: run `/mcp`, select `echo-swarm` and choose Authenticate. You can also run
`claude mcp login echo-swarm`.

**Claude.ai or Claude Desktop**

Go to Settings > Connectors > Add custom connector and enter the URL
`https://swarm-app.echo-op.com/api/plugin/mcp`. OAuth sets itself up.

**ChatGPT desktop (Work mode or Codex)**

```
codex plugin marketplace add echoomegaprime/echo-swarm
```

Restart the ChatGPT desktop app. Open the Plugins Directory, choose **Echo Swarm**, then install and connect.

**Codex CLI**

Add the marketplace as above and install **Echo Swarm**. Then run `codex mcp login echo-swarm`.

## Sign-in

Every host signs in the same way:

1. The host registers itself as an OAuth client (dynamic client registration).
2. swarm-app shows an **Approve** page that asks for the owner key (`SWARM_MCP_TOKEN`).
3. After approval, the host gets an access token and a refresh token.

Only callbacks on an allowlist can register: localhost (CLIs), `claude.ai` / `claude.com`,
`chatgpt.com`, and the Grok and x.ai callbacks. A model never sees or enters the owner key.

The `x-echo-agent` header labels the calling surface: `claude`, `chatgpt` or `codex`.

## Verify

```
claude plugin validate ./plugins/echo-swarm
claude plugin validate .
curl -s https://swarm-app.echo-op.com/.well-known/oauth-protected-resource
```

A connected host should list the `swarm_*` tools. Run `swarm_certificate_status`: it should report
`complete: true` with all three signatures verified.
