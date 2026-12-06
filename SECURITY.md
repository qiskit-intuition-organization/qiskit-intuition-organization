# Security

Quantum Intuition is a free course used by real learners, and it runs learner code on our server.
This page is the schedule we keep for security checks and patching.

## Reporting a vulnerability

Please report it privately: open the repository's **Security** tab and choose **Report a vulnerability**.
Do not open a public issue. We reply within 3 days.

## What runs, and when

| When | Check | Run by |
|---|---|---|
| Every push and pull request | Secret scanning with push protection (blocks leaked keys) | GitHub |
| Every push and pull request | CodeQL code scanning | GitHub |
| Every push and pull request | `pip-audit` and `npm audit --audit-level=high` (the `audit` job in CI) | GitHub Actions |
| As soon as an advisory is published | Dependabot alert and security-fix pull request | GitHub |
| Daily, 06:00 IST | Review of the last 24 hours of commits and any new alerts; opens fix PRs, never merges | Claude scheduled task on the maintainer's Mac |
| Weekly, Monday 09:00 IST | Dependabot version updates, the scheduled CI and audit run, and a deeper audit of the code sandbox, sign-in and headers | Dependabot, GitHub Actions, Claude scheduled task on the maintainer's Mac |
| Every 90 days | Rotate `AUTH_JWT_SECRET`, the Turso database token and `FEEDBACK_PROXY_KEY`, then redeploy | Maintainer |

The two Claude checks run as scheduled tasks in the Claude desktop app (`qi-daily-security-check`,
`qi-weekly-security-audit`). They run while the app is open; a run missed while it is closed starts on the next launch.

## How fast we patch

| Severity | Fixed and deployed within |
|---|---|
| Critical | 24 hours |
| High | 7 days |
| Moderate | the next weekly batch |
| Low | 30 days |

Every change goes through a pull request with the full CI run. `main` is protected: a pull request is required,
the `python`, `web` and `audit` checks must pass before it can merge, force pushes and branch deletion are blocked,
and the rules apply to admins too. A person merges; automated checks never merge.

The backend installs the newest allowed Python versions from `requirements.txt` on every deploy,
so a Python security fix is applied by redeploying the backend project (after CI passes).

## Rules

- Never commit secrets. Keys live only in Vercel environment variables.
- On Vercel, learner code runs in a **Vercel Sandbox**: a separate microVM per run, created from a snapshot,
  with no network access, destroyed afterwards (`backend/core/vercel_sandbox.py`). Vercel's function runtime
  refuses the kernel filter (seccomp), so learner code must never run on the backend itself there: if the
  sandbox is unavailable, learners get a "try again" message instead. Inside the microVM the usual guarded
  worker runs (`backend/core/sandbox_guard.py`) and its kernel filter works.
- `QI_SANDBOX_SNAPSHOT` on the backend project (Production) names the snapshot. Rebuild it with
  `scripts/build_sandbox_snapshot.py` when numpy, Qiskit, Aer or matplotlib change, set the new id, redeploy.
  Snapshots never expire. Hobby limits: 10 sandboxes at once, 5,000 a month, 5 active CPU hours a month;
  at the limit creation pauses (no charge) and learners see "unavailable".
- While runs use the sandbox, each learner may run code (playground and exercise checks together) 60 times
  every 15 minutes, and callers that skip the web proxy share 100. The SDK signs in only with a Vercel OIDC
  token that verifies for this project and team; a client-sent token header is never passed on unchecked.
- After each backend deploy, run one lesson and check the backend log for
  `sandbox kernel guard: seccomp=on` (reported from inside the sandbox). `off`, or no sandbox in use, is Critical.
- Feedback and account data are never shared outside the project.
- The rate limits on the feedback form, sign-up and password reset trust the learner's address only from
  the web proxy, which proves itself with `FEEDBACK_PROXY_KEY`. Set the same random value on both Vercel projects and rotate it with the other secrets.
