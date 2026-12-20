# Session TUI: pinned bottom panel over native scrollback

`vante open` pins a bottom panel with a non-full-screen prompt_toolkit `Application`. The transcript prints above it into the terminal's native scrollback.

## Considered Options

- An alternate-screen app would take over scrolling, selection and search. Keeping the transcript in the terminal lets the analyst use all three as usual and leaves the transcript in place after quit.
- Textual would add a dependency. prompt_toolkit already handles input, and printing the transcript separately keeps the existing tests that capture it as text.

## Consequences

Input stays live during turns. Questions temporarily replace the input in the panel. In-memory progress events keep the jobs list current. Each role can opt into displaying reasoning in the panel for the duration of a turn.

## Superseded (2026-12-20)

Superseded by [ADR-0036](0036-textual-session.md).
