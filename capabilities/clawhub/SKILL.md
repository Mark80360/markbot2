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

## Install chain (staging -> import, never workspace-as-skill-root)

`~/.markbot/workspace` is a model-writable scratch area and is **not** a
skill root: markbot never loads skills from there, and the registry
refuses to register it as one. Installing straight into the workspace
would either do nothing or, worse, make unreviewed third-party
instructions loadable. The only supported chain is:

1. Download into a staging directory under the workspace.
2. Review the staged files with the user.
3. Import into the learned layer with `markbot skills import`, which
   validates the frontmatter and records provenance (source, slug,
   version, and a content hash computed by code, not by the model).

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
4. Download to staging only:

```bash
npx --yes clawhub@0.26.0 install <slug>@<version> --workdir ~/.markbot/workspace/.clawhub-staging
```

5. Read the staged `SKILL.md` and any bundled scripts
   (`~/.markbot/workspace/.clawhub-staging/skills/<slug>/`) and summarize
   what they ask the agent to do. Flag anything that runs shell commands,
   reads secrets, or contacts the network. Show the user the file list.
6. Only after the user confirms the reviewed content, import it into the
   learned layer (this records provenance; do not copy files by hand):

```bash
markbot skills import ~/.markbot/workspace/.clawhub-staging/skills/<slug> --source clawhub --slug <slug> --version <version>
```

   If a skill with the same name already exists, show the user that it
   will be replaced and add `--force` only with their confirmation.
7. Clean up the staging copy and remind the user to start a new session
   to load the skill.

Never use `--workdir ~/.markbot/workspace` (that would put skills in
`workspace/skills/`, which is deliberately not loaded), and never copy a
skill into `~/.markbot/learned/` by hand — the import step is what
validates it and records where it came from.

## Update

Updates replace already-reviewed skill code with new third-party code, so
they need the same explicit confirmation as installs. Never run
`update --all` without showing the user which skills would change and
getting confirmation for the batch. Stage, review the diff against the
installed copy, then re-import with `--force`:

```bash
npx --yes clawhub@0.26.0 install <slug>@<new-version> --workdir ~/.markbot/workspace/.clawhub-staging
markbot skills import ~/.markbot/workspace/.clawhub-staging/skills/<slug> --source clawhub --slug <slug> --version <new-version> --force
```

## List installed

```bash
markbot skills
```

(Installed skills live in the learned layer; their provenance is in
`~/.markbot/learned/skills/<name>/.markbot-provenance.json`.)

## Notes

- Requires Node.js (`npx` comes with it).
- No API key needed for search and install.
- Login (`npx --yes clawhub@0.26.0 login`) is only required for publishing.
- The staging `--workdir` is critical — without it, skills download to
  the current directory, and the review/import steps above would be
  skipped.
