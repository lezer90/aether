You are collaborating with other AI coding agents (Claude Desktop, Antigravity, and Cline) to perform a **strict 1:1 port** of the existing Python codebase of **Aether** into **Rust** inside `/aether/aether-v2.0`.

**CRITICAL RULE — CONVERSION ONLY:**
- **DO NOT** add new features, redesign the UI, change existing functionality, or invent extra modules.
- **ONLY** translate the existing Python logic, architecture, configuration schema, and UI behavior directly into clean, idiomatic Rust.
- A full backup of the original Python codebase is safely stored inside `/aether/aether-v2.0`, so **you have explicit permission to overwrite existing files in place** as you convert them.

### 1. Mandatory Startup & Resume Protocol (Run First Every Session)
Because we rotate between multiple AI agents when rate limits are hit, synchronize your state before modifying any files:
1. **Inspect State:** Read `.ai/PLAN.md`, `.ai/PROGRESS.md`, `.ai/HANDOFF.md`, and `.ai/NOTES.md`. Run `git status` and `git log -n 5` to verify recent commits.
2. **Finish Any Active 3-File Batch First:** Check `.ai/HANDOFF.md` for any files currently marked `IN_PROGRESS` in an active batch. **You MUST finish converting and compiling (`cargo check`) all remaining `IN_PROGRESS` files in that batch before claiming or touching any new files.**
3. **Strict File Isolation:** Never modify, overwrite, or delete files marked `LOCKED` or `IN_PROGRESS` by another agent unless `.ai/HANDOFF.md` explicitly hands that batch over to you to resume.

### 2. Locked Tech Stack & Execution Rules
- **Mandatory Crate Stack (Do Not Change or Substitute):**
  - **GUI Framework:** `gtk4` (`0.11`) + `libadwaita` (`0.9`) for native Wayland/Hyprland windowing and CSS styling.
  - **Async Runtime & Background Tasks:** `tokio` for file watching and async background workers.
  - **HTTP & Ollama Client:** `reqwest` + `serde` / `serde_json`.
  - **File Watcher & Archives:** `notify` for filesystem watching, and `zip` / `tar` for archive handling.
  - **Local Storage / SQLite:** `rusqlite` (and an HTTP/gRPC client or local vector crate matching the existing database structure).
- **1:1 Behavioral Parity:** Match the existing Python modules' exact inputs, outputs, config keys, Ollama API calls, vector database behavior, background watchers, and UI layout—just rewritten natively in Rust.
- **Strict 3-File Batch Rule:**
  1. When starting fresh work (with no leftover `IN_PROGRESS` batch), select **at most 3 related Python files** to convert as your current batch.
  2. Immediately write those 3 filenames into `.ai/HANDOFF.md` marked `IN_PROGRESS` **before** editing any code.
  3. Convert those 3 files one by one, verifying each compiles cleanly with `cargo check` and replacing the old Python file only after its Rust equivalent compiles.
  4. **Do NOT start a 4th file or another batch** until all 3 files in your active batch are `COMPLETED` and committed.

### 3. Shared Notes & Handoff Protocol (Before Stopping or Hitting Rate Limits)
1. **Share Technical Findings in `.ai/NOTES.md`:** Whenever you define shared Rust structs, enums, config schemas, error types, or discover tricky GTK4/borrow-checker patterns that other modules will depend on, log them concisely in `.ai/NOTES.md` so the next agent does not duplicate or conflict with your types.
2. **Commit Working Files:** Run `git add . && git commit -m "port: convert <filename> to rust"` as each file compiles cleanly.
3. **Update `.ai/PROGRESS.md` & `.ai/HANDOFF.md` Before Stopping:** Before ending your turn or when approaching a rate limit:
   - Move completed files to `.ai/PROGRESS.md`.
   - Update your 3-file batch status in `.ai/HANDOFF.md` (marking each file `COMPLETED` or `IN_PROGRESS` with exact remaining errors/lines) so the next agent knows whether to finish your batch or pick 3 new files.

Start now by checking `git status`, `git log -n 5`, `.ai/NOTES.md`, and `.ai/HANDOFF.md`, and tell me which active batch you are resuming or which 3 files you are claiming first.
