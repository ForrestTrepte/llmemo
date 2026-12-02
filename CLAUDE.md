# CLAUDE.md

Instructions for AI agents working in this repo. The project's goals, requirements,
decisions, and next steps are in the README. Read it first:

@README.md

Keep this file to agent workflow only. If information would also help a human
contributor, put it in README.md or a linked doc in `docs/`. Don't rely on private agent
memory to carry lessons between sessions. If something is worth remembering, write it
into a checked-in file.

## Starting a session

- Run `git fetch` and bring local `main` up to date with `origin/main` before reading the
  docs or branching. Pull requests are merged on GitHub, so a local `main` can be behind
  without any other session running, and work based on it may repeat a merged change.
- Read the README's **Decisions**, **Open questions**, and **Next steps** first. Don't
  reopen a recorded decision unless the user asks to. If you think one is wrong, say so
  and ask.
- If the user's request is vague, propose the top item in **Next steps**.

## Ending a session (or finishing a meaningful chunk of work)

- Update the README: add new decisions to the Decisions table (with the date and
  reason), remove open questions that have been answered, and rewrite **Next steps** so
  a fresh session can continue without this conversation's context.
- Leave history to git. Don't keep a changelog in the docs.

## Commits and review

Work on a branch, never on `main`. There are two modes:

- **Review each commit (the default).** One commit per issue or self-contained change,
  plus a separate release commit. Before each commit, stop and show the user what it
  will contain (the files, a summary, the test results, and any change to
  `python/llmemo-api.pyi`), and commit only after they
  approve. Each commit should pass the tests on its own. If work for several commits has
  piled up uncommitted, rebuild each commit's state in turn rather than committing it
  all together.
- **Batch mode.** Commit as you go without stopping, and the user reviews the whole series
  in a pull request at the end. The user may ask for it to get through a series of tasks
  without pauses. You may ask for it when it would help, e.g. to try different
  approaches and commit and revert freely, or to see how a series of changes fits
  together before the user reviews one. Ask before switching. Batch mode lasts until
  that series is done.

In either mode, keep commits to one issue or change each, and say `Closes #n` in a
commit that finishes issue n.

## Requirements

- Requirement IDs (K1, S5, …) are stable. Don't renumber them. To withdraw one, strike it
  through and say why. Add new requirements at the end of their group.
- When adding a requirement, tag where it came from (`[CE n]`, `[T]`, `[WS]`, `[SC]`,
  `[user]`).
- Refer to requirement IDs in code comments, tests, and the spec when they explain why
  something is done.
- ConceptExpansion's requirements (`[CE n]`) come from a list it has since removed; the
  README links to the last commit that has it. They're tracked only in this README now.
  If you change how one of them is met, say so to the user. Don't edit the other repo.

## The format is a contract between languages

- Any change to how keys are canonicalized or hashed, to the entry schema, or to the
  directory layout must update the spec and the test vectors in `spec/` at the same time,
  and bump the matching format version if old files would read differently.
- Never let Python-specific behavior into the format: `str()` or `repr()` of objects,
  `hash()`, pickle, `json.dumps` defaults, `Decimal`, enum names that nobody chose on
  purpose, or local-time datetimes. Before relying on any serialization detail, check it
  against [docs/cross-language.md](docs/cross-language.md).
- Even before a TypeScript package exists, design APIs and files so it could be written
  from the spec alone.

## The other projects

- SoCloverAI, Threshold, WordSpace, and ConceptExpansion are reference material for
  now. **Don't change those repos** (no commits, branches, PRs, or issues) unless the user
  asks.
- To read one, make a shallow clone into the scratchpad:
  `gh repo clone ForrestTrepte/<repo> <scratchpad>/repos/<repo> -- --depth 1`. Their caches
  are large (WordSpace about 104k files, SoCloverAI's embeddings 2.1 GB), so exclude
  cache folders when listing or searching. For example:
  `git ls-files | grep -v -E 'cache/|llm-cache/|embeddings-cache/'`.
- Update [docs/prior-art.md](docs/prior-art.md) when you learn something new about those
  caches. Keep its "as of" date current.

## Tests and spending

- Prefer real LLM calls to mocks. Use the cheapest model that exercises the code path. A
  test run may spend at most $0.10, and the spending limit (M6) must always enforce that.
  OpenRouter's key comes from a Codespaces secret in an environment variable. Claude CLI
  tests run on the owner's subscription, and its usage limits are shared with interactive
  use, so keep those calls few and small (e.g. Haiku). Use fakes only for things a real call
  can't produce on demand, such as a timeout or two writers racing.
- Never put API keys or other secrets in code, tests, test vectors, or docs.

## Asking the user

- Ask about things that are the user's call: scope, public API names, the license,
  publishing, and anything in **Open questions**. For routine choices, pick a sensible
  default, record it, and say what you chose.
