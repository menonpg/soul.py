"""
Unit tests for xmemory.py (soul.py v0.2.0)
Run: pytest tests/test_xmemory.py
Regex mode only — no LLM/API key required.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from xmemory import XMemory, decouple_regex, _topic_from_heading


SAMPLE_MEMORY = """# MEMORY.md

## 2026-01-01 — Carmen Project
- Carmen is a clinical trial matching AI
- Uses Qdrant for RAG
- Deployed on AWS ECS

## 2026-02-01 — Carmen Project (update)
- Fixed cross-trial contamination bug
- Carmen now filters by trial_id
- Still uses Qdrant for RAG

## 2026-03-01 — 412singles
- Matchmaking service for Pittsburgh
- Built with Cloudflare Workers
- Uses D1 database
"""


def _write_memory(tmp_path, content=SAMPLE_MEMORY):
    p = tmp_path / "MEMORY.md"
    p.write_text(content)
    return p


def test_topic_from_heading_collapses_parentheticals():
    assert _topic_from_heading("## Carmen Project (update)\nfoo") == "carmen project"
    assert _topic_from_heading("## Carmen Project (another update)\nfoo") == "carmen project"


def test_topic_from_heading_strips_date_stamp():
    assert _topic_from_heading("## 2026-01-01 — Carmen Project\nfoo") == "carmen project"


def test_decouple_regex_splits_bullets():
    entry = "## Carmen Project\n- Fact one\n- Fact two\n- Fact three"
    comps = decouple_regex(entry, "hash123")
    assert len(comps) == 3
    assert all(c.group == "carmen project" for c in comps)


def test_xmemory_builds_hierarchy(tmp_path):
    mem = _write_memory(tmp_path)
    xm = XMemory(memory_path=str(mem), cache_path=str(tmp_path / "cache.json"))
    stats = xm.stats()
    assert stats["entries_processed"] == 3
    assert stats["components"] > 0


def test_xmemory_merges_near_duplicate_headings(tmp_path):
    """Core claim: 'Carmen Project' and 'Carmen Project (update)' should land
    in the SAME group, not two separate ones — this is the exact duplication
    pattern found in the real MEMORY.md (e.g. two 'Claude Fable 5 / Mythos 5'
    sections)."""
    mem = _write_memory(tmp_path)
    xm = XMemory(memory_path=str(mem), cache_path=str(tmp_path / "cache.json"))
    groups = xm._groups()
    assert "carmen project" in groups
    assert "412singles" in groups
    # Facts from BOTH the original and "(update)" entry should be merged
    carmen_facts = [c.text for c in groups["carmen project"]]
    assert any("Qdrant" in f for f in carmen_facts)
    assert any("trial_id" in f for f in carmen_facts)


def test_xmemory_retrieve_returns_relevant_group(tmp_path):
    mem = _write_memory(tmp_path)
    xm = XMemory(memory_path=str(mem), cache_path=str(tmp_path / "cache.json"))
    result = xm.retrieve("what database does 412singles use")
    assert "412singles" in result
    assert "D1" in result
    assert "carmen" not in result.lower()


def test_xmemory_retrieve_no_match_returns_message(tmp_path):
    mem = _write_memory(tmp_path)
    xm = XMemory(memory_path=str(mem), cache_path=str(tmp_path / "cache.json"))
    result = xm.retrieve("completely unrelated xyzzy quux topic")
    assert "No relevant memories" in result


def test_xmemory_append_and_resync(tmp_path):
    mem = _write_memory(tmp_path)
    xm = XMemory(memory_path=str(mem), cache_path=str(tmp_path / "cache.json"))
    before = xm.count()
    xm.append("A new fact that should be indexed.")
    after = xm.count()
    assert after > before
    assert "new fact" in mem.read_text()


def test_xmemory_cache_persists_across_instances(tmp_path):
    mem = _write_memory(tmp_path)
    cache = tmp_path / "cache.json"
    xm1 = XMemory(memory_path=str(mem), cache_path=str(cache))
    stats1 = xm1.stats()

    # Re-open without re-processing (no new entries added)
    xm2 = XMemory(memory_path=str(mem), cache_path=str(cache))
    stats2 = xm2.stats()
    assert stats1 == stats2
    assert cache.exists()
