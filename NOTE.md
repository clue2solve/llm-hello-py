# Why no e2e.sh

`pg-hello-py` ships an `e2e.sh` because a disposable Postgres instance is
cheap and safe to script against (e.g. `docker run postgres`).

This demo (`llm-hello-py`) is deliberately **manual-only**: exercising it
for real requires a live Daari LLM Gateway deployment and a real API key.
We don't want a demo script depending on gateway infrastructure being
provisioned (and burning real LLM tokens) as part of routine testing.

Follow the manual walkthrough in [`README.md`](./README.md) instead. If a
scripted e2e path becomes valuable later (e.g. against a stable shared
dev gateway), it should live in its own follow-up rather than be bolted
on here.
