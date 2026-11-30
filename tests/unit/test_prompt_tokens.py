"""scripts/prompt_tokens.py: the committed measurements cover every prompt file."""

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "prompt_tokens", ROOT / "scripts" / "prompt_tokens.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_versions_are_found_and_sorted_numerically(tool: ModuleType, tmp_path: Path) -> None:
    for name in ("mapper.v2.md", "mapper.v10.md", "mapper.v1.md", "notes.md", "x.vA.md"):
        (tmp_path / name).write_text("x")
    assert tool.versions(tmp_path) == {"mapper": ["v1", "v2", "v10"]}


def test_committed_results_list_every_prompt_file(tool: ModuleType) -> None:
    data = json.loads((ROOT / "docs" / "evaluation" / "prompt_tokens.json").read_text())
    measured = {n: [r["version"] for r in rows] for n, rows in data["prompts"].items()}
    assert measured == tool.versions(ROOT / "prompts")


def test_committed_results_have_real_token_counts_for_mapper_and_reviewer() -> None:
    data = json.loads((ROOT / "docs" / "evaluation" / "prompt_tokens.json").read_text())
    for name in ("mapper", "reviewer"):
        for row in data["prompts"][name]:
            assert isinstance(row["prompt_tokens"], int) and row["prompt_tokens"] > 100


def _vars(path: Path) -> set[str]:
    import re

    return set(re.findall(r"\{\{\s*([a-z_]+)", path.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    ("old", "new"), [("mapper.v2", "mapper.v3"), ("reviewer.v3", "reviewer.v4")]
)
def test_shortened_prompts_keep_variables_and_safety_rules(old: str, new: str) -> None:
    prompts = ROOT / "prompts"
    assert _vars(prompts / f"{new}.md") == _vars(prompts / f"{old}.md")
    text = (prompts / f"{new}.md").read_text(encoding="utf-8")
    assert "untrusted" in text and "VERBATIM" in text and "<document" in text
    assert len(text.split()) < len((prompts / f"{old}.md").read_text(encoding="utf-8").split())
