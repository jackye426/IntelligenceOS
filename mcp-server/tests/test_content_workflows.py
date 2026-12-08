from pathlib import Path
import shutil

import pytest

from tools import content_workflows as workflows


def test_reader_paginates_and_preserves_the_selected_project(monkeypatch):
    monkeypatch.setattr(workflows, "PAGE_SIZE", 400)
    first = workflows.get_content_workflow(project="justin")
    assert first["project_profile"]["source_path"].endswith("profiles/justin.md")
    assert all("simon.md" not in item["source_path"] for item in first["related_documents"])
    pages = [first["text"]]
    page = first
    while page["next_offset"] is not None:
        page = workflows.get_content_workflow(project="justin", offset=page["next_offset"])
        assert page["content_version"] == first["content_version"]
        assert page["project_profile"] is None
        pages.append(page["text"])
    source = workflows.ROOT / workflows.WORKFLOWS["analysis"]
    assert "".join(pages) == source.read_text(encoding="utf-8")
    standalone = workflows.get_content_workflow()
    assert standalone["project_profile"] is None
    assert "project-profile" not in {d["document"] for d in standalone["related_documents"]}


@pytest.mark.parametrize("arguments", [
    {"document": "../../.env"},
    {"document": "project-profile"},
    {"project": "unknown"},
    {"workflow": "unknown"},
    {"offset": -1},
])
def test_reader_rejects_unsupported_inputs(arguments):
    with pytest.raises(ValueError):
        workflows.get_content_workflow(**arguments)


def test_content_version_changes_when_a_published_reference_changes(tmp_path, monkeypatch):
    source = workflows.ROOT
    for path in source.rglob("*.md"):
        copied = tmp_path / path.relative_to(source)
        copied.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, copied)
    monkeypatch.setattr(workflows, "ROOT", tmp_path)
    original = workflows.get_content_workflow(document="records")
    record = Path(tmp_path, workflows.DOCUMENTS["records"][0])
    record.write_text(record.read_text(encoding="utf-8") + "\nA revised evidence field.\n", encoding="utf-8")
    revised = workflows.get_content_workflow(document="records")
    assert original["content_version"] != revised["content_version"]
    assert original["document_sha256"] != revised["document_sha256"]
