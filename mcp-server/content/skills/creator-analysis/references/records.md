# Research records

Use these templates to preserve evidence that another agent can inspect.
Fill the fields supported by the study and explain missing evidence.
Use stable record identifiers, version identifiers and links to the saved
source records.

A new research record is ready for reuse when it has been saved and read back
from the chosen destination. Record its actual storage status and location.
The persistence tool's existing schema determines the transport format.
These Markdown templates describe the information to preserve.

## Creator study

```yaml
record_type: creator_study
study_id: "{{stable study identifier}}"
version: "{{this version}}"
parent_version: null
project: "{{target project or independent research}}"
creator: "{{name}}"
accounts:
  - platform: "{{platform}}"
    handle: "{{verified public handle}}"
workflow_version: "{{get_content_workflow_tool content_version}}"
analysed_at: "{{ISO timestamp with timezone}}"
source_period:
  earliest_publication: null
  latest_publication: null
coverage:
  catalog_posts: null
  archived_media: null
  selected_posts: null
  posts_with_timed_speech: null
  posts_with_visual_review: null
  source_measurement_range: null
  selection_method: "{{how the study spans periods, formats and performance tiers}}"
  gaps: []
storage:
  status: "{{saved or unsaved}}"
  location: null
```

Write the study using the following sections.

- **Thesis.** The specific explanation of this creator's recurring appeal,
  its evidence and confidence.
- **Audience promise.** Who the content appears to serve, what viewers
  receive and the source of that interpretation.
- **Creator qualities.** The presenter's taste, expertise, personality,
  relationships, access and resources relevant to execution.
- **Portfolio evolution.** Formats and series across dated periods,
  including changes in subject, opening, progression and payoff.
- **Pattern index.** Links to reusable pattern records, their confidence,
  eligible sample size, typical results and contradictory examples.
- **Video index.** Selected post identities, source links, selection reasons
  and breakdown identifiers.
- **Adaptation.** The target presenter's opportunities, production needs
  and mechanisms that depend on the original creator's circumstances.
- **Open questions.** What further examples, footage or measurements could
  change the explanation.
- **Revision history.** Links to later and prior study versions and the
  evidence that motivated each change.

## Video breakdown

```yaml
record_type: video_breakdown
breakdown_id: "{{stable identifier}}"
version: "{{this version}}"
platform: "{{platform}}"
owner: "{{verified handle}}"
post_id: "{{source post identifier}}"
source_url: "{{canonical public post URL}}"
published_at: null
duration_seconds: null
source_media_sha256: null
transcript_source: null
ocr_sample_seconds: []
review:
  method: "{{continuous playback, sampled frames, timed text, or their actual combination}}"
  continuous_intervals_seconds: []
  frame_sample_seconds: []
  audio_intervals_seconds: []
  reviewed_at: "{{ISO timestamp with timezone}}"
  reviewer: "{{agent, model, or person}}"
  missing_intervals: []
measurements:
  observed_at: null
  views: null
  likes: null
  comments: null
  shares: null
  saves: null
  baseline_value: null
  baseline_method: null
  baseline_population: null
  relative_views: null
  eligibility: "{{eligible, ineligible, or unknown with reason}}"
```

| Time or interval | Observed picture and action | Speech and on-screen text | Observed sound or transition | Proposed story function | Evidence and certainty |
|---|---|---|---|---|---|
| {{seconds}} | {{what was visible}} | {{aligned cues and sampled text}} | {{what was inspected}} | {{what this beat contributes}} | {{source, coverage and confidence}} |

Finish with the opening promise, progression, resolution, recurring
mechanisms and remaining questions. Cite the specific intervals behind the
interpretation.

## Reusable pattern

```yaml
record_type: content_pattern
pattern_id: "{{stable identifier}}"
version: "{{this version}}"
study_id: "{{parent study}}"
title: "{{specific mechanism}}"
claim: "{{what recurs and under what conditions}}"
proposed_mechanism: "{{why that sequence may serve the audience}}"
confidence: "{{low, medium, or high with an accompanying rationale}}"
applicable_platforms: []
applicable_formats: []
evidence:
  eligible_posts: null
  supporting_posts: []
  contradictory_posts: []
  typical_posts: []
  selection_method: null
  median_relative_views: null
  measured_period: null
conditions: []
alternative_explanations: []
production_requirements: []
creator_dependencies: []
target_adaptation: null
next_test: null
workflow_version: "{{published workflow version}}"
updated_at: "{{ISO timestamp with timezone}}"
```

Each evidence reference should contain a platform, owner, post identifier,
source URL, relevant time range, breakdown version and measurement date.
Keep the measurements supporting an older version inspectable.

Describe the opening, progression and payoff as a connected sequence.
Explain how the pattern can be adapted and what must be verified in the
target presenter's actual footage.

## Study revision

```yaml
record_type: study_revision
revision_id: "{{identifier}}"
study_id: "{{study being updated}}"
parent_version: "{{previous saved version}}"
new_version: "{{new saved version}}"
workflow_version: "{{published workflow version}}"
reviewed_at: "{{ISO timestamp with timezone}}"
review_window: "{{publication and measurement window}}"
new_evidence: []
corrected_evidence: []
affected_pattern_ids: []
earlier_claim: null
revised_claim: null
confidence_change: null
rationale: null
alternative_explanations: []
implication_for_scripts: null
open_questions: []
saved_location: null
```

State what changed and why it changes the next writing decision.
If the existing explanation remains appropriate, record the review date and
evidence checked in the study's review history.

## Existing storage contracts

For medical peers, inspect the current `content_guidelines_v1` contract
before calling `save_peer_transfer_brief_tool`. Preserve its required
sections and place research evidence in the corresponding sections.
Use a registered account and the authorization already supplied by the user.

The existing contract stores `schema_version="content_guidelines_v1"`,
an account, a `sections` object with string keys `"0"` through `"12"`,
and coverage and test information. Populate the sections as follows.

| Key | Section |
|---|---|
| 0 | Creator thesis |
| 1 | First 15 seconds with timed evidence and comparisons |
| 2 | Recurring full-video sequence |
| 3 | Observed production choices and visual coverage |
| 4 | Duration patterns |
| 5 | Caption patterns |
| 6 | Hook and title constructions |
| 7 | Audience objective and relevant measurements |
| 8 | Cadence and series development |
| 9 | Weaker patterns and their evidence |
| 10 | Creator dependencies and target adaptation |
| 11 | Checks for a proposed script |
| 12 | Measurement method, coverage and open tests |

Use the selected creator's actual evidence in each section.
State unavailable measurements and their coverage within that section.
The existing source contract and writer live in
`mcp-server/tools/peer_library.py` and
`marketing-pipeline/src/marketing_pipeline/creators/write_brief.py`.

For a requested document destination, save the readable study and its
evidence through the available document tools, then read it back and record
the document link. Include links from the study to its pattern and video
records. Keep the latest saved study discoverable for the next conversation.
Include the creator, topic and version in document titles. Link the prior
version from a revision and record the current version in the project's
research index when one is available.

When a required storage capability is unavailable, retain the completed
records in the available requested output and state their actual saved
location or unsaved status. The existing Justin brief export has a fixed
set of named briefs. Retrieving a new document requires its saved link or
an explicitly supported new archive entry.
