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
- `handoff()` and `demonstrate()` ask Michael to act. Do not use them until you have tried the sign-in steps below and his Beeper and Gmail for login codes. A passkey prompt cannot work for you here yet: see Sign in.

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
This Chromium has no 1Password extension, so there is no 1Password popup. Do not install the extension, and do not unlock the 1Password app. Open the page first: it may be signed in already. If it asks for a sign-in, use the `developer` vault, the only one agents can read. The password goes from the vault into the field and must never appear in a message, a command line, a log or a screenshot. Step 4 is the only command that does this:
1. Find the login by its address, without showing a password: `op item list --vault developer --categories Login --format json`. Its host must be exactly the page's host. If there is none, stop and tell your lead.
2. Type the username with Browse.
3. The next step types into whatever has the keyboard, and your page is often in a second Chromium window, where `agent-desktop focus chromium` can pick the wrong one. So click the password field on the screen: `agent-desktop save`, `agent-desktop shot /tmp/x.png`, read where the field is, `agent-desktop click X Y`. Go on only if `hyprctl activewindow` shows this page's title and `await page.evaluate(() => document.activeElement.type)` returns `password`.
4. `set -o pipefail; op read --no-newline "op://developer/<item id>/password" | wtype -`. The command names only the item; the password itself goes through the pipe. Never print it, and never use `$(op read ...)`, a variable, a file, `agent-desktop type`, `browse fill` or a Browse call for it: those put it in a command line or in your session's record.
5. Take no screenshot and do not press "show password" until the page has moved on. Ask the page only whether the field is filled, never for its value. Submit with Browse, then `snapshot` to confirm you are signed in. If the browser offers to save the password, decline. End with `agent-desktop restore`.
If the site wants a code by email or text, read it from Gmail or Beeper; do not ask Michael first.

**Passkeys.** You may use one, but this browser has none for agents yet, so a passkey prompt cannot work for you. Close the prompt with Escape and look for another method on the page. If there is only the passkey or a backup code, stop and tell your lead which site it is. Never use a backup code without his yes.

## 1Password rules
- 1Password personal account only. Never print or log a password, code or token.
- Every login you add or edit in 1Password fills only on its exact host (the full subdomain it was made for: "only fill on this exact domain"), not the parent domain. Fix an existing agent-made login the same way when you touch it. Only the 1Password app can set this, so if it is locked, tell your lead.
