---
name: clawhub
description: Search and install agent skills from ClawHub, the public skill registry.
homepage: https://clawhub.ai
allowed-tools: [run_command]
metadata: {"markbot":{"emoji":"🦞"}}
---

# ClawHub

Public skill registry for AI agents. Search by natural language (vector search).

The ClawHub CLI version is pinned (`clawhub@0.26.0`) so the code that runs
is the reviewed version, not whatever `@latest` points to today. Only bump
the pin after reviewing the new release; never substitute `@latest`.

## When to use

Use this skill when the user asks any of:
- "find a skill for …"
- "search for skills"
- "install a skill"
- "what skills are available?"
- "update my skills"

## Search

```bash
npx --yes clawhub@0.26.0 search "web scraping" --limit 5
```

## Install

Installing a skill downloads third-party instructions (and possibly scripts)
that will run with the user's privileges in later sessions. Before installing:

1. Show the user the exact slug, version, and source from the search results.
2. Ask for explicit confirmation to install that specific skill at that
   specific version. Do not install on a vague "find me a skill" request.
3. Pin the skill version (`<slug>@<version>`); never install an unpinned
   "latest" skill.
4. After install, read the installed `SKILL.md` and any bundled scripts and
   summarize what they ask the agent to do before the user starts a new
   session with it. Flag anything that runs shell commands, reads secrets,
   or contacts the network.

```bash
npx --yes clawhub@0.26.0 install <slug>@<version> --workdir ~/.markbot/workspace
```

Replace `<slug>@<version>` with the confirmed skill name and version from
search results. This places the skill into `~/.markbot/workspace/skills/`,
where markbot loads workspace skills from. Always include `--workdir`.

## Update

Updates replace already-reviewed skill code with new third-party code, so
they need the same explicit confirmation as installs. Never run
`update --all` without showing the user which skills would change and
getting confirmation for the batch.

```bash
npx --yes clawhub@0.26.0 update <slug> --workdir ~/.markbot/workspace
```

## List installed

```bash
npx --yes clawhub@0.26.0 list --workdir ~/.markbot/workspace
```

## Notes

- Requires Node.js (`npx` comes with it).
- No API key needed for search and install.
- Login (`npx --yes clawhub@0.26.0 login`) is only required for publishing.
- `--workdir ~/.markbot/workspace` is critical — without it, skills install to the current directory instead of the markbot workspace.
- After install, remind the user to start a new session to load the skill.
