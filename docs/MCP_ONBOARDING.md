# DocMap Intelligence — Claude setup guide

**For:** DocMap team (no coding experience needed)  
**Scope:** TikTok marketing (primary), Instagram, carousel creation, plus lighter clinic / doctor / patient-demand lookups  
**Last updated:** 2026-07-23  
**Need help?** Ask Jack or whoever manages team passwords.

> **Note:** TikTok is the richest dataset today (~98 @docmap videos). Instagram tools exist but the synced library is still thin. Clinic and doctor tools are available for lookup/drafts — they do **not** send emails or post content automatically.

---

## What is this?

This connects **Claude Desktop** to **DocMap’s internal data** — the same numbers and notes we use for marketing, clinic research, and doctor outreach.

Once set up, you can **chat with Claude** and ask things like:

- “Which TikTok videos performed best last month?”
- “What are people asking in the comments on our top posts?”
- “We used two different hooks on the same video — which one won?”
- “What should we film next about endometriosis?”
- “Log that we’re reposting surgical-photos with the direct CTA — check it in a week.”
- “Which decisions are due for review?”
- “How are our Instagram Reels doing vs carousels?”
- “Create a classic-blue carousel on [topic] for Adobe Express.”
- “What do we know about [clinic] before my call?”
- “Has Dr [name] been contacted yet?”

Claude looks up **real DocMap data** and should include **links or titles** — not guess from the internet.

Think of it as giving Claude a **pass to our intelligence library**, plus shared memory of **learnings** and **commitments** (especially for TikTok).

---

## What’s in the library?

| Data | What you get |
|------|----------------|
| **~98 TikTok videos** (@docmap) | Views, likes, saves, shares, engagement |
| **Transcripts** | What was said in each TikTok |
| **Hooks** | Spoken line, caption opening, and on-screen text (where captured) |
| **Video components** | Structured labels: hook *type*, funnel stage (TOFU/MOFU/BOFU), CTA, topic, speaker |
| **Comments** | What viewers asked — cost, NHS, specialists, symptoms, etc. |
| **A/B tests** | Same video posted with different hooks — which performed better |
| **Insights** | Approved takeaways from analysis (“what we observed”) |
| **Decision log** | Commitments for next actions + later outcome checks (TikTok) |
| **Playbooks / constitution** | Standing strategy rules (changed rarely, with human approval) |
| **Deeper TikTok metrics** | Early velocity, Studio watch/finish/retention (when captured), account-day rollups |
| **Instagram** | Strategy brief, cohort rankings, post detail — format-first (Reels / carousels / static). Library still growing |
| **Carousel maker** | Filled PPTX from DocMap templates → import into Adobe Express |
| **Clinic / doctors / demand** | Clinic briefings, practitioner search & outreach status, patient-demand tags, appointment slots, weekly ops briefing |

Data refreshes automatically where pipelines are wired: **comments daily**, fuller TikTok update **weekly**. Brand-new posts may take a few days to show up. Instagram depends on the Instagram sync job having run.

---

## How Claude’s memory layers work

These are **not** the same thing. Use the right one (mainly TikTok today):

| Layer | Answers… | Example |
|-------|----------|---------|
| **A/B learning** | In *this* hook pair, who won? | “Direct CTA beat Q&A open on surgical-photos.” |
| **Insight** | What did we *observe* / learn? | “Imperative surgical CTAs outperform soft interview opens.” |
| **Decision** | What will we *do next*, and how will we judge it? | “Repost surgical-photos with imperative CTA. Success = saves/1k in top quartile within 7 days.” |
| **Constitution** | What do we *always* believe? | Standing rule in the playbook (rare; human must approve) |

**Rule of thumb:** Insights and A/B = past. Decisions = future commitment + later check. Constitution = only after something keeps proving true.

When you agree on a next action in chat, say so clearly (e.g. “Log that decision”) so Claude writes it to the decision log — not only into an insight.

---

## Creator research, monitoring, and scripts

Use the registered MCP tools to discover what this connection exposes. Their definitions are the source of truth for tool inputs. This guide tells you where to start. For the maintained workflow instructions, see the [content workflow index](https://github.com/jackye426/IntelligenceOS/blob/a66f13f547c79b4f35d87c8545c7c3cbc2cc1d03/mcp-server/content/README.md).

| What you’re doing | Where to start |
| --- | --- |
| Review Simon’s posts or draft a script | Load `get_content_workflow_tool` with the Simon profile and `analysis`, `monitoring`, or `script-writing`. Use `endobowelsurgeon` for his account-scoped TikTok evidence. Keep Simon’s results separate from DocMap reposts and label any account analytics obtained separately. |
| Study a TikTok reference creator | Check the creator profile or peer library. Read the library brief and era summary, page through the lean manifest, then pull evidence for selected post IDs. Keep captions, timed speech, opening OCR, and derived labels separate. Use the on-demand comments tool only when the question needs it and the account is supported. |
| Work on Justin’s content | Load the Justin workflow profile and start from `get_justin_research_overview_tool`. Use Justin’s archive and saved briefs, not the medical peer-library route. |
| Review DocMap’s own posts | Use the DocMap TikTok or Instagram tools. Don’t substitute counts from Simon or public peers for DocMap analytics. |

**Existing backfill path:** Check `get_creator_profile_tool`, `get_deep_job_tool`, and the peer library if one exists. `request_deep_dive_tool` previews an ingestion request for a handle that has already passed profiling. Confirming it writes to the queue; it does not register a new URL or enroll the account in ongoing monitoring. Use the existing intake process for an unknown handle. The latest-80 metrics fetch is separate from content enrichment and doesn’t guarantee transcripts. Public collection for the monitored surgeon accounts uses an explicit account list.

**Read before writing:** Catalogue reads, evidence batches, workflow instructions, and job status don’t change the research records. Confirming creator review, a deep-dive request, or a peer-brief save does. Once data is available, verify that the account and post IDs match and cite the metric capture dates. Report missing evidence rather than filling it in; opening-frame OCR doesn’t establish mid-video editing. Monitoring collects observations, while the review workflow proposes changes to guidance. Script drafting doesn’t publish a post.

**Proposed, not available:** Pass one approved public TikTok profile URL to an onboarding tool. Backend code resolves the account, reuses an existing job, backfills up to 80 unique recent posts, reports coverage and gaps, and enrolls the account once its baseline is readable. Monitoring then picks up new posts without repeating the initial backfill. The cap applies to new onboarding, not to existing archives.

---

## What can you ask Claude to do?

### TikTok — performance & rankings

| You can ask… | Claude can show… |
|--------------|------------------|
| “Top 10 videos by views” | Ranked list with stats |
| “Best posts by saves” or “engagement” | Same, sorted different ways |
| “How did we do since [date]?” | Recent batch with strong vs weak posts |
| “Compare our best and worst endometriosis videos” | Side-by-side stats and hooks |

### TikTok — deep dive on one video

| You can ask… | Claude can show… |
|--------------|------------------|
| “Break down this video: [paste link or ID]” | Full transcript, caption, hooks, comment themes, and component labels when available |
| “What hook did we use on video [ID]?” | Spoken, caption, and on-screen hook text |
| “What did people ask in the comments?” | Common questions and themes |
| “Show Studio watch time / finish rate for this video” | Studio insight metrics when captured |

### TikTok — video components (hook type, funnel, CTA)

These are **labels extracted offline** (not invented in chat). Ask Claude to use them when comparing *styles* of hooks or funnel stages.

| You can ask… | Claude can show… |
|--------------|------------------|
| “What hook *type* is this video — myth correction, warning, direct question…?” | Structured `hook.type` (not just the spoken line) |
| “Which of our videos are MOFU / TOFU / BOFU?” | List filtered by funnel stage |
| “Do myth-correction hooks get more saves than warnings?” | Aggregate by hook type vs metrics (hooks first) |
| “Which videos have a clear CTA?” | Filter by CTA present |

**Note:** Funnel labels guide *which metric to care about* (TOFU → views; MOFU → saves/comments). Do not treat BOFU as “won” on views alone — bookings/clicks aren’t in the library yet.

### Comments & audience questions

| You can ask… | Claude can show… |
|--------------|------------------|
| “What do viewers ask most on our TikToks?” | Themes across comments (cost, waiting lists, etc.) |
| “What questions came up on our top-performing posts?” | Comment analysis tied to performance |

### Hooks & A/B tests

| You can ask… | Claude can show… |
|--------------|------------------|
| “Did we test two hooks on the same content?” | A/B pairs and which version won |
| “Which hook style wins most often?” | Patterns from A/B history |
| “This video underperformed — suggest a better hook” | Ideas based on top performers (you approve before filming) |
| “Save what we learned from this A/B test” | Stores an approved note for next time (only after you confirm) |

### Strategy & planning (TikTok)

| You can ask… | Claude can show… |
|--------------|------------------|
| “Give me a TikTok briefing on [topic]” | Stats + comments + playbook notes in one answer |
| “Suggest 5 new angles for pre-surgery content” | Ideas grounded in what’s already working |
| “What should we film next week?” | Recommendations from performance + comment gaps |

### Decisions (commit → check later)

| You can ask… | Claude should… |
|--------------|----------------|
| “Log that we’re reposting [video] with [hook] — success = [metric] in 7 days” | Save a **decision** (not only an insight) |
| “What decisions are due?” | List open items past their review date |
| “Did last week’s repost work?” | Pull live metrics, propose a verdict, wait for you to confirm |
| “Cancel that — we’re not filming it” | Mark the decision cancelled with a reason |

**Good decision (say this kind of thing):**  
*“Repost surgical-photos with the imperative CTA (‘always ask for photos’). Success = saves per 1k views in the top quartile of the last 30 days within 7 days.”*

**Too vague (don’t leave it like this):**  
*“Maybe try better hooks on surgery content sometime.”*

### Playbook / constitution (rare)

| You can ask… | Claude should… |
|--------------|----------------|
| “Propose adding this rule to the playbook…” | Queue an amendment for review |
| “Show pending constitution amendments” | List the Gate 2 queue |
| “Approve / reject amendment [id]” | Apply or reject **only after you confirm** |

Constitution changes are rare. Claude never auto-writes the playbook.

### Instagram

Instagram is **format-first**: compare Reels, carousels, and static posts separately unless you ask for an overall view.

| You can ask… | Claude can show… |
|--------------|------------------|
| “Give me the Instagram strategy brief” | Format rules, reference posts, metric freshness |
| “Top Instagram posts since [date] by intent / engagement” | Cohort rankings (check for a staleness warning if empty) |
| “Compare Reels vs carousels” | Per-format top posts |
| “Break down this Instagram post: [ID or link]” | Caption, format, metrics, components |

**Caveat:** Owned metrics (reach, saves, profile visits, follows, link taps) may be missing unless enriched. If they’re missing, Claude should say so — not pretend they were zero. If Claude says Instagram isn’t synced yet, ask Jack to check the Instagram pipeline.

### Instagram carousels (create for Express)

| You can ask… | Claude can show… |
|--------------|------------------|
| “What carousel templates do we have?” | classic_blue, photo_center_hook, photo_body_left / right, minimal_white |
| “Create a carousel on [topic] using classic_blue” | Slide copy + filled PPTX (download / import into Adobe Express) |
| “Fill this template with my copy…” | PPTX from copy you already wrote |

Text is auto-sized to fit slide zones. If Claude warns about overflow, shorten the copy and regenerate. Final design polish still happens in **Adobe Express**.

### Clinic, doctors & ops (lighter use)

| You can ask… | Claude can show… |
|--------------|------------------|
| “Brief me on clinic [name / id]” | Approved research notes and contacts |
| “Search for Dr [name]” / “Has [doctor] been contacted?” | Practitioner match + outreach status |
| “Draft an outreach email to [doctor] — wait for my confirm” | **Gmail draft only** (never sends until you confirm the draft step) |
| “What are patients asking about lately?” | Demand themes from **tagged metadata** (not raw chat transcripts) |
| “Any open appointment slots for [name]?” | Visible upcoming slots |
| “Give me the weekly ops briefing” | Cross-source weekly summary |

**Best first question to try (marketing):**  
*“Give me a TikTok content briefing on endometriosis — what’s working and what people ask in comments.”*

---

## Weekly TikTok review (suggested routine)

Use this in your Monday content meeting or solo review:

1. **Strategy brief** — constitution, approved learnings, open decisions  
2. **Due decisions first** — close anything due before planning new posts (Claude proposes a verdict from metrics; **you** confirm)  
3. **Cohort since last Monday** — check for a staleness warning if results look empty  
4. **Underperformers** — discuss why a post flopped → draft insight → you say **approve**  
5. **A/B / variant groups** — hook packaging comparisons; save A/B learnings when the pair takeaway is clear  
6. **Commit next actions** — when the team agrees what to film/repost, ask Claude to **log the decision** with success criteria  
7. **Hook suggestions** — only after the brief; you approve hooks before filming  
8. **Rare:** promote a stable learning into the playbook (Claude queues; **you** approve)

**Instagram (when the library is populated):** start with the Instagram strategy brief → cohort / rankings by format → inspect individual posts → keep creative suggestions as drafts unless you commit.

**Important:** If a date filter returns nothing, check for a staleness warning — the library may be behind the live channel, not that posting stopped.

Claude pulls live data each time — you don’t need to export spreadsheets first.

---

## What this cannot do (yet)

- **Post or edit** TikTok / Instagram content from Claude  
- **Send** outreach emails — drafts only, after you confirm  
- **Guarantee viral hits** — it shows what worked before, not predictions  
- **Treat Instagram like a full twin of TikTok** — IG sync is thinner; owned metrics may be sparse  
- **Raw patient chat transcripts** — demand tool is metadata/tags only  
- **Claim BOFU / CTA “conversion wins”** from views alone — bookings/clicks aren’t wired yet  

If Claude says it has no data, the post may be too new or the sync may still be updating — try again later or ask Jack.

---

## What you need before starting

- [ ] **Claude Desktop** — [claude.ai/download](https://claude.ai/download)
- [ ] **Access code** — from team password manager (ask Jack)
- [ ] **Node.js** — free install from [nodejs.org](https://nodejs.org) (pick **LTS**, restart PC after)
- [ ] **~10 minutes**

---

## Setup (step by step)

### Step 1 — Install Node.js (one time)

1. Go to [nodejs.org](https://nodejs.org) → download **LTS**
2. Run installer → accept defaults
3. **Restart your computer**

---

### Step 2 — Open Claude’s settings file

**Windows:** Press **Windows + R** → type `%APPDATA%\Claude` → Enter → open **`claude_desktop_config.json`** in Notepad

**Mac:** Finder → **Cmd + Shift + G** → paste `~/Library/Application Support/Claude` → open **`claude_desktop_config.json`**

If the file doesn’t exist, create a new file with that exact name.

---

### Step 3 — Paste these settings

**If the file is empty**, paste everything below.  
**If it already has other connectors**, ask Jack to help merge — don’t delete existing entries.

**Only edit one line:** replace `PASTE_YOUR_ACCESS_CODE_HERE` with the code from the password manager.

The finished line should look like: `"DOCMAP_MCP_AUTH": "Bearer your-long-code-here"`  
(Keep **`Bearer`** and the space before the code.)

```
{
  "mcpServers": {
    "docmap-intelligence": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote@latest",
        "https://mcp.docmap.co.uk/mcp",
        "--transport",
        "http-only",
        "--header",
        "Authorization:${DOCMAP_MCP_AUTH}"
      ],
      "env": {
        "DOCMAP_MCP_AUTH": "Bearer PASTE_YOUR_ACCESS_CODE_HERE"
      }
    }
  }
}
```

Save and close. **Never share the access code in Slack or email.**

---

### Step 4 — Restart Claude

1. **Quit** Claude fully (system tray → Exit)
2. Wait 5 seconds
3. Reopen Claude

First launch may take **10–20 seconds** while a small helper downloads — that’s normal.

---

### Step 5 — Check it worked

- Look for the **hammer 🔨 / tools** icon below the chat box
- Click it → **docmap-intelligence** should appear

**Test message (either works):**

> What can you help with?

or

> Use DocMap data: show me the top 5 TikTok posts by views and summarise each hook.

Claude should either list what it can do (short menu) or return real @docmap stats and links — not a generic answer. You do **not** need to read a long guide first.

---

## Example questions (copy & paste)

**Start here (no homework)**
- “What can you help with?”
- “Give me the short menu of what DocMap can do.”

**TikTok — quick checks**
- “Top 10 TikTok posts by saves per 1k views.”
- “Best performing endometriosis videos — hooks and view counts.”
- “TikTok posts since 1 April 2026, ranked by engagement.”

**Comments & ideas**
- “What do people ask in comments on our highest-reach videos?”
- “Suggest 5 new TikTok topics based on comment questions we haven’t answered.”

**Hooks & experiments**
- “List all hook A/B tests and which version won.”
- “Video [ID] flopped — suggest a hook repackage using our top performers.”

**Meeting prep**
- “Give me a TikTok content briefing for our weekly marketing sync.”
- “Summarise what’s working vs underperforming this month on TikTok.”

**Decisions**
- “Log this decision: [action] — success = [metric] by [date].”
- “List open decisions due for review.”
- “For decision [id], pull metrics and propose a verdict — wait for my confirm.”

**Instagram & carousels**
- “Give me the Instagram strategy brief and top posts by format.”
- “Create a classic_blue carousel on pelvic pain red flags for Adobe Express.”

**Clinic / doctors**
- “Search practitioners named [name] and summarise specialty and outreach status.”
- “Brief me on clinic [name] before my call.”

---

## Tips for better answers

1. **Ask for links** — “include TikTok / Instagram URLs for each post.”
2. **Be specific on dates** — “since March 2026” beats “recently.”
3. **One post at a time** — paste the link or ID for a full breakdown.
4. **If answers sound generic**, say: “Use DocMap data — don’t guess.”
5. **Hook / carousel suggestions** — treat as drafts; your judgment before filming or publishing.
6. **Commit decisions out loud** — when you agree what to film/repost, say “log that decision” with a success measure so next week’s chat can check the outcome.
7. **Don’t confuse layers** — “what we learned” → insight/A/B; “what we’ll do next” → decision.
8. **Publish dates** — if a date looks wrong, ask Claude to re-check `posted_at` from DocMap. It must not guess from the video ID.
9. **Instagram** — ask by format (Reels vs carousel vs static) unless you want an overall view.

---

## Important rules

**Do**
- Keep the access code in the password manager only
- Use for internal DocMap planning and research
- Save A/B learnings only after the team agrees on the takeaway
- Log decisions when you commit to a next action (with a clear success measure)
- Confirm decision outcomes and constitution changes yourself — Claude proposes; you say yes/no
- Confirm before any Gmail draft is created

**Don’t**
- Share the access code publicly
- Assume Claude knows live social stats without checking DocMap data
- Film a new hook suggestion without team sign-off
- Put “what we’ll do next” only into an insight — that belongs in the decision log
- Expect Claude to send emails or publish posts

---

## Something not working?

| Problem | Try this |
|---------|----------|
| “MCP server could not be loaded” | Settings must use the full block above (`npx` + `mcp-remote`), not just a website URL. Ask Jack for a fresh copy. |
| No tools / hammer icon | Quit Claude fully, check Node.js installed, wait 20 sec on reopen. |
| Generic answers, no stats | Say: “Query DocMap intelligence.” |
| Empty / no videos | Data may be updating — retry later or ask Jack. |
| Instagram empty / “not synced” | Instagram pipeline may need a run — ask Jack. |
| “Unauthorized” | Access code wrong or missing `Bearer ` before the code. |

**IT / technical help:** [`mcp_team_setup.md`](mcp_team_setup.md)

---

## FAQ

**Do I need to code?**  
No.

**Is it only TikTok?**  
No — TikTok is the main, richest set. Instagram, carousels, clinic, and doctor tools are also connected. Depth varies by source.

**What’s the difference between an insight and a decision?**  
Insight = what we learned from past posts. Decision = what we will do next and how we’ll judge it later. A/B learning = who won in a specific hook pair.

**How fresh is the data?**  
TikTok comments: daily. Fuller TikTok refresh: weekly. Instagram: when the IG sync has run. Brand-new posts can lag a few days.

**Phone?**  
Computer + Claude Desktop only.

**Cost?**  
Normal Claude account; DocMap hosts the connector.

---

## Quick reference

| | |
|---|---|
| **What it covers** | TikTok (~98 videos) + Instagram + carousels + clinic/doctor lookups |
| **Connector name** | docmap-intelligence |
| **Access code** | Team password manager |
| **Settings file (Windows)** | `%APPDATA%\Claude\claude_desktop_config.json` |
| **Test question** | “Top 5 TikTok posts by views with hooks.” |

---

## More prompts (optional)

Extra examples across TikTok, Instagram, clinics, and doctors: [`mcp_prompt_guide.md`](mcp_prompt_guide.md)
