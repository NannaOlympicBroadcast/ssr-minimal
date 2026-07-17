"""Smoke tests that exercise the offline-safe parts of the SSR minimal runtime."""

from __future__ import annotations

from pathlib import Path

import pytest

from ssr.config import Settings
from ssr.context_pool.index import Embedder, VectorIndex
from ssr.context_pool.loaders import build_pool
from ssr.context_pool.pool import ContextCategory, ContextItem, ContextPool
from ssr.context_pool.retrieval import RetrievalMode, Retriever
from ssr.skills.manager import discover_skills


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    home = tmp_path / "home"
    proj = tmp_path / "proj"
    home.mkdir()
    proj.mkdir()
    s = Settings(home=home, project_dir=proj, default_model="gemini-3-flash-lite")
    s.ensure_dirs()
    return s


def test_pool_categories():
    pool = ContextPool()
    pool.add(ContextItem(ContextCategory.MEMORY, "m", "hello world"))
    pool.add(ContextItem(ContextCategory.SKILLS, "s", "a skill"))
    assert len(pool) == 2
    assert pool.categories_summary()["memory"] == 1
    assert pool.by_category("skills")[0].title == "s"


def test_category_coerce():
    assert ContextCategory.coerce("TOOLS") is ContextCategory.TOOLS
    assert RetrievalMode.coerce("grep") is RetrievalMode.CLASSIC
    assert RetrievalMode.coerce("embedding") is RetrievalMode.EMBEDDING


def test_embedder_and_index(settings: Settings):
    emb = Embedder()
    idx = VectorIndex(settings.indexes_dir, emb)
    items = [
        ContextItem(ContextCategory.MEMORY, "python", "how to write python tests with pytest"),
        ContextItem(ContextCategory.MEMORY, "cooking", "a recipe for tomato pasta sauce"),
    ]
    n = idx.build("memory", items)
    assert n == 2
    hits = idx.search("memory", "unit testing in python", top_k=1)
    assert hits and hits[0][1]["title"] == "python"


def test_skill_discovery_from_extra_dir(settings: Settings, tmp_path: Path):
    skills_root = tmp_path / "myskills"
    (skills_root / "deploy").mkdir(parents=True)
    (skills_root / "deploy" / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: how to deploy\n---\n# Deploy\nrun make deploy\n",
        "utf-8",
    )
    settings.extra_skill_dirs = [skills_root]
    skills = {s.name: s for s in discover_skills(settings.skill_dirs())}
    assert "deploy" in skills
    assert "make deploy" in skills["deploy"].content


def test_inline_skills_and_extra_context_in_pool(settings: Settings):
    settings.extra_skills = [
        {"name": "review-mode", "content": "# Review mode\nRead diffs carefully."}
    ]
    settings.extra_context = [
        {"category": "refs", "title": "api docs", "text": "the api lives at /v2"},
        {"category": "nonsense-category", "title": "bad", "text": "skipped"},
    ]
    pool = build_pool(settings, tool_specs=[{"name": "t", "description": "d"}])
    summary = pool.categories_summary()
    skills = {i.title for i in pool.by_category("skills")}
    refs = {i.title for i in pool.by_category("refs")}
    assert "review-mode" in skills
    assert "api docs" in refs
    assert summary["tools"] == 1


def test_retriever_classic_and_embedding(settings: Settings):
    (settings.home / "memory.md").write_text("# mem\n- the deploy key lives in vault\n", "utf-8")
    (settings.project_dir / "claude.md").write_text("Project uses ruff for linting.\n", "utf-8")
    retr = Retriever(settings, tool_specs=[{"name": "read_file", "description": "read a file"}])
    retr.reindex()
    classic = retr.search("ruff", mode="classic", top_k=3)
    assert any("ruff" in r.snippet for r in classic)
    emb = retr.search("how is linting configured", mode="embedding", top_k=3)
    assert emb  # returns something


def test_build_pool_smoke(settings: Settings):
    (settings.home / "soul.md").write_text("be kind\n", "utf-8")
    pool = build_pool(settings, tool_specs=[{"name": "t", "description": "d"}])
    summary = pool.categories_summary()
    assert summary["tools"] == 1
    assert summary["configurations"] >= 1


# ------------------------------------------------------------ toolkit surface
def test_disabled_tool_groups(settings: Settings):
    from ssr.agent.tools import TOOL_GROUPS, ToolKit

    tk = ToolKit(settings, retriever=None, memory=None)
    all_names = {fn.__name__ for fn in tk.callables()}
    assert {"read_file", "run_command", "web_search", "remember",
            "update_plan", "spawn_sub_agent", "bus_publish"} <= all_names

    settings.disabled_tools = {"filesystem", "web", "bus_history"}
    names = {fn.__name__ for fn in tk.callables()}
    for gone in (*TOOL_GROUPS["filesystem"], "web_search", "bus_history"):
        assert gone not in names
    # memory / plan / sub-agent / the rest of the bus group stay available
    assert {"remember", "recall_memory", "update_plan", "get_plan",
            "spawn_sub_agent", "bus_publish"} <= names


def test_agent_tools_import_specs(settings: Settings):
    # os.path:basename is a plain importable function → exposed as a tool.
    settings.agent_tools = ["os.path:basename", "not.a.module:nope"]
    from ssr.agent.tools import ToolKit

    tk = ToolKit(settings, retriever=None, memory=None)
    names = {fn.__name__ for fn in tk.callables()}
    assert "basename" in names  # the bad spec is skipped, the good one loads
