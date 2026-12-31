# Lift log

Small single-user web app for logging lifts from a phone. Shows the next lift in line as the watch shows it. Mark each exercise as planned, changed (enter the real sets) or skipped, add notes, save once. Plan weights only change when you edit the plan.

- **No login of its own.** Only expose it behind something like Cloudflare Access.
- Port 8080. Data in `/data` (`fitness.db`), written as user 99:100.
- Put your plan in `/data/plan.json` before the first start (format: `sample-plan.json`). It is only read when the database is empty.
- Pushes to `main` publish `:latest`; tags like `v1.0.0` publish that version. Every build also gets `:sha-xxxxxxx`.
- Tests: `python -m unittest test_server`
