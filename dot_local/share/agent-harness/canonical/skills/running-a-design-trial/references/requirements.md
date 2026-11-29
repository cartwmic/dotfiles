# Template: the requirements file (function only)

Fill every `{{BLANK}}`. Save it as `REQUIREMENTS.md` in the trial's folder. It says what the page must do and nothing about how it looks: a design that copies the look of an existing product defeats the trial. Every designer gets this file and nothing else about the product.

```markdown
# {{WHAT_IS_BEING_DESIGNED}}: what it must do (function only)

This file says what it is for and what it must do. It says nothing about how it looks: that is yours.

## Who uses it

{{ONE_PARAGRAPH: who, on what device, in what situation, how much they read, what they want first. Plain facts, no taste.}}

## The owner's words

{{THE_OWNER'S_OWN_WORDS, quoted exactly, with the date. Do not paraphrase.}}

## What it must do

1. {{A numbered, testable point. One behaviour each. Say "what", never "how it looks".}}
2. ...

## What it must not do

- {{A hard limit, such as "no settings screen" or "no line without its source".}}

## The data

{{The file beside this one (for example `items.json`), what each field means, and "use them as they are: do not reword, drop or invent lines".}}

## Layout

One page must work at all of these sizes. They are sizes and rules only; the looks of any existing product are not a reference.

| Name | Width range or size | Test sizes | Rules (input, minimum control size, text size, safe areas, height) |
|---|---|---|---|
| {{e.g. Phone}} | {{e.g. up to 767 px}} | {{e.g. 390x844, 328x640}} | {{e.g. one thumb; controls at least 44 px; body text at least 16 px}} |

Everywhere: nothing scrolls sideways. Choose the layout by the window's width and height, not by guessing the device.

## What you deliver

{{The files: one self-contained page, the note, the screenshots (names and sizes).}} The first line of the page says: "Mock-up: {{WHAT_IS_REAL_AND_WHAT_IS_NOT}}."
```

## Where the facts come from

- The requirements are the owner's words turned into numbered points. Keep a point only if a person could test it.
- If a size, a breakpoint or a data field must come from an existing product, start one separate read-only helper whose brief says: "report only layout facts (breakpoints, tested window sizes, touch-target rules) and data fields; report nothing about colour, type, spacing style, imagery or tone." Paste its facts into the layout table. No designer ever reads the product itself.
- Real data goes in as a file copied word for word by a small script or a helper; a designer never retypes it.
- Leave the interaction out when interaction is `free`. When it is `assigned`, keep the requirement that the user can do the task, and put the chosen interaction in that designer's own paragraph (see the designer brief), not here, so the file stays the same for every designer.
