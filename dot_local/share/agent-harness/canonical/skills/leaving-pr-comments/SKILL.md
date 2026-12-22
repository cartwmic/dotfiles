---
name: leaving-pr-comments
description: Use whenever you draft or post a GitHub pull request comment on the owner's behalf.
---

# Leaving PR comments

Use `pr-thread-reply` with `--body-file` for every agent-authored comment.
That includes top-level PR comments, inline review comments, review thread
replies and bot re-run requests. Never fall back to `gh pr comment` or
`gh api` to post a comment.

## Draft

Start with the conclusion. Cite the exact line, observed behavior, check
result or steps to reproduce it. Separate what you verified from your
judgment. Cut filler and canned thanks. Use the `no-ai-slop` skill.

Check the whole comment for secrets and private details, including quoted
text and attachments, before calling the helper. For a reply to a person,
show the owner the final text with attribution and get approval for that
exact reply before sending. Put only the reply in the body file.

## Post once

The helper uses the active `gh` login to prepend this header exactly once,
even if it's already present. Never add a header or a model name yourself.

```md
> [!NOTE]
> 🤖 Agent-assisted reply for @<login>
```

The helper runs `public-text-check` on the assembled comment, posts once
and verifies the stored ID, URL and body. Request `--resolve` only on a
bot's thread. If a person or unknown author is already in it, the helper
refuses before posting: get approval as above, then send the reply without
`--resolve`. With `--resolve`, after a verified post, the helper re-reads all participants,
paging past 20 replies. It resolves only bot threads where each reply came
from a bot or the owner. Leave threads with human or unknown participants open.

Exit 3 means partial success (even if no URL or ID came back). Report any
posted URL and ID, note if the receipt was incomplete, and never retry posting.
Exit 2 with `post-failed` means the post itself failed, but the comment may be
there. Look on the pull request before you try again.
