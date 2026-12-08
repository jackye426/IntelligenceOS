---
name: creator-analysis
description: Study a creator's portfolio, test explanations for performance, and record evidence for future scripts and ongoing research updates.
---

# Creator analysis

Build a creator-specific explanation of the audience promise, recurring
formats and execution choices, supported by inspectable source evidence.
Record findings in a form another agent can use to write a timed script.

When loaded as an installed skill, first call
`get_content_workflow_tool(workflow="analysis", project=...)` for the
published instructions and relevant project profile. The latest explicit
user instructions determine the scope.

## Establish the study

Identify the creator's exact platform and account, the target project and the
requested topics. Read an existing saved study before extending it.
Record the requested study period, archive coverage, source freshness and
the evidence types actually available.
For new model-backed API calls where model selection is under your control,
use DeepSeek by default and honor the user's explicit model choices.
Explain a capability limitation before proposing another model.

For Justin, begin with `get_justin_research_overview_tool`. Page through
`search_justin_videos_tool(scope="all", order="recent")` for the broad
catalog, then select archived examples and read complete transcripts through
`get_justin_video_tool`. Follow each tool's pagination.

For registered medical peers, read `get_peer_transfer_brief_tool`, then
the library brief, era summary, corpus manifest and selected content batches.
Check the brief's isolation audit before using account aggregates.
Use the tools scoped to the selected account.

For a fresh creator, establish ingestion and accessible evidence before
making portfolio-wide claims. Use available discovery and collection tools
within the user's scope. Record the accessible history and collection gaps.
An extensive catalog can guide sampling even where only selected media is
archived.

## Understand the creator

Investigate the following questions using the portfolio.

- Who appears to watch, and what recurring experience or benefit does the
  creator promise? Cite audience evidence when available.
- What distinguishes this presenter through taste, expertise, personality,
  relationships, setting, resources or access?
- Which formats and series recur? How have their subjects, packaging and
  execution changed across the available history?
- Which subjects attract reach, saves, discussion or a purchase decision?
  Use the corresponding available measurements.
- How does the creator turn an ordinary topic into a specific premise,
  question, task or story?

Treat audience motivation and causal explanations as interpretations with
stated evidence. Tie growth claims to dated follower or comparable historical
measurements. Public views can establish the recorded reach.

## Select and inspect examples

Map the accessible history before choosing the close-reading sample.
Cover earlier and recent periods, recurring formats and strong, typical and
weaker posts. Include matched examples of the same format or subject.
Record why each example was selected and its evidence coverage.
Expand the sample when an explanation has few examples, conflicting results
or a plausible alternative explanation.

Annotate content before relating those annotations to performance.
Read the complete timed transcript when available. Review the selected
footage using [the visual review procedure](references/visual-review.md)
when reasoning about action, framing, editing, reactions or sound.
Record time ranges for the first frame, spoken and written hook, progression,
proof, changes of opinion and ending.

For each beat, explain what information arrives and what question or
expectation carries the viewer forward. Describe observed action precisely.
Attach evidence and confidence to the proposed reason that action matters.

## Test explanations

Compare within creator and platform using the archive's documented baseline.
Keep each study ratio linked to the counts and capture dates used to compute
it. Consider publication age, duration, topic, era, promotion, collaborators
and selection method when interpreting differences.

For every proposed reusable pattern, retrieve supporting and contradictory
examples. Record the eligible sample size, distribution of results, ordinary
examples and conditions associated with weaker outcomes.
Check alternative explanations before assigning the pattern confidence.
Describe a candidate as a hypothesis while the available evidence remains
limited. Interpret public comments within the documented sampling coverage.

Explain how the opening promise, progression and payoff work together.
Separate measurements by platform and use the metrics relevant to the
intended audience action. Quote retention or conversion results only where
their source analytics are available.

## Assess transfer and record the study

Explain how each useful mechanism depends on the original creator and how
the target presenter can execute it. When the task calls for three reference
creators per topic, finish an individual study for each and then compare the
applicable mechanisms.

Use [the research record templates](references/records.md) for the study,
video breakdowns and pattern records. Preserve source URLs, timestamps,
metric capture dates, workflow version, confidence and open questions.
Save findings in the requested destination using a suitable available tool.
Read the saved record back and retain its identifier for subsequent work.
Describe any unsaved output with its actual storage status.

Existing project briefs are research inputs. Check their source evidence and
current relevance before applying a claim to a new creator.

For continuing research, use [the monitoring procedure](references/monitoring.md).
