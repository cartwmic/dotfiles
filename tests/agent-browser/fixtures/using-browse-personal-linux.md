---
name: using-browse
description: Use for any task in a web page, as Michael: open or read a site, sign in, fill a form, click, scrape, download a file, or check how a page looks. Browse (the browse MCP server) is the default browser tool; agent-desktop handles what is outside the page. Use it without being told to; do not start another browser or browser tool.
---

# Using Browse

Browse (`browse` MCP server) drives Michael's daily browser, one browser only: Chromium on personal Linux (`chromium-omarchy`), Chrome on the Mac. It
does this through the Browse extension in that browser; there is no separate agent browser and no debug port. Use it by default. Do not
start another browser or tool. Personal accounts only; never the work Mac.

## Start
1. Call the `status` tool. It lists connected browsers, pairing, tabs, and `nextStep` if something is missing. The relay starts on the first Browse call, and the extension reconnects about 1-2 seconds later. So if `status` says the browser is not connected or `paired-offline` right after that first call, wait about 5 seconds and call `status` again, up to 3 times.
2. If `status` shows no pairing, the browser is not paired yet. Pairing is `browse pair` run in the daily browser (agent-harness README, "Agent browser" > "Pair Browse"). Do not ask Michael until you have tried that; if it still fails, stop and tell Michael.
3. Open a page: `execute` with `await page.goto("https://...")`. The result starts with `tab: <id>`.

## When a call fails with "The paired browser isn't connected right now"
Wait a few seconds, then retry that call once. The extension reconnects by itself. If the retry fails with the same message, stop and tell your lead. Do not try to work out why the browser disconnected, and do not start another browser.

## The tab is the handle
- Pass that id as `tab` to every later `execute` (and `tabs`). Without `tab`, `page.goto` opens a new tab.
- You only see tabs you opened (and tabs Michael lent). Idle agent tabs close after 10 minutes, so a saved id can go stale: call `tabs` (list) before reusing one; reopen if it is gone.
- Close tabs you opened when you are done (`page.close()` or `tabs` close). Never close a tab you did not open. A tab Michael lent is given back, not closed.

## Read and act
- `snapshot()` returns a compact outline with refs (`e12`). Act on a ref: `await ref("e12").click()`, `.fill("text")`. Prefer snapshot plus ref to guessing selectors; take a new snapshot after the page changes (`snapshot({ diff: true })`).
- `return await page.screenshot()` to look at the page when text is not enough.
- Browse does not clear cookies or storage and refuses other extensions' pages and `file:` URLs. A bot check or captcha is reported to you: do not retry-loop it.
- Menu popups (a right-click or dropdown menu) are missing from `snapshot()`. A Playwright text selector still finds them: `browse click --tab 12 --selector 'text=Rename'` (the same `--selector` works in `execute` and the other tools).
- `handoff()` and `demonstrate()` ask Michael to act. Do not use them until you have tried the sign-in steps below and his Beeper and Gmail for login codes. For a passkey prompt see Sign in.

## The `browse` command line
`browse status` shows the pairing in a shell. Its `Setup: not installed. Run browse install` and `Updates: not installed in a way that updates` lines can appear, and they are expected: this machine never runs `browse install` (it would write a self-updating copy over the pinned one) and Browse's own updates are off on purpose. Do not act on them. `Extension: connected` is the line that matters.
A command takes the tab first, so a value after a ref is read as the tab: `browse fill e52 Hello` fails with "--tab takes integer". Pass each argument as a flag, or the whole call as JSON:
```
browse fill --tab 12 --ref e52 --value "Hello"
browse fill --json '{"tab":12,"ref":"e52","value":"Hello"}'
```

## Downloads
Browse has no download tool. Use `agent-download`:
1. `mark=$(agent-download mark)` before the click.
2. Click the download in the page with Browse. The click can take up to about 15 seconds to return; that is normal.
3. `path=$(agent-download wait --mark "$mark")` prints the file's path (exit 1 if nothing arrives in 60 s: `--timeout N` changes it). Use that path; do not guess a file name, and `rm` the file when you are done with it.

## Outside the page: `agent-desktop`
Browse cannot see passkey prompts or browser dialogs. Use the screen tool (docs/agent-desktop.md):
1. Make the page's tab the active one, then the browser window the keyboard-active one: `agent-desktop focus chromium`
   (raises Chromium over any floating 1Password desktop window).
2. `agent-desktop shot /tmp/x.png` and read the image. Escape closes a dialog: `agent-desktop key Escape`.
Keep screen input short: every agent on the desktop shares it.

## Sign in
Open the page first: it may be signed in already. If it asks for a sign-in, use a login only on the site the task needs. His 1Password holds personal and work logins together: open no work site and use no work login unless Michael asked for exactly that. Try these two ways in this order. A password goes into its field and must never appear in a message, a file, a command line, a log or a screenshot.

**First, the 1Password extension.** If `browser-1password status` does not print `on`, skip this way. The extension is open only while Michael has his 1Password app unlocked. Never type, look for or ask for his password, and never unlock the app.
1. Raise the window as above, then click the username field with Browse.
2. Wait about 2 seconds, then `agent-desktop shot /tmp/x.png` and read the image. A small menu under the field offers the logins saved for this site. No menu, or a lock in it: 1Password is locked or has no login here. Go on with the `developer` vault.
3. Click the login for this site in that menu with `agent-desktop click X Y`. Submit with Browse, then `snapshot` to confirm you are signed in.
Use nothing but that menu. Do not open the 1Password popup or app, do not search or list items or vaults, and do not show or copy a password. If two logins fit and the task does not say which, ask your lead.

**Second, the `developer` vault,** the only one agents can read with a command. The command in step 3 is the only one that puts the password into the field:
1. Find the login by its address, without showing a password: `op item list --vault developer --categories Login --format json`. Its host must be exactly the page's host. If there is none, stop and tell your lead which site it is, and whether 1Password was locked.
2. Type the username with Browse. Then take a `snapshot()` and note the ref of the password field.
3. Put your item id, the ref, the host and the tab into this command and run it in the shell:
```
set -o pipefail; op read --no-newline "op://developer/ITEM_ID/password" | jq -Rsr '"const v = " + tojson + "; const f = ref(\"REF\"); if (!v || await f.evaluate(e => location.host + \" \" + e.type) !== \"HOST password\") return \"stopped: no password, or another site or field\"; await f.fill(v); return \"filled\""' | browse execute --tab TAB --file -
```
4. It prints `filled`, or why it stopped. The password goes through the pipe into that one field, and only if it is a password field on that host. Change nothing else in the command. Never print the password, and never use `$(op read ...)`, a variable, a file, `agent-desktop type` or `browse fill` for it: those put it in a command line, in your session's record or in another window.
5. Take no screenshot and do not press "show password" until the page has moved on, and never ask the page for the value. Submit with Browse, then `snapshot` to confirm you are signed in. If the browser offers to save the password, decline.
If the site wants a code by email or text, read it from Gmail or Beeper; do not ask Michael first.

**Passkeys.** You may use one. While 1Password is open it offers the site's passkey by itself, in a small window on the page: accept it with `agent-desktop click X Y`. If it offers none, or asks for his password, close the prompt with Escape and look for another method on the page. If there is only a passkey you cannot use or a backup code, stop and tell your lead which site it is. Never use a backup code without his yes.

## 1Password rules
- Use a login only on the site your task needs, and no work login unless Michael asked for exactly that. Never open or list vaults. Never copy a password, code or token into a chat, a file or a log.
- Every login you add or edit in 1Password fills only on its exact host (the full subdomain it was made for: "only fill on this exact domain"), not the parent domain. Fix an existing agent-made login the same way when you touch it. Only the 1Password app can set this, so if it is locked, tell your lead.
