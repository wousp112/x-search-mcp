---
name: x-search
description: Use when a task needs live evidence from X (Twitter) - current discussion, reactions to a launch or event, what a specific account said, rumor tracking, or thread context - through the x-search MCP server's x_search tool. Also use to check whether that server has working xAI credentials.
---

# X Search

The `x-search` MCP server exposes two tools:

- `x_search`: Grok searches X, reads the posts, and answers with citations.
- `x_search_status`: reports whether xAI credentials are available.

## When to use it

- The answer depends on what people are saying on X now, or on a specific post, account or thread.
- The user asks for X reactions, sentiment, or claims made on X.

Do not use it for general web facts. Use web search for those.

## How to call it

1. Write one focused question per call. Billing is per post fetched, so a precise query gives better results for the same cost.
2. Add filters when you can:
   - `allowed_x_handles` (max 20, no `@`) to read specific accounts, or `excluded_x_handles` to drop some. Not both.
   - `from_date` / `to_date` as `YYYY-MM-DD`. `to_date` is exclusive.
   - `enable_image_understanding` / `enable_video_understanding` only when the media matters. They cost more.
3. Pick a depth:
   - `standard` (default): one agent. Use it for facts and normal research. Optionally set `reasoning_effort` (`low` for a quick fact, `xhigh` for hard synthesis).
   - `deep`: 4 agents that cross-check. Use it when the answer feeds an important decision.
   - `deep_max`: 16 agents. Use it only when the question splits into 4 or more independent parts, when `deep` returned conflicting claims or too few citations, or when the user asks for maximum depth.

## How to read the result

- Keep the source URLs, handles and dates from `citations` and `inline_citations` in your answer.
- `degraded: true` means filters were active but no citations came back. The answer likely came from model knowledge. Do not present it as verified X evidence.
- An answer with empty `citations` and `inline_citations` is unverified, even when `degraded` is false.

## When it fails

- Timeout or no citations: do not resend the same query. Narrow it (dates, accounts, fewer topics), split it, or cross-check with another source.
- `No xAI credentials`: tell the user to set `XAI_API_KEY` for the server, or run `x-search-mcp auth login`. Call `x_search_status` to confirm.
- An error saying credits ran out: stop calling the tool and use other sources.
