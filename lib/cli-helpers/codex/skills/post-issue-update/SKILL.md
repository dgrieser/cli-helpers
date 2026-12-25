---
name: post-issue-update
description: Draft and publish a short German top-level comment on a GitLab work item or GitHub issue about completed work its description and comments do not yet cover. Preview the comment for explicit approval before posting. For PR or MR updates, use $post-update.
---

# Post a work item or issue update

Read [comment-style.md](comment-style.md) next to this file before drafting. It defines the language, wording and length of top-level updates.

## Find what is new

- Use the requested GitLab work item or GitHub issue. If none is specified, look for a clear link from the current task, branch, PR or MR. Verify the host, project, item type and title. Ask if the target is missing or ambiguous. Prefer connected host tools, with `glab` or `gh` as needed.
- Identify work completed in the current task or the range the user specifies. Verify relevant outcomes against diffs, commits, linked PRs or MRs, or observed results. Mark local-only changes as such. Mention tests, merges or deployments only when confirmed.
- Read the item's current description and all pages of comments, including replies and resolved discussions. Compare by meaning. A request, plan or automatic link to a change alone does not document completion. Use linked PRs and MRs as evidence, but judge coverage on the item itself. Keep only meaningful new details. If nothing new remains, report that and stop.

## Draft and approve

- Draft one comment about what now works or changed for the people following the item.
- Show the work item or issue link and exact comment body. Wait for explicit approval before posting. Preview any revised body or target for fresh approval.

## Publish

- Recheck the item, discussion and supporting evidence immediately before posting. If the update is now fully covered, stop. If only part remains new or accurate, preview the revised text and get fresh approval.
- Post the approved body as one top-level comment on the approved item. Leave the description, status and discussions unchanged. If the write times out, check for the comment before retrying. Return the posted comment link or report the failure.
