"""Serve the versioned content workflows shipped with the hosted MCP."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Literal


WorkflowName = Literal["analysis", "monitoring", "script-writing"]
ProjectName = Literal["justin", "simon"]
DocumentName = Literal["workflow", "index", "visual-review", "records", "monitoring", "script-template", "project-profile"]

ROOT = Path(__file__).resolve().parents[1] / "content"
PAGE_SIZE = 8000
WORKFLOWS = {
    "analysis": "skills/creator-analysis/SKILL.md",
    "monitoring": "skills/creator-analysis/references/monitoring.md",
    "script-writing": "skills/script-writing/SKILL.md",
}
DOCUMENTS = {
    "index": ("README.md", "Document map, editing and deployment, current evidence and storage capabilities"),
    "visual-review": ("skills/creator-analysis/references/visual-review.md", "Timestamped footage, audio and shot review"),
    "records": ("skills/creator-analysis/references/records.md", "Creator study, video breakdown, pattern and revision templates"),
    "monitoring": ("skills/creator-analysis/references/monitoring.md", "Update creator findings from later evidence"),
    "script-template": ("skills/script-writing/references/script-template.md", "Timed filming script and research references"),
}
PROFILES = {"justin": "profiles/justin.md", "simon": "profiles/simon.md"}


def get_content_workflow(
    workflow: WorkflowName = "analysis",
    project: ProjectName | None = None,
    document: DocumentName = "workflow",
    offset: int = 0,
):
    if workflow not in WORKFLOWS:
        raise ValueError("Choose analysis, monitoring or script-writing")
    if project is not None and project not in PROFILES:
        raise ValueError("Choose justin or simon, or omit project for independent creator research")
    if document not in {"workflow", "project-profile", *DOCUMENTS}:
        raise ValueError("Choose a document identifier returned by this tool")
    if document == "project-profile" and project is None:
        raise ValueError("Choose a project to read its profile")
    if type(offset) is not int or offset < 0:
        raise ValueError("Use a nonnegative character offset")

    files = sorted(set(WORKFLOWS.values()) | {row[0] for row in DOCUMENTS.values()} | set(PROFILES.values()))
    texts = {name: (ROOT / name).read_text(encoding="utf-8") for name in files}
    digest = hashlib.sha256()
    for name, body in texts.items():
        digest.update(name.encode("utf-8") + b"\0" + body.encode("utf-8") + b"\0")

    paths = {"workflow": WORKFLOWS[workflow], **{key: row[0] for key, row in DOCUMENTS.items()}}
    if project is not None:
        paths["project-profile"] = PROFILES[project]
    path = paths[document]
    text = texts[path]
    end = offset + PAGE_SIZE
    related = [{"document": key, "purpose": row[1], "source_path": "mcp-server/content/" + row[0],
                "characters": len(texts[row[0]])} for key, row in DOCUMENTS.items()]
    profile = None
    if project is not None:
        profile_path = PROFILES[project]
        related.append({"document": "project-profile", "purpose": "Context for " + project,
                        "source_path": "mcp-server/content/" + profile_path, "characters": len(texts[profile_path])})
        if document == "workflow" and offset == 0:
            profile = {"project": project, "source_path": "mcp-server/content/" + profile_path,
                       "text": texts[profile_path]}

    return {
        "workflow": workflow,
        "project": project,
        "document": document,
        "content_version": digest.hexdigest()[:20],
        "document_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "deployment_commit": os.getenv("RAILWAY_GIT_COMMIT_SHA") or None,
        "source_path": "mcp-server/content/" + path,
        "text": text[offset:end],
        "characters": len(text),
        "offset": offset,
        "next_offset": end if end < len(text) else None,
        "project_profile": profile,
        "related_documents": related,
        "available_workflows": list(WORKFLOWS),
    }
