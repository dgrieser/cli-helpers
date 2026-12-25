<!-- Generated from lib/cli-helpers/comment-style.md.in by make agent-instructions. -->

# Comment style

Applies to every comment published on a GitHub PR or issue or a GitLab MR or work item.

## Language

- Write the published prose in German. Keep code, identifiers and quoted literals in their original language.
- Keep everything else in English: conversation, progress updates, preview labels, approval questions and final reports.

## Wording

- Omit greetings, titles, severity prefixes, praise, background and summaries.
- Put code identifiers, paths, flags and literals in Markdown backticks.
- Claim only what you verified. Mention tests, merges or deployments only when confirmed. Say so when a change exists only locally.

## Length and content

| Comment | Length | Content |
|---|---|---|
| Review finding | One short sentence, ideally 5–12 words, at most 20 without the suggestion block | The concrete problem or its effect |
| Thread reply | One short sentence, ideally 5–12 words, at most 20 | What changed, what remains open or why nothing changes |
| Top-level update | One sentence for one change, short bullets for several | Concrete outcomes that matter to the people following the PR, MR or issue |

## Examples

- Finding: “`items[0]` löst bei leerer Liste einen Fehler aus.”
- Fixed: “`parseConfig` prüft jetzt leere Eingaben.”
- Fixed only locally: “Die Prüfung auf leere Eingaben ist bisher nur lokal ergänzt.”
- Partly fixed: “Leere Eingaben sind abgefangen, `null` ist noch offen.”
- Not changed: “`loadConfig` lehnt leere Werte bereits ab, daher bleibt der Code unverändert.”
