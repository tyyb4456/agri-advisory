# Agri Advisor AI: project instructions

## Every change ships with tests

This project started with no tests, so coverage is built up one change at a time.

- Every bug fix, feature or behaviour change must add or update tests in the same step.
- For a bug fix, write the test first and confirm it fails on the old code, then fix the code and confirm it passes.
- Run the full suite before calling a step done, and report the real result.
- Tests must never call real services (Gemini, WhatsApp, the weather API) or the real database and Redis. Use fakes.

Run the tests from the project root:

```
uv run pytest
```

## Working through the audit

Issues are listed in `PROJECT_AUDIT_REPORT.md` and fixed one at a time. For each one, present a plan and wait for the user's approval before changing code.
