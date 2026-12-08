# Content research and writing

The Markdown in this directory is the maintained source for creator analysis,
ongoing research updates and video scripts. It ships with the hosted MCP at
`https://mcp.docmap.co.uk/mcp`.

## Load a workflow

Call `get_content_workflow_tool(workflow="analysis", project="justin")`.
Choose `analysis`, `monitoring` or `script-writing`. Choose `justin` or
`simon` for project context, or omit the project for a new creator study.

The result includes the entry point, the selected project profile, document
identifiers and a content version. Follow `next_offset` to finish a document.
Load a supporting document with the same tool and its `document` identifier.
For example, `document="visual-review"` loads the footage review procedure.

| Document identifier | Maintained file | Read it when |
|---|---|---|
| workflow | [Creator analysis](skills/creator-analysis/SKILL.md), [monitoring](skills/creator-analysis/references/monitoring.md) or [script writing](skills/script-writing/SKILL.md) | Starting the selected task |
| visual-review | [Visual review](skills/creator-analysis/references/visual-review.md) | Making claims about shots, editing, performance or sound |
| records | [Research records](skills/creator-analysis/references/records.md) | Recording a study, video breakdown, pattern or revision |
| monitoring | [Ongoing research](skills/creator-analysis/references/monitoring.md) | Revising a creator study from later evidence |
| script-template | [Script deliverable](skills/script-writing/references/script-template.md) | Preparing a filming script |
| project-profile | [Justin](profiles/justin.md) or [Simon](profiles/simon.md) | Checking the selected project's context |
| index | This file | Finding or maintaining these documents |

## Responsibilities

The skill entry points explain how to make research and writing decisions.
The project profiles carry the context supplied by the user.
The record templates define how evidence can be inspected and reused.
The MCP serves these files and the archive's evidence.

Load source videos and metric observations through the project's existing
tools. Save generated findings in the user's requested destination using an
available persistence tool. Keep the returned record or document identifiers
with the study. A workflow document is available after it is deployed.
A generated study is available after its save succeeds and the stored record
can be read back.

Registered medical peers already support
`get_peer_transfer_brief_tool` and `save_peer_transfer_brief_tool` using
`content_guidelines_v1`. Inspect that contract when writing those records.
The existing `docs/examples/drleewarren-content-guidelines.md` is an example
of the level of specificity to investigate. Re-evaluate its claims against
the selected creator's evidence.

Justin's archive serves saved briefs through `get_justin_research_brief_tool`.
Its current export contains a fixed set of briefs. A newly written document
needs an accessible saved location and a recorded link before a later
conversation can retrieve it. Connected document tools can serve that role
when the user has requested recording the findings there.

## Available evidence and further processing

Justin's archive supplies timed speech where available, public metric
observations, sampled opening OCR and derived format labels. Opening OCR
samples the video at 0, 0.5, 1 and 2 seconds. Each video's evidence fields
report what was captured. Historical format tests describe their stated
study population and capture dates.

The visual review guide describes a further review of selected footage.
The monitoring guide describes how to revise findings as evidence accumulates.
The daily collector currently refreshes evidence. Running a visual review or
publishing a revised study requires the corresponding analysis operation.
Record the actual inspected intervals, analysis date and saved location.

## Maintain the source

For new model-backed API calls where the assistant controls selection, use
DeepSeek by default and honor explicit user model choices. Explain a concrete
capability limitation before selecting a different model. Apply the user's
privacy instructions when proposing an alternative for sensitive content.

Edit the relevant Markdown file, verify its links and retrieval, and deploy
the MCP update. The tool's content version changes with the published bundle.
Existing generated studies retain their recorded workflow version.
Record a new study version when later evidence changes the interpretation.

The two `SKILL.md` files also provide entry points for clients that support
installed skills. Install those skills through the target client's normal
skill controls when requested. Remote MCP access makes their instructions
retrievable through the workflow tool.
