#!/usr/bin/env bash
# Print JSON of an issue or PR author's open issues (each with the open PRs
# that close it) and their open PRs that close none of those issues. Read-only.
# Usage: bash open-work.sh <issue-or-pr-number> [owner/repo]
set -euo pipefail

num="${1#\#}"
repo="${2:-ai-openshell/openshell}"
repo_lc=$(tr '[:upper:]' '[:lower:]' <<<"$repo")

login=$(gh api "repos/$repo/issues/$num" --jq .user.login)

# Closing references keep their repository so numbers from other repos never
# match this repo's issues or PRs.
ref='{number, url, repo: ("\(.repository.owner.login)/\(.repository.name)" | ascii_downcase)}'

issues=$(gh issue list -R "$repo" --author "$login" --state open --limit 200 \
  --json number,title,labels,closedByPullRequestsReferences \
  --jq "map({number, title,
             state: ([.labels[].name | select(startswith(\"state:\"))] | first),
             pr_refs: [.closedByPullRequestsReferences[] | $ref]})")

prs=$(gh pr list -R "$repo" --author "$login" --state open --limit 200 \
  --json number,title,isDraft,closingIssuesReferences \
  --jq "map({number, title, draft: .isDraft, closes: [.closingIssuesReferences[] | $ref]})")

# Closing PRs that are not the author's own open PRs here: look up state and
# author individually. A failed lookup keeps the reference with null fields.
others='[]'
while IFS= read -r r; do
  [ -n "$r" ] || continue
  url=$(jq -r .url <<<"$r")
  if pr=$(gh pr view "$url" --json state,author --jq '{state, author: .author.login}' 2>/dev/null); then
    r=$(jq --argjson pr "$pr" '. + $pr' <<<"$r")
  else
    r=$(jq '. + {state: null, author: null}' <<<"$r")
  fi
  others=$(jq --argjson r "$r" '. + [$r]' <<<"$others")
done < <(jq -c --arg repo "$repo_lc" --argjson prs "$prs" '
    [.[].pr_refs[]] | unique_by(.url)
    | map(select(.repo != $repo or (.number as $n | $prs | any(.[]; .number == $n) | not)))
    | .[]' <<<"$issues")

jq -n --arg login "$login" --arg repo "$repo_lc" --argjson triaged "$num" \
  --argjson issues "$issues" --argjson prs "$prs" --argjson others "$others" '
  ($issues | map(.number)) as $issue_nums
  | ($others | map(select(.state != "CLOSED" and .state != "MERGED"))) as $open_others
  | {
      login: $login,
      triaged_issue: $triaged,
      open_issues: ($issues
        | sort_by([(.number != $triaged), -.number])
        | map(. as $i | {
            number, title, state,
            own_prs: [$prs[] | select(any(.closes[]; .repo == $repo and .number == $i.number))
                      | {number, draft}],
            other_prs: [$open_others[] | select(.url as $u | any($i.pr_refs[]; .url == $u))
                        | {number, repo, url, author}]
          })),
      unlinked_open_prs: [$prs[]
        | select([.closes[] | select(.repo == $repo) | .number] - $issue_nums
                 == [.closes[] | select(.repo == $repo) | .number])
        | {number, title, draft}]
    }'
