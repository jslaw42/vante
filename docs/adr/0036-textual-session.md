# Session on the terminal's alternate screen

Supersedes [ADR-0029](0029-session-tui-layout.md).

Run `vante open` as a Textual app on the alternate screen. The session header sets the upper limit of scrolling. The bottom panel stays in place while the analyst scrolls the transcript.

## Considered Options

- Native scrollback lets the analyst scroll past the header into earlier shell output.
- A full-screen prompt_toolkit application avoids a new dependency but leaves scrolling and overlays to vante.
- Textual supplies the scroll container, layout and headless test driver. Its `RichLog` fixes line breaks at write time, so each transcript entry gets its own static widget that reflows on resize.

## Consequences

Both stdin and stdout must be terminals. Leaving the alternate screen restores the shell. Only the most recent 500 transcript entries stay mounted, so the earliest output leaves the screen in long sessions. Rich renders completed Markdown blocks, and prompt_toolkit still provides the editing buffer, history and completion. Capturing the mouse means the analyst selects text with the terminal's modifier-drag. The terminal's own search only covers what the alternate screen shows, so the session searches the transcript itself.
