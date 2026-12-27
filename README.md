<picture><source media="(max-width: 767px)" srcset="assets/banner-mobile.svg"><img src="assets/banner.svg" alt="Tailorbird: one tailored, fit-scored resume per job" width="100%"></picture>

**[Live site](https://flockara.com/tailorbird/)** | [How a run works](#how-a-run-works) | [Engineering notes](#engineering-notes) | [Run it](#run-it)

Paste job descriptions, and Tailorbird tailors your resume to each one, scores the fit and emails you the PDFs. A dashboard tracks every application and what it cost.

It runs in production on a server I host myself: **850+ tailored resumes** across 150+ runs for 11 accounts, at **under 8 cents each**.

[![Tailorbird landing page](assets/landing.png)](https://flockara.com/tailorbird/)

## How a run works

<picture><source media="(max-width: 767px)" srcset="assets/flow-mobile.svg"><img src="assets/flow.svg" alt="Job descriptions are checked for repeats, matched by Claude Haiku, stopped if the fit is weak, tailored by Claude, checked by code for invented facts, then sent as PDF and email" width="100%"></picture>

The web app only queues work. A separate Redis worker does the long, paid part.

## Engineering notes

- **Checked against the original.** Code compares each result with the master resume. An audit of 300+ resumes and 1,500+ experience entries found no made-up employers, titles, dates or certifications. It covered those four fields, not every sentence.
- **Spend goes where it helps.** Cost tests showed that stretch matches, not long resumes, drive token cost. Weak fits now stop before the expensive step.
- **A paid run happens once.** Double submits, worker restarts and timeouts don't bill the same batch twice. [Read how](docs/pipeline.md).
- **Paid work is kept.** A response that can't be parsed is saved to a file and can be recovered.
- **Costs are visible.** Every run lands in a ledger, marked as estimated or actual.

| Area | Details |
|---|---|
| Execution and concurrency | [docs/pipeline.md](docs/pipeline.md) |
| Cost and model choices | [docs/costs.md](docs/costs.md) |
| Fit scoring shared with the Job Portal | [docs/fit-intelligence.md](docs/fit-intelligence.md) |
| Accounts and security | [docs/accounts-auth.md](docs/accounts-auth.md), [docs/identity.md](docs/identity.md) |
| Chrome extension for application forms | [docs/browser-assist.md](docs/browser-assist.md) |

## Stack

Python, FastAPI, HTMX, Alpine.js, SQLite, Redis with arq, WeasyPrint and the Claude API. There is no frontend build step.

## Run it

You need Python 3.12, Redis and an Anthropic API key.

```bash
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
cp .env.example .env        # add your API key and mail settings
./manage.sh start           # web app and worker
./venv/bin/python -m unittest discover -s tests -t .
```

## About this repository

This is a public copy of a private repository, published as snapshots with personal data removed. That is why the commit history is short. Built with Claude Code as an implementation partner. I own the requirements, architecture, evaluation and releases.

---

Built by [Soma Sundar Mamilla](https://somasundar.dev) | [LinkedIn](https://www.linkedin.com/in/soma-mamilla) | [More projects](https://github.com/Sundar6264-ux)
