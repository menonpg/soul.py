"""
soul.py v0.2.0 — xMemory
Hierarchical agent-memory retrieval, inspired by "Beyond RAG for Agent Memory:
Retrieval by Decoupling and Aggregation" (Hu, Zhu, Zhao, Liang, Yan, He, Gui —
NeurIPS 2026, arXiv:2602.02007).

Why this exists:
    Standard RAG (rag_memory.py) assumes a large, heterogeneous document corpus
    where retrieved passages are mostly unrelated. MEMORY.md is the opposite
    shape: a single, bounded, evolving stream where many entries are highly
    correlated or near-duplicates (the same project/decision restated, updated,
    or corrected across sessions). Flat top-k retrieval over that stream returns
    redundant context; pure summarization blurs the details that distinguish
    one entry from another.

    xMemory applies "decouple before aggregate": segment -> decouple into
    atomic components -> aggregate related components into topic groups ->
    retrieve top-down (compact group summary first, expand to raw entries only
    when the question needs specific detail the summary doesn't resolve).

Two decoupling modes, same pattern as graph_memory.py's llm/regex split:
    "regex" — zero LLM cost. Splits entries into atomic sentences/bullets,
              groups by shared heading/topic keywords. Always available.
    "llm"   — LLM-based decoupling. Extracts atomic facts and assigns each to
              a topic group name via a single classification call per entry.
              Higher quality, especially for merging near-duplicate entries
              written on different dates.

Persistent hierarchy is cached to a JSON sidecar file so it survives restarts
and only re-processes new/changed entries, not the whole file every time.
"""

import re
import json
import hashlib
from pathlib import Path
from collections import defaultdict
from datetime import datetime


# ── Data model ────────────────────────────────────────────────────────────────

class MemoryComponent:
    """An atomic fact/update decoupled from a raw entry."""

    def __init__(self, text, entry_hash, group=None, created=None):
        self.text = text.strip()
        self.entry_hash = entry_hash
        self.group = group or "ungrouped"
        self.created = created or datetime.now().isoformat()

    def to_dict(self):
        return {"text": self.text, "entry_hash": self.entry_hash,
                "group": self.group, "created": self.created}

    @classmethod
    def from_dict(cls, d):
        return cls(d["text"], d["entry_hash"], d.get("group"), d.get("created"))


# ── Regex-based decoupling (zero LLM cost) ────────────────────────────────────

_HEADING_RE = re.compile(r'^#{1,6}\s*(.+)$', re.MULTILINE)
_BULLET_RE = re.compile(r'^\s*[-*]\s+(.+)$', re.MULTILINE)
_SENT_SPLIT_RE = re.compile(r'(?<=[.!?])\s+(?=[A-Z0-9`*])')

_STOPWORDS = {
    'the', 'a', 'an', 'and', 'or', 'of', 'to', 'for', 'in', 'on', 'with',
    'is', 'was', 'are', 'were', 'be', 'been', 'this', 'that', 'it', 'its',
}


def _topic_from_heading(entry_text):
    """First heading line becomes the group key, stripped of emoji/punctuation."""
    m = _HEADING_RE.search(entry_text)
    if not m:
        return "ungrouped"
    heading = m.group(1).strip()
    # Strip trailing parenthetical BEFORE stripping punctuation, so
    # "Carmen Project (update)" and "Carmen Project (another update)" both
    # collapse to "Carmen Project" rather than keeping "update"/"another update".
    heading = re.sub(r'\s*\([^)]*\)\s*$', '', heading).strip()
    heading = re.sub(r'[^\w\s/.\-]', '', heading).strip()
    heading = re.sub(r'\s+', ' ', heading)
    # Strip a leading date stamp ("2026-04-01 Carmen Project" -> "Carmen Project")
    # so the same topic on different dates still groups together.
    heading = re.sub(r'^\d{4}-\d{2}-\d{2}\s*', '', heading).strip()
    return heading.lower()[:80] or "ungrouped"


def decouple_regex(entry_text, entry_hash):
    """
    Split one raw MEMORY.md entry into atomic components: bullets first
    (already atomic by convention), falling back to sentence splitting for
    prose paragraphs. All components in one entry share its heading as group.
    """
    group = _topic_from_heading(entry_text)
    components = []

    bullets = _BULLET_RE.findall(entry_text)
    if bullets:
        for b in bullets:
            b = b.strip()
            if len(b) > 3:
                components.append(MemoryComponent(b, entry_hash, group))

    # Also decouple non-bullet prose (paragraphs outside bullet lists)
    prose = _BULLET_RE.sub('', entry_text)
    prose = _HEADING_RE.sub('', prose).strip()
    for para in re.split(r'\n\s*\n', prose):
        para = para.strip()
        if len(para) < 10:
            continue
        sentences = _SENT_SPLIT_RE.split(para)
        for s in sentences:
            s = s.strip()
            if len(s) > 15:
                components.append(MemoryComponent(s, entry_hash, group))

    if not components:
        components.append(MemoryComponent(entry_text.strip()[:500], entry_hash, group))

    return components


# ── LLM-based decoupling (higher quality, costs tokens) ───────────────────────

_DECOUPLE_PROMPT = """Extract the atomic facts/updates from this memory entry. Each fact should be a single, self-contained statement. Also assign ONE short topic label (2-4 words, lowercase) that this whole entry belongs to -- reuse an existing label if it's the same topic as something you'd expect to see again (project name, person name, recurring system).

Entry:
{entry}

Reply as JSON only, no other text:
{{"topic": "short topic label", "facts": ["fact 1", "fact 2", ...]}}"""


def decouple_llm(entry_text, entry_hash, client, model="claude-haiku-4-5"):
    try:
        raw = client.messages_create(
            model=model, max_tokens=500,
            messages=[{"role": "user", "content": _DECOUPLE_PROMPT.format(entry=entry_text[:3000])}],
        )
        m = re.search(r'\{.*\}', raw, re.DOTALL)
        data = json.loads(m.group(0)) if m else {}
        topic = (data.get("topic") or "ungrouped").strip().lower()[:80]
        facts = data.get("facts") or []
        if facts:
            return [MemoryComponent(f, entry_hash, topic) for f in facts if f and len(f.strip()) > 3]
    except Exception:
        pass
    # Fall back to regex decoupling if the LLM call/parse fails.
    return decouple_regex(entry_text, entry_hash)


# ── Aggregation: build the group hierarchy ────────────────────────────────────

def _group_summary(components, max_chars=400):
    """Compact, sparsity-aware view of a group: dedup near-identical lines,
    keep most recent first, truncate to a budget. No LLM call."""
    seen = set()
    lines = []
    for c in sorted(components, key=lambda c: c.created, reverse=True):
        key = re.sub(r'\W+', '', c.text.lower())[:60]
        if key in seen:
            continue
        seen.add(key)
        lines.append(c.text)
    out = []
    total = 0
    for line in lines:
        if total + len(line) > max_chars:
            break
        out.append(line)
        total += len(line)
    return out


# ── xMemory — main class ───────────────────────────────────────────────────────

class XMemory:
    """
    Hierarchical agent memory: segment -> decouple -> aggregate -> retrieve top-down.

    Args:
        memory_path: Path to MEMORY.md (or any markdown memory file).
        cache_path: Where to persist the component/group hierarchy. Defaults
                    to "<memory_path>.xmemory.json".
        mode: "regex" (zero LLM cost, default) or "llm" (higher quality).
        llm_client, llm_model: required if mode="llm" (same client interface
                                as the rest of soul.py — a `.messages_create()`
                                object, e.g. AnthropicREST from hybrid_agent.py).
        group_summary_chars: Budget for the compact top-level view per group.
    """

    def __init__(
        self,
        memory_path="MEMORY.md",
        cache_path=None,
        mode="regex",
        llm_client=None,
        llm_model="claude-haiku-4-5",
        group_summary_chars=400,
    ):
        self.memory_path = Path(memory_path)
        self.cache_path = Path(cache_path) if cache_path else Path(str(memory_path) + ".xmemory.json")
        self.mode = mode
        self.llm_client = llm_client
        self.llm_model = llm_model
        self.group_summary_chars = group_summary_chars

        self._components = []        # list[MemoryComponent]
        self._processed_hashes = set()

        self._load_cache()
        self._sync()

    # -- persistence -----------------------------------------------------------

    def _load_cache(self):
        if self.cache_path.exists():
            try:
                data = json.loads(self.cache_path.read_text())
                self._components = [MemoryComponent.from_dict(d) for d in data.get("components", [])]
                self._processed_hashes = set(data.get("processed_hashes", []))
            except Exception:
                self._components = []
                self._processed_hashes = set()

    def _save_cache(self):
        data = {
            "components": [c.to_dict() for c in self._components],
            "processed_hashes": list(self._processed_hashes),
            "updated": datetime.now().isoformat(),
        }
        self.cache_path.write_text(json.dumps(data, indent=2))

    # -- segmentation + sync ----------------------------------------------------

    def _parse_entries(self):
        if not self.memory_path.exists():
            return []
        text = self.memory_path.read_text()
        parts = re.split(r'\n(?=## )', text)
        return [p.strip() for p in parts if p.strip() and not p.strip().startswith("# MEMORY")]

    def _sync(self):
        """Decouple any entries not yet processed, append their components."""
        entries = self._parse_entries()
        new_entries = []
        for entry in entries:
            h = hashlib.md5(entry.encode()).hexdigest()
            if h not in self._processed_hashes:
                new_entries.append((entry, h))

        if not new_entries:
            return

        for entry, h in new_entries:
            if self.mode == "llm" and self.llm_client:
                comps = decouple_llm(entry, h, self.llm_client, self.llm_model)
            else:
                comps = decouple_regex(entry, h)
            self._components.extend(comps)
            self._processed_hashes.add(h)

        self._save_cache()

    def refresh(self):
        """Public hook to re-sync if MEMORY.md changed since init."""
        self._sync()

    # -- grouping ----------------------------------------------------------------

    def _groups(self):
        groups = defaultdict(list)
        for c in self._components:
            groups[c.group].append(c)
        return groups

    def groups_overview(self):
        """Compact, group-level view across all of memory (the 'backbone')."""
        groups = self._groups()
        lines = []
        for name, comps in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            summary = _group_summary(comps, self.group_summary_chars)
            lines.append(f"### {name} ({len(comps)} facts)\n" + "\n".join(f"- {s}" for s in summary))
        return "\n\n".join(lines)

    # -- retrieval: top-down ------------------------------------------------------

    def _score_group(self, query_tokens, group_name, comps):
        """Cheap lexical overlap scoring for group relevance (zero LLM cost;
        works for both regex and llm modes since groups are just strings)."""
        text = (group_name + " " + " ".join(c.text for c in comps)).lower()
        text_tokens = set(re.findall(r'\w+', text))
        return len(query_tokens & text_tokens)

    def retrieve(self, query, top_groups=3, expand_threshold=1):
        """
        Top-down retrieval:
          1. Score all groups by lexical overlap with the query.
          2. Return the compact summary for the top N groups (the backbone).
          3. If a matched group's summary is small/ambiguous (fewer than
             `expand_threshold` distinguishing lines), expand to that group's
             raw components instead of just the deduped summary.
        """
        self._sync()
        groups = self._groups()
        if not groups:
            return f"No relevant memories found for: '{query}'"

        query_tokens = set(re.findall(r'\w+', query.lower())) - _STOPWORDS
        scored = sorted(
            ((self._score_group(query_tokens, name, comps), name, comps) for name, comps in groups.items()),
            key=lambda t: -t[0],
        )
        scored = [t for t in scored if t[0] > 0][:top_groups] or scored[:1]

        if not scored or scored[0][0] == 0:
            return f"No relevant memories found for: '{query}'"

        blocks = []
        for score, name, comps in scored:
            summary = _group_summary(comps, self.group_summary_chars)
            if len(summary) <= expand_threshold and len(comps) > len(summary):
                # Summary didn't carry enough distinguishing detail -- expand
                # to raw components for this group only (not the whole corpus).
                detail = "\n".join(f"- {c.text}" for c in comps)
                blocks.append(f"### {name} (expanded, {len(comps)} facts)\n{detail}")
            else:
                blocks.append(f"### {name}\n" + "\n".join(f"- {s}" for s in summary))

        return "## Relevant memories (xMemory)\n\n" + "\n\n---\n".join(blocks)

    def append(self, note):
        """Write a new entry to the underlying memory file, then sync it in."""
        ts = datetime.now().strftime("%Y-%m-%d %H:%M")
        entry = f"## {ts}\n{note}"
        with open(self.memory_path, "a") as f:
            f.write(f"\n\n{entry}")
        self._sync()

    def count(self):
        return len(self._components)

    def group_count(self):
        return len(self._groups())

    def stats(self):
        groups = self._groups()
        return {
            "components": len(self._components),
            "groups": len(groups),
            "entries_processed": len(self._processed_hashes),
            "largest_group": max(groups.items(), key=lambda kv: len(kv[1]))[0] if groups else None,
        }
