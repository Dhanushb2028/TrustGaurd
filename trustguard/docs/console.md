# Analyst Console

The console is the web app analysts, senior analysts, admins and auditors use every day.
It is a React + TypeScript + Tailwind single-page app (`web/console/`) served by the
Console API (`services/console/app.py`, FastAPI) on port 8080.

## Running it

```
make init                       # once: .env with a local KMS key
docker compose up --build       # everything, including demo data; console on http://localhost:8080
```

Without Docker (Postgres 16, Redis 7, Python 3.12+ and Node 20+ installed locally):

```
eval "$(scripts/local_services.sh start)"
make demo                        # data, rules, observe-mode trial, live replay for both demo institutions
make console-ui                  # build the web app
make console                     # http://127.0.0.1:8080
```

For UI development with hot reload run `make console` and `make console-dev` (port 5173,
which proxies `/api` to 8080).

## Demo sign-in

Both institutions are fictional and every transaction is synthetic. The sign-in page fills
in these accounts with one click; the password for all of them is `1234`.

| Institution | Plan, level | State after `make demo` |
|---|---|---|
| First State Community Credit Union (DEMO) | Starter, Level 1 Assist | AI-proposed starting rule set **pending approval**; nothing live |
| Brandywine Valley FCU (DEMO) | Growth, Level 2 Act with oversight | Rules approved, a 56-day observe-mode trial, a live week replayed with alerts, holds and member messages |

| Account | Role | Can |
|---|---|---|
| `analyst@<slug>.demo` | analyst | work cases, review autonomous actions, propose rules |
| `senior@<slug>.demo` | senior_analyst | everything an analyst can, plus approve, reject, edit, shadow, roll back and retire rules |
| `admin@<slug>.demo` | admin | everything, plus users, autonomy level, settings, API keys |
| `auditor@<slug>.demo` | auditor | read everything, including the audit log; change nothing |

`<slug>` is `firststateccu` or `brandywinevalleyfcu`.

## Screens

| Screen | What it shows | Actions |
|---|---|---|
| Alert queue | Open cases, urgent first then by SLA, with severity, amount, member, one-line reason, status, score, age and a live SLA timer. Related alerts for a member are grouped into one case | Filter by status, severity, text; sort; `j`/`k` and `Enter` |
| Case detail | Transaction, score and band; every fired rule with the actual signal values next to the member's normal; the second opinion; the transactions grouped into the case; 90-day behaviour chart; map of recent locations; device history; account changes; member message; hold and SMS thread; case history; all 62 features as scored | Mark fraud `F`, Mark legit `L`, Contact member `C`, Release hold `R`, Escalate `E`, `Esc` back. Demo tenants: a member simulator to reply YES or NO |
| Rule approvals | Pending, shadow, approved and rejected proposals. Current vs proposed rule side by side, the AI's rationale, measured backtest (rule and whole rule set, before and after) next to the generator's own estimate, sample transactions it would have caught or wrongly flagged, linter findings, generation runs with the generator and how long each took | Approve, Reject (reason required, fed back to the next generation), Edit then approve (re-linted and backtested first), Send to shadow mode, Promote from shadow, Run rule review now |
| Second-opinion model | The institution's own TrustGuard Sentinel versions: the live champion, candidates waiting for approval, held-out results with challenger and champion side by side, calibration, training window, SHA-256 of each stored model | Train a challenger, Approve (makes it live within a second), Reject (reason required), Roll back to an earlier version, Turn off (rules decide alone) |
| Rule library | Every rule with status, live version, weekly fired / confirmed / cleared counts, shadow statistics and full version history with who approved each version | Roll back to any earlier approved version, retire (reason required) |
| Autonomous actions | Every hold, message, release, card block and escalation TrustGuard did on its own, with its reasoning and outcome | Mark correct or incorrect (feeds graduation) |
| Performance | Fraud caught, dollars caught, recall, precision (conservative), false positive rate, alert volume, analyst hours saved (with its assumption), median time to decision, second-opinion agreement, open and overdue cases, daily chart, independence curve, PSI drift per signal, graduation readiness | Choose window |
| Trial ROI | TrustGuard vs the institution's current alert rules over the trial: alerts, fraud caught, recall, precision, dollars, overlap, projected annual value vs subscription | Export PDF |
| Tenant admin | Plan and limits, autonomy level with plan cap and graduation evidence, score bands, hold confidence, QC sample, outreach channel and reply window, card block on NO, SLAs, learning trigger, notifications, retention, the baseline used for ROI, users and roles, API keys, data connections, the decision policy table | Change level (reason required), save settings, add users, change roles, deactivate, issue and revoke API keys |
| Data import *(admin only)* | Upload a Kaggle fraud dataset (Sparkov or PaySim) to create a fully loaded sandbox institution with pre-computed features, pending rules and a pending Sentinel candidate. See [docs/import.md](import.md) for the full format reference and column mappings. | Upload CSV or zip, configure sandbox name and size, start background job, watch live progress, sign in to the new sandbox when complete |
| Audit log | The hash-chained log for this institution | Filter, page, verify the chain |

## How a demo runs (about 10 minutes)

1. **Onboarding.** Sign in to First State as the senior analyst. Rule approvals shows the
   starting rule set the generator proposed from 6 months of history, each rule with its
   rationale and held-out backtest. Nothing is live: the alert queue is empty.
2. **Analyst approval.** Approve two or three rules, send one to shadow mode, reject one with a
   reason, edit one (change a threshold, check and backtest it, approve). The rule library
   shows each approval with your name. Try signing in as the analyst: the approve buttons are
   gone, and the API refuses with 403 even if called directly.
3. **Live detection.** In a terminal: `make api` and `make replay TENANT=first-state-ccu SPEED=3600`.
   Alerts appear in the queue within seconds of approval (hot reload, no restart). Open one:
   the fired rules, the values against the member's normal, the second opinion, the map.
4. **Member outreach.** Switch to Brandywine (Level 2). Open a case "Waiting on member": the
   SMS asks "Did you make a $X purchase at M on D? Reply YES or NO." with no link. Use the
   member simulator to reply YES: the hold releases and the case closes. A NO declines every
   held transaction in the case, blocks the card and escalates.
5. **Learning update.** Mark a few cases fraud or legit. After the configured number of new
   labels (Tenant admin, default 25) or with Run rule review now, a rule review proposes diffs:
   new rules for fraud the live rules miss, tighter thresholds, retirements of rules that are
   no better than chance, each with before and after metrics. They wait for approval like
   everything else.
6. **Autonomy graduation.** Performance and Tenant admin show the measured evidence against the
   targets (reviewed decisions, analyst agreement, precision). An admin changes the level, with
   a reason; the plan caps it (a Starter tenant cannot pick Level 2, in the UI, the API or the
   database). If measured precision falls, a background monitor steps the level down and
   notifies admins.
7. **ROI.** Trial ROI compares TrustGuard with the current alert rules over the observe-mode
   trial. Export the PDF.
8. **Audit.** Sign in as the auditor, open Audit log, Verify chain.

## Design decisions

* **One case per member burst.** A card-testing burst can produce a dozen suspicious charges in
  minutes. They join one case; the member gets one message; a NO declines all of them; a YES
  releases only the transaction it asked about and returns the rest to an analyst.
* **Conservative precision.** An alert counts as correct only once its fraud is confirmed.
  Unconfirmed alerts count against precision and toward the false positive rate, so the
  dashboard never flatters the model. "Precision among resolved alerts" is shown beside it.
* **No member PII in the browser beyond the institution's own identifiers.** Card and account
  numbers are tokens; the console shows member ids, device ids and IP addresses, which the
  institution already holds.
* **Session tokens** are HMAC-signed, short-lived (10 hours), kept in sessionStorage, and the
  role is re-read from the database on every request, so a demotion or deactivation applies at
  once. Production deployments put the console behind the institution's identity provider
  (SAML or OIDC with MFA); that handshake is not built yet.
