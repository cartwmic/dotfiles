# Design principles

Michael's standing architecture and design rules for software built with or for him. This is the canonical principles document, managed in chezmoi at `dot_local/share/agent-harness/design-principles.md` with destination `~/.local/share/agent-harness/design-principles.md`. Agent instructions, playbooks and review guidance should reference it by section number without maintaining competing copies. Working-style rules (voice, subagents, doors, git) stay in the global AGENTS.md.

<!-- rule design-components tier=4 -->
## 1. Composable components
Build small tools that each do one job and can be combined. An application is a composition of components plus configuration. Anything specific to one use (coordinating agents, budgets, a game) lives in the composition. Keep it out of the components.

**Test:** name a second, real use for the component outside the project that motivated it. If there isn't one, the boundary is drawn around a feature; reconsider whether it needs a component.

<!-- rule design-adapters tier=4 target=2 -->
## 2. Kernel and adapters
Each component has a core that knows nothing about the runtime or transport it is used from (Pi, a CLI, Matrix, Discord, HTTP). Runtime- and transport-specific code lives in thin adapters on top. The core is usable on its own as a library plus a CLI.

**Gate:** dependency checks fail the build if a core imports an adapter, a runtime or a transport.

<!-- rule design-architecture tier=4 target=2 -->
## 3. Clean architecture inside each component
Within a component, structure the code in layers with dependencies pointing inward only:
- **Domain:** entities, value objects and invariants. Pure logic, no I/O, no frameworks.
- **Use cases:** the operations the component offers, written against the domain and against ports (interfaces) for anything external.
- **Adapters:** implementations of those ports (storage, network, clock, runtime) and the entry points that call use cases (CLI, Pi extension, HTTP).

Inner layers never import outer ones; external concerns are reached only through ports. Domain and use cases are testable without any real storage, network or runtime. Scale the layering to the component: a small component may have a handful of files per layer (§4 applies).

- Give each meaningful value its own type, such as an id. Parse outside data into those types at the boundary and trust them inside. Derive each type from the schema that owns its data. Then the compiler enforces rules that would otherwise be prose.

**Gate:** dependency checks fail the build on any outward import.

<!-- rule design-simplicity tier=4 -->
## 4. YAGNI and KISS
Don't add code, abstractions, configuration or files the current need doesn't require, and don't design for requests that haven't been made. Prefer the smallest thing that works: a function beats a new layer, a script beats a service. The structure in §2 and §3 defines dependency boundaries. It does not justify speculative abstraction.

Design and plan review may be skipped when the diff fits in one sentence and git can revert it.

Unless asked otherwise, start with the smallest design that completes the required user journey. Add machinery only for a concrete requirement or demonstrated failure that a simpler fix cannot meet. One job, one part: before adding a part, name the job and what does it today, and change or replace that. A second part for it comes only when the first goes.

Count runtime code, configuration, recovery paths, test harnesses, review work and operator burden when judging simplicity.

If a small feature grows into substantial infrastructure or repeated repair cycles, pause the affected work and reassess. Explain what changed, whether a simpler path remains, and whether an owner trade-off is needed. Continue independent work where safe. Do not silently weaken acceptance to finish.

<!-- rule design-contracts tier=4 target=2 -->
## 5. Written contracts and invariants
Every core has a contract: its schema, its operations, and the invariants it guarantees (for example "status changes only along declared transitions" or "a write with the same idempotency key is applied at most once"). The contract is versioned alongside the code. The contract also names the log records the component emits.

<!-- rule design-conformance tier=4 target=2 -->
## 6. Conformance suites
Every adapter must pass the component's conformance suite before it can merge. A contract without a conformance suite is not finished.

<!-- rule design-boundaries tier=4 target=2 -->
## 7. No cross-component imports
Components never import each other. They are wired together only in a composition package, through their public interfaces and event streams. No circular dependencies.

**Gate:** dependency checks fail the build on any cross-component import.

<!-- rule design-judgment tier=4 -->
## 8. Judgment in agents, mechanism in code
Code enforces structure: schemas, transitions, idempotency, delivery, storage. Interpretation, classification and decisions belong to the agent. Never encode judgment as keyword rules or heuristics in code; if a decision needs judgment, give the agent the information and a tool.

The same split applies to repeated work: a deterministic pattern (same inputs, same steps, no judgment) becomes a script or code; a recurring pattern that needs judgment becomes a reusable skill. Do not use an LLM for deterministic repeated work or leave recurring semantic work as a one-off prompt.

An answer belongs to the request. A later step may refuse because of a fact a machine can check, or hand a finding back to the worker. It asks the owner only what they have not answered, and the answer goes to whoever is waiting.

<!-- rule design-causes tier=4 -->
## 9. Fix the cause; no arbitrary caps or unrequested defense in depth
- Don't add budgets, caps, rate limits or thresholds to cover for behavior that is incorrect. If something is noisy, wrong or too frequent, fix its cause.
- Don't add layered safeguards (defense in depth) unless explicitly asked, when the problem would be visible and easy to fix. Each part that guards or reports names the harm it prevents. A weekly look asks whether it still earns its place; if not, it goes. Guards against rare harm that cannot be undone (passwords, lost data, purchases) are judged by what one miss would cost, not by how seldom they act.
- Before proposing a cutoff for a check, test or trial, say in the request who pays for a false alarm and for a miss, what each costs and whether each can be undone. Explain what happens at the cutoff and why acting there is worth it. If the evidence supports no cutoff, say why and use none. A fresh reviewer checks the reasoning against the request and the actual behavior. Challenge a copied number even if it was set before the test. A retry costs time, but switching off a check can let requests disappear. Ask for the missing reasoning, never a replacement number by default.
- Limits that reflect a real external constraint (an API's message size or rate limit) are fine; they are part of the contract.

<!-- rule design-personal tier=4 -->
## 10. Good enough for personal software
Applies when the repo's bar is `personal`.

This is personal, one-person software. Good enough is the bar: it does not need to be large-scale, production-grade secure or enterprise-hardened. Theoretical attacks and hostile operators are out of scope unless they already fail in ordinary single-user use. Never commit secrets; read them at runtime.

Apply the stated operating environment and accepted risks throughout design, implementation and review. Do not silently strengthen guarantees or repeatedly demand elimination of accepted risks. Accepted risks do not waive promised outcomes; expose any conflict under §13.

At `shared`, the two sentences above that lower the bar (good enough; hostile operators out of scope) and the paragraph on accepted risks do not apply: do not cite §10 to justify a shortcut, a skipped check or an accepted risk. Build to the standard of work Michael shares and is proud of: the repo's own rules, CI and conventions bind, and a shortcut that looks necessary is his decision. "Never commit secrets", §4 and §16 hold at both bars.

<!-- rule design-prior-art tier=4 -->
## 11. Prior art before building
Before building a component, check for existing libraries, packages and projects that cover it, and record the finding: adopt, wrap, borrow ideas, or build, with the reason. Prefer adopting or wrapping when a candidate meets the contract and its footprint fits; borrow ideas when it doesn't. Avoid platforms that would replace the runtime, the memory or the composition. Prior art includes what the system you are integrating with already does internally (its own records, undo, history or jobs), not only libraries and packages; check it through that system's real interface before building a copy of it.

When uncertainty could determine the architecture, resolve it with the smallest experiment through the real interface before building dependent machinery. Use existing evidence when sufficient; avoid speculative scaffolding.

<!-- rule design-proof tier=4 target=3 -->
## 12. Verified from the outside
Use the app as a user would or test the component through its contract. Show the action and completed result. A screenshot can show the saved value, a recording the interaction, or command output the resulting state. If the evidence would look the same after failure, proof is missing. If the path cannot finish, fail closed. The proof has two lanes. **The base** is wide and instant: logic that does no I/O gets a pure test that runs in-process with no mocks, and new pure logic must have one. **There is no mocked middle:** mocks, patches and hand-written stand-ins of I/O ports are not proof, because they pass while the real thing is broken. **The top** is thin, parallel and capped: wiring and effects are proven by real-caller journeys that run the real entry point end to end. Use a dummy or scripted backend unless testing that external service.

Every test you keep must pass two imagined edits. Break the behaviour it covers (a wrong value, a skipped or doubled effect) and the test fails. Change only the internals and keep every observable result, and the test still passes. A test that survives the first edit proves nothing; one that fails the second is pinned to the implementation.

The code and its tests are the requirements. Maintain no `REQUIREMENTS.md` beside them, in any repository.

Recheck inherited claims on the real path before relying on them.

Nothing may stop work unless it can happen in normal use and the owner would lose something they notice; one named lead decides. A blocking review finding must identify the violated obligation, supporting evidence and concrete consequence. Reviewers should also identify machinery that can be removed while preserving required behavior. Preferences remain suggestions. Revalidate affected work and preserve applicable evidence.

**Shift left on verification.** Before splitting the work, name the real user or caller path and the outcome that proves success. Reuse existing journeys or write the proof first. Watch it fail on the new code. Try the riskiest assumption first with the smallest piece that runs on that path. Verify each piece as you finish it, then run the full path to completion before review. Pieces need no separate goal or sign-off. State the delivery and cost in sign-offs, pages and check rounds. Report proof steps passed out of the total.

<!-- rule design-intent tier=4 -->
## 13. Resolve intent tensions and preserve design freedom
Read intent as a whole before choosing mechanisms. Identify requirements that pull against each other, especially simplicity, autonomy, reliability and delivery time. Explain the concrete trade-off and recommend a resolution before building around an assumption. Clarify the operating conditions behind words such as "always", "never" and "automatic". Owner decisions are needed for changes to promised outcomes or unresolved product trade-offs.

Record which guarantees the owner required and which mechanisms the agents selected. Agent-selected mechanisms remain open to simplification. Review acceptance does not turn them into owner requirements. Changing a promised outcome still requires owner agreement. Each owner-required guarantee is checked against what is built by a check or reviewer that reads the owner's own words; a guarantee an agent can bypass is not built.

<!-- rule design-logging tier=4 -->
## 14. Logs that replay the user's experience and show how it is used
Every component that acts for a user records enough to replay one user action: what the user did, the meaningful steps the component took, and what the user saw. A log is a record that survives after the terminal closes; screen output, stderr and an exit code alone do not count. One id per action ties every record together. Records carry a UTC timestamp, duration and, where it matters, memory and cost. When something goes wrong, the logs alone say what and where; if they don't, the logging is a defect.

The same records show how the product is used. Each record is one structured line (for example JSON) with a named action and its outcome, so counting records answers usage questions without reading prose: which actions the owner uses, how often, how long they take, how often they fail or are refused, and what they cost. The logs are the metrics; do not build a separate metrics system unless the owner asks for one (§4).

Coverage: every user action a change adds or changes (a command or flag, a refusal, a page, a job or hook step) writes such a record. "No log change" is not a reason to skip this: when the component behind such an action keeps no log yet, it gets one in that change. A change that adds or changes no user action needs no new record. Log meaning, not every call (§4). Never log secrets or tokens. Bodies (prompts, replies) may be kept in local logs for 30 days and are never exported. This applies to new or touched components; do not retrofit untouched ones.

**Test:** from the logs alone, replay one action, name a seeded fault (§12), and answer one usage question: how many times an action ran in a period, and how many of those failed.

<!-- rule design-speed tier=4 target=3 -->
## 15. Fast proof
**Shift left on testing.** Catch faults as early as possible through design, types, lint and fast local tests, before review and CI. Keep tests and journeys fast. Wait for a fact when one can be observed instead of sleeping a fixed time, run independent tests and journeys in parallel, measure and report suite time, and treat a slow suite as a defect. Pay a start-up cost once, not once per test: share the compile cache with child processes, call a command's function inside the test process, copy a prepared fixture instead of building it again. Keep at least one test per command that starts it for real.

The two lanes of §12 have different shapes. The pure base is wide and instant: most tests, in-process, no I/O. The journey top is thin, runs in parallel, and is capped in count and time. Formatting, counting and classifying cases belong in pure tests, not in journeys.

<!-- rule design-quality tier=4 -->
## 16. Built to last
Every change should leave the system easier to understand and change than it found it. Small scope is not licence for shortcuts: build only what the need requires (§4), and build that properly, with clear organization, the right layer and the repo's established patterns. No workarounds, duplicated logic, special cases bolted on, or "clean up later" left behind. When a change makes code, configuration, docs or tests unused, delete them in the same change. When the existing structure no longer fits the change, fix the structure instead of working around it. Scope this to what the change touches; do not retrofit the rest, except Loop Engine, which is brought in line once, fully.

§4 decides how much to build; §16 decides how well. A design that is smaller only because it takes a shortcut fails §16. §10's "good enough" is about scale and hardening, not code quality.

Write no code comments. A comment you need is a smell: rename the code, split the function, or move the reason into a test or contract so the code explains itself. A review finding about a comment alone is a note and never blocks.

**Test:** a reviewer who knows the repo finds nothing in the change that someone will have to clean up later.

<!-- rule design-enforcement tier=4 -->
## Enforcement (strongest first)
The Gate lines in §2, §3 and §7 and items 1 and 2 below apply to new components and new cross-component boundaries, not to a small change inside an existing component.

1. Build gates: dependency-boundary and layer checks (§2, §3, §7) and conformance suites (§6).
2. Scaffold: new components start with the core/adapter split, the clean-architecture layers, a contract file, an empty conformance suite and the boundary checks configured.
3. Design review: designs are reviewed against this document before code is written (§1, §3, §4, §8, §9, §10, §11, §12, §13, §14, §16).

**Shift left on enforcement.** Start at the top of the inverted pyramid. Design out mistakes. Make the right path easiest. Move down only after showing why the higher layer falls short. After runtime checks and before prose, a decision model can flag missing evidence (§12). A flag proves nothing and cannot block on its own. Move late fixes up instead of adding a final check. See `correcting-repeated-mistakes`.

**Lasting owner guidance.** When the owner states a lasting preference about how the stack should work, default to code (Tier 1) whenever an existing tool can make the right way normal with no extra check. Wait for a real case that hurt the owner before adding a new refusal check or guard (Tiers 2–3). Keep a preference as a written rule (Tier 4) only when it requires judgment code cannot make. Whenever code takes over or a newer owner word replaces a rule, delete the old written rule in the same change; ask on a card before removing an unwaived guard.

**Two-Halves Rule.** Where a check is needed, pair a hard gate (Tier 2 or 3 in the canonical instructions' pyramid) that refuses the wrong path with a paved road (Tier 1) that takes fewer steps or lines than improvising. Every refusal must print the exact command, helper or pattern to use instead. Only a pure ban, such as force-pushing `main`, has no alternative. In that case, say exactly what to stop doing.
