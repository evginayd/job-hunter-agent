# jobhunter

A human-in-the-loop job hunting agent for junior software roles in Türkiye.

Every morning it collects new postings, drops obvious mismatches for free, has Claude score the rest against my profile, and sends the best ones to Telegram with **👍 / 👎** buttons. It does the tedious part; I make the decisions.

> Status: **Phases 1–4** done: discover → score → notify, tailored CVs, and tracking of company replies in Gmail. It runs as an always-on background process started by Windows Task Scheduler: Telegram buttons are handled at once, the full run happens once a day after 11:00, replies are checked every 30 minutes.

## How it works

```
 Company job boards ──┐                                       ┌─> Telegram digest
 (Greenhouse, Lever,  │   de-duplicate    rule-based   Claude  │   with 👍 / 👎 buttons
  Ashby, Workable,    ├─> (company +  ──> pre-filter ─> score ─┤
  SmartRecruiters)    │    title)          (free)     (0-100)  └─> decisions saved to SQLite
 Gmail job alerts ────┘
 (LinkedIn, Kariyer.net, Indeed, Youthall...)
```

**Sources, without scraping.** LinkedIn and Kariyer.net have no public API and forbid scraping. Instead, the agent reads the job-alert emails those sites already send (Gmail API, read-only scope). Company boards are read through the ATS vendors' public JSON APIs.

**Grounded extraction.** Alert emails all look different, so a small model extracts the postings. Links in the email are replaced by markers (`[L1]`, `[L2]`...) and the model answers with marker numbers, so it can never garble or invent a URL. Postings without a resolvable link are dropped.

**Cheap by design.** A rule-based pre-filter (seniority words, role words, location; Turkish-character aware) removes ~85% of postings before any LLM call. Scoring uses Claude Haiku with structured outputs and a cached system prompt (the profile). Every call's tokens and cost are recorded; `jobhunter stats` shows the spend. A run costs fractions of a cent.

**Private by default.** The profile, database, CVs and OAuth tokens live in `data/` (gitignored). Contact details in the profile are never sent to the model.

**Descriptions, not just titles.** LinkedIn alert emails carry only a title, which hides the experience a job asks for. For jobs that pass the free title filter, the agent reads the posting's public LinkedIn page (no login, a few seconds apart, stops if LinkedIn refuses) for the description and LinkedIn's seniority label. On 18 postings first scored from the title alone, 14 turned out to ask for experience. Postings whose text can't be read reach the digest only if the title says junior. Closed postings ("no longer accepting applications" on LinkedIn, or gone from the company's board) are never scored, sent or tailored; a 👍 checks the posting again before any CV is written.

**Honest scoring.** The rubric tells the model to count only skills that appear in the profile, to cap title-only postings, and to explain each score in one or two sentences.

### After 👍: a tailored CV that can't lie

```
 👍 ─> posting text? ──no──> ask in Telegram: paste it, or go with the title
          │yes
          v
 draft (Sonnet) ─> rule checks ─> fact-check (Haiku) ─> issues? ─> one repair pass
                                                           │no
                                                           v
 one-page PDF in my own CV design ─> Telegram: PDF + cover letter + ✅ Applied / 🔁 / 👎
```

- **Traceable bullets.** Every bullet in `profile.yaml` has an id. The model must name the source bullet behind each CV bullet, and may only shorten, reorder and re-emphasise it.
- **Two layers of fact-checking.** Free rule checks first: unknown or misplaced source ids, numbers or links that aren't in the source, skills not in the profile, and terms that appear in the posting but nowhere in the profile (the most common way a tailored CV lies). Then a cheap model reads every bullet next to its source and lists unsupported claims. Anything flagged goes back for one repair pass; whatever is still flagged is shown to me before I send anything.
- **My design, one page.** The HTML template is my own CV's; headless Edge prints it, and the least relevant bullets are dropped until it fits one A4 page.
- **Cost guard.** A tailored CV costs a few cents; `tailoring.max_per_day` caps it. Applying stays manual.

### After applying: replies tracked from the inbox

The same read-only Gmail connection watches for company replies: confirmation, "application viewed", test or case study, interview invitation, offer, rejection, a request for documents, or a recruiter writing first.

- **Only hiring mail leaves the machine.** A local check (company names I applied to, plus words like *başvuru*, *mülakat*, *interview*, *assessment*) decides which emails the model sees; the rest of the inbox is never sent anywhere. On my inbox, 31 of 98 emails over two weeks passed it, and reading them cost $0.01.
- **Matched to the right application.** The model gets my numbered list of applications and answers with an entry number, so it can't invent a match; then title + company, then the only application at that company. Applications made elsewhere (e.g. LinkedIn Easy Apply) are added from their confirmation email.
- **Status only moves forward.** applied → assessment → interview → offer, or rejected; a late "application received" can't undo an interview.
- **Telegram.** Tests, interviews and offers come one by one with what to do and by when, plus a button that opens the email. Confirmations are batched. `/basvurular` lists every application by stage and flags ones with no reply for 14 days.
- **Never replies for me.** Gmail access stays `gmail.readonly`.

## Quick start

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"      # macOS/Linux: .venv/bin/python
cp .env.example .env                                  # add ANTHROPIC_API_KEY, Telegram token
cp examples/profile.example.yaml data/profile.yaml    # then fill in your own profile

python -m jobhunter run              # collect, filter, score, send digest
python -m jobhunter list -d          # scored jobs with summaries and links
python -m jobhunter stats            # counts per status and API cost
python -m pytest                     # tests (no network, no API key needed)
```

Setup for Gmail, Telegram and the daily schedule: [docs/KURULUM.md](docs/KURULUM.md) (Turkish).

## Commands

| Command | What it does |
|---|---|
| `run [--skip-gmail] [--skip-ats] [--no-notify]` | The daily pipeline |
| `bot` | Long-running Telegram listener: buttons, pasted postings, CV tailoring (otherwise handled at the next `run`) |
| `tailor <job_id> [--send]` | Tailored CV + cover letter for one job now (files in `data/applications/`) |
| `track [--send]` | Check Gmail now for replies about applications (`run` and `bot` also do it) |
| `applications` | Applications by stage (same as `/basvurular` in Telegram) |
| `gmail-auth` | One-time Gmail OAuth (read-only) |
| `telegram-setup` | Prints your Telegram chat id |
| `probe <slug>...` | Finds which public job board a company uses |
| `list [--min-score N] [-d]` | Scored jobs |
| `stats` | Status counts and LLM spend |

## Configuration

- `config/settings.yaml`: pre-filter words, locations, models, digest threshold, Gmail queries for alerts and reply tracking
- `config/companies.yaml`: company boards to check (verified Istanbul tech companies to start)
- `data/profile.yaml`: the master profile, the only facts the agent may use about you

## Project layout

```
src/jobhunter/
  sources/ats.py           public ATS APIs (parse functions are pure and tested)
  sources/gmail_alerts.py  Gmail alerts + link-marker extraction
  filters.py               rule-based pre-filter
  scoring.py               scoring rubric and prompt
  tailoring.py             tailored CV + cover letter, rule and LLM fact-checks, repair pass
  render.py                CV HTML template and one-page PDF via headless Edge/Chrome
  applications.py          the 👍 flow: ask for the posting, tailor, deliver, record ✅
  tracking.py              company replies in Gmail -> application status + Telegram
  llm.py                   Claude structured outputs + cost tracking
  telegram.py              digest and decision buttons
  pipeline.py              the daily run
  db.py                    SQLite storage
```

## Roadmap

- [x] Phase 1: profile, collection (ATS + email alerts), pre-filter, scoring, Telegram digest
- [x] Phase 2: tailored CV and cover letter per 👍 job, with a check that no new facts were added
- [x] Phase 3: track replies in Gmail (rejection / interview / assessment) and update statuses
- [x] Phase 4: daily unattended run on my own PC (Task Scheduler); a VPS turned out unnecessary
- [ ] Weekly report
- [ ] Evals: score agreement with my 👍/👎 decisions; hallucination rate of tailored CVs
