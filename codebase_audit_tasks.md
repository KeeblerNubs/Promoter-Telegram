# Codebase Audit: Proposed Fix Tasks

## 1) Typo Fix Task
**Title:** Correct README references to non-existent script name (`pb.py`)

**Issue found:** The repository's runnable bot entrypoint is `promoter.py`, but the README repeatedly instructs users to edit/run `pb.py`, which does not exist in this repo.

**Why this matters:** New users following setup instructions will hit immediate “file not found” errors.

**Proposed implementation task:**
- Replace `pb.py` references with `promoter.py` in setup/run sections and file tree.

**Acceptance criteria:**
- README setup section says `Step 5: Configure promoter.py`.
- README run command shows `python promoter.py`.
- README file structure lists `promoter.py` as main script.

---

## 2) Bug Fix Task
**Title:** Prevent crashes when callback handler tries to broadcast without a loaded promo

**Issue found:** In the callback flow, selecting a folder (`data.startswith("folder_")`) can call `send_promo_to_chat(d.id, promo_msg)` even if `promo_msg` is `None`, leading to a runtime error when `promo_msg.raw_text` is accessed.

**Why this matters:** Users can reach folder selection and trigger a broken send path, causing f ailed broadcasts and poor UX.

**Proposed implementation task:**
- Add an early guard in the `folder_` callback branch:
  - If `promo_msg` is missing, return a user-visible message guiding them to create/load a promo first.
- Optionally disable or hide “Choose Folder and Send” until `promo_msg` is present.

**Acceptance criteria:**
- Folder-send callback never throws due to `promo_msg is None`.
- User receives actionable guidance instead of silent failure/traceback.

---

## 3) Comment/Documentation Discrepancy Task
**Title:** Remove hardcoded API credentials and align generator script comments with secure usage

**Issue found:** `gen_string.py` contains hardcoded `api_id` and `api_hash`, but comments imply users should provide their own values. This is both a security smell and documentation mismatch.

**Why this matters:** Committed credentials are unsafe and can mislead users into unsafe patterns.

**Proposed implementation task:**
- Replace hardcoded credential literals with environment variable input (or interactive prompt).
- Update comments so they match the actual input mechanism.
- Add README note showing secure usage (`export USER_API_ID=...`, etc.).

**Acceptance criteria:**
- No real-looking credentials remain in source files.
- `gen_string.py` fails fast with a clear message if credentials are missing.
- README and script comments describe the same setup path.

---

## 4) Test Improvement Task
**Title:** Add unit tests for folder parsing and promo-send preconditions

**Issue found:** There are no tests in the repo, despite several error-prone branches (folder extraction, empty folder handling, and promo preconditions).

**Why this matters:** Regressions in broadcast safety and callback logic are likely and currently undetected.

**Proposed implementation task:**
- Introduce a small pytest suite that covers:
  - `safe_title` behavior for `.text` objects and plain strings.
  - `create_spinner_animation` wrap-around behavior.
  - Callback precondition behavior when `promo_msg` is `None` before folder send.
- Use mocks/stubs for Telethon calls so tests run offline.

**Acceptance criteria:**
- Tests run in CI/offline without Telegram network calls.
- At least one test fails on current callback behavior and passes after bug fix.
- Basic coverage exists for helper functions and send preconditions.
