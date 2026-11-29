# Template: the page that puts the choice to the owner

Before you write it, run `check_design.py` on every design and `shoot.py` on each, and LOOK at the pictures yourself. A designer's own check is not yours. Publish each design as its own page, check each published link opens, and then put ONE question to the owner.

Write for a reader with no context, in plain short sentences. Put the question first or make it easy to reach. Link every design. Say what was not tested. Give your recommendation and say it is taste, so the owner's choice decides.

```markdown
# {{N}} designs for {{WHAT_IS_BEING_DESIGNED}}

**What this is.** {{N}} independent designs, each made by a {{MODEL}} designer using one of the {{N}} top-rated design skills. Each is a working mock-up with real data. Open them on {{THE_DEVICES_THAT_MATTER}}.

**What all of them do.** {{THE_REQUIREMENTS_IN_THREE_TO_FIVE_LINES}}

**The {{N}}.** One line each: letter, short name, the skill, what you see first, and the one thing that sets it apart. {{WHEN_INTERACTION_IS_FREE_AND_THEY_CONVERGED: "All {{N}} designers, working apart, chose the same way to {{MAIN_ACTION}}. They differ in look and in how they lay out each size."}} {{WHEN_ASSIGNED: the interaction model each was given.}}

**How the skills were picked.** The three measures and the dates read; name the weakest pick and why.

**Not tested.** {{WHAT_WAS_NOT_TESTED: say plainly. For example "No design was tried on a real phone or with real touch. Each designer checked its own page in a headless browser at the listed sizes." Say what you looked at yourself and what you did not.}}

## Question: which design should be built?

- **A. {{NAME}}** ({{LINK}}): {{ONE_LINE}}
- **B. ...**

**Recommend:** {{LETTER}}, because {{ONE_REASON_FROM_WHAT_YOU_SAW}}. This is taste: yours decides. **Leaves open:** {{WHAT_IS_NOT_DESIGNED_YET}}. **To reverse:** {{HOW_TO_CHANGE_THE_CHOICE_LATER}}.
```

Log the trial once, with `log_trial.py`: `--picked yes` or `no` when the owner has answered, `--picked pending` if you hand this page over unanswered (then do not log it again).
