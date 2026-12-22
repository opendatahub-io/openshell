---
name: triage-helper
description: Use when triaging, assessing, or reviewing an OpenShell (ai-openshell/openshell) GitHub issue or PR, or when asked who filed it, what they have contributed before, or what else they have open ("other open").
metadata:
  internal: true
---

# Triage Helper

Wraps the [`triage-issue`](../triage-issue/SKILL.md) skill with context about the submitter for the maintainer reading the result.

## No arguments

If `/triage-helper` was invoked with no arguments, reply with exactly this and end your turn:

```
Usage:
  /triage-helper <issue>              Triage an issue: submitter stats now, report when ready
  /triage-helper <issue> dry run      Same, but post nothing and change no labels on GitHub
  /triage-helper other-open [issue]   Submitter's open issues and PRs (default: last triaged issue)
  /triage-helper <login>              Submitter stats for a GitHub login or profile URL
```

## Workflow

Your first message to the user is the submitter stats. For an issue, the triage report comes in a later message.

0. **If the user gave a GitHub login or profile URL instead of a number, resolve it to N first.** Search for the author's newest open issue. If that search succeeds with no match, search for their newest issue or PR of any state. Use the first number found. Name the item you chose in the submitter section. Treat the request as submitter-only: never start `triage-issue` from a login. Report that the user has no issues or PRs in the repo, with the profile fields from `gh api users/<login>`, only after both searches succeed with no match. If a search fails, say so instead.

   ```bash
   gh search issues --repo ai-openshell/openshell --author <login> --state open --sort created --order desc --limit 1 --json number
   gh search issues --repo ai-openshell/openshell --author <login> --include-prs --sort created --order desc --limit 1 --json number
   ```

1. **Run the submitter script** (below). Its `is_pr` field says whether N is a PR.
2. **If N is a PR, or the user asked only about the submitter** (who filed it, what they have contributed), send the submitter section without "Triage is running." and end your turn. `triage-issue` handles issues only: never start it for a PR, or for an issue the user did not ask to triage, assess, or review.
3. **If N is an issue the user asked to triage, assess, or review, start the triage in a background subagent** in the same turn, with this prompt:
   > Use the `triage-issue` skill on ai-openshell/openshell issue #N. In your final report, write every issue or PR reference as `[#N](https://github.com/ai-openshell/openshell/issues/N)`.

   If the user asked for a dry run, add: "Dry run: do not post comments, change labels, or close anything."
4. **Send the submitter section to the user and end your turn.** The subagent keeps working in the background.
5. **When the subagent's report arrives,** relay it to the user, following the link rules below.

For a batch ("triage issues"), do `triage-issue`'s preview and confirmation in this session first. Then run steps 1–4 for each confirmed issue.

## Subcommand: `other-open [N]`

Triggered by `/triage-helper other-open`, "other open", or asking what else the submitter has open. It summarizes the submitter's open issues and PRs. N is the issue or PR whose submitter you mean. Without N, use the item most recently triaged in this conversation. If there is none, ask for the number.

```bash
bash <this-skill-dir>/scripts/open-work.sh <N>
```

Render the JSON as one line per open issue (issue N first, as the script orders them), then one line per unlinked PR:

```markdown
Open issues from [@login](https://github.com/login), each with its open PR:

- [#3960](https://github.com/ai-openshell/openshell/issues/3960)/PR [#3962](https://github.com/ai-openshell/openshell/issues/3962): <summary>
- [#3961](https://github.com/ai-openshell/openshell/issues/3961)/PR [#3975](https://github.com/ai-openshell/openshell/issues/3975) (draft): <summary>
- [#3882](https://github.com/ai-openshell/openshell/issues/3882)/PR [#3901](https://github.com/ai-openshell/openshell/issues/3901) by @author: <summary>
- [#3877](https://github.com/ai-openshell/openshell/issues/3877)/no PR: <summary>
- PR [#2184](https://github.com/ai-openshell/openshell/issues/2184), no linked issue: <summary>

<one sentence naming each issue whose state label is not `state:triage-needed`, with its label>
```

- The PR slot lists `own_prs`, then `other_prs` with "by @author". Separate multiple PRs with commas. Write "no PR" when both are empty.
- An `other_prs` entry whose `repo` is not `ai-openshell/openshell` links to its `url` with text `owner/repo#N`. A null `author` means the lookup failed: write "by unknown author".
- `<summary>` is a plain-English one-line version of the title, without the conventional-commit prefix.

## Issue and PR references in chat

Every issue or PR number you write in chat is a markdown link whose text is `#N`:

```markdown
[#3955](https://github.com/ai-openshell/openshell/issues/3955)
```

- Use `/issues/N` for PRs too. GitHub redirects it to `/pull/N`, so no lookup is needed.
- A reference to another repo is `[owner/repo#N](https://github.com/owner/repo/issues/N)`.
- This applies to every mention: headline, findings, related work, the submitter section, and lists of numbers.
- Text posted to GitHub (triage comments) uses plain `#N`, which GitHub links on its own.

## Submitter

```bash
bash <this-skill-dir>/scripts/submitter.sh <issue-or-pr-number>
```

It prints JSON with the item type (`is_pr`), the author's profile, their association with the repository, and their PR and issue counts in the repo **excluding the item being triaged**. `counts_excluding_this_item` is null when a GitHub search failed or returned a partial result set; write "unavailable" for the PR and issue lines then. Every call it makes is a read-only GET.

The scripts and the `gh` searches in this skill need network access with TLS verification. Inside the Claude Code sandbox, `gh` fails with `x509: OSStatus -26276`. When that happens, retry the same read-only command outside the sandbox through the normal approval flow, and tell the user why. If the retry is denied, unavailable or unsuccessful, use the "Script denied or errors" row.

The submitter message, filled from the JSON:

```markdown
**Submitter of [#N](https://github.com/ai-openshell/openshell/issues/N):** <name or "no name listed"> ([@login](https://github.com/login)). Triage is running.
- **Affiliation:** <company or "none listed">; repo association: <author_association>
- **PRs:** <merged> merged, <closed_unmerged> closed unmerged, <open> open
- **Other issues:** <completed> completed, <not_planned> not planned, <duplicate> duplicate, <open> open
```

Affiliation comes only from the profile `company` field. `author_association` is GitHub's own value: `OWNER`, `MEMBER` (member of the `ai-openshell` org), `COLLABORATOR`, `CONTRIBUTOR`, `FIRST_TIME_CONTRIBUTOR`, `FIRST_TIMER` or `NONE`.

## Common mistakes

| Mistake | Fix |
|---|---|
| Waiting for the triage report before showing submitter stats | Stats go out first, while the subagent runs |
| Running `triage-issue` inline in this session | Always run it in a background subagent |
| Starting `triage-issue` for a PR or a submitter-only question | Check `is_pr` and what was asked; those get the submitter section only |
| Bare `#3967` in chat | `[#3967](https://github.com/ai-openshell/openshell/issues/3967)` |
| Counting the triaged item as one of their open issues or PRs | Use the script's counts; they already exclude it |
| Inferring employer from association or org membership | Report the `company` field and the association as given |
| Calling `gh` directly for a login instead of running the script | Resolve the login to an item number (step 0), then run `submitter.sh` |
| Script fails with `x509: OSStatus -26276` | Sandbox TLS issue: retry outside the sandbox through the normal approval flow; if denied or unsuccessful, use the fallback below |
| Script denied or errors | Send the section anyway, mark fields "unavailable", and give the user the exact command to run |
