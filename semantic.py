"""Semantic (vector) memory: facts are embedded and recalled by cosine
similarity. Embeddings come from the LLM provider; if unavailable, a keyword
overlap scorer is used so recall still works offline."""

import json
import math

import memory


def _embed(texts: list[str]) -> list[list[float]] | None:
    try:
        import agent_brain
        client = agent_brain.get_client()
        model = __import__("os").getenv("EMBEDDING_MODEL", "text-embedding-3-small")
        resp = client.embeddings.create(model=model, input=texts)
        return [d.embedding for d in resp.data]
    except Exception:
        return None


def _keyword_embed(text: str) -> list[float]:
    """Deterministic 64-dim hash embedding — offline fallback."""
    import hashlib
    v = [0.0] * 64
    for tok in text.lower().split():
        h = int(hashlib.md5(tok.encode()).hexdigest(), 16)
        v[h % 64] += 1.0
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / norm for x in v]


def remember(content: str, tags: str = "", source: str = "user") -> int:
    emb_batch = _embed([content])
    emb = emb_batch[0] if emb_batch else _keyword_embed(content)
    return memory.add_fact(content, tags, emb, source)


def recall(query: str, k: int = 5) -> list[dict]:
    facts = memory.all_facts()
    if not facts:
        return []
    q_emb = _embed([query])
    q = q_emb[0] if q_emb else _keyword_embed(query)

    q_words = set(query.lower().split())

    def score(fact):
        emb = fact["embedding"]
        if emb and len(emb) == len(q):
            dot = sum(a * b for a, b in zip(q, emb))
            nq = math.sqrt(sum(x * x for x in q)) or 1.0
            nf = math.sqrt(sum(x * x for x in emb)) or 1.0
            return dot / (nq * nf)
        # Fallback when embedding dims differ (e.g. cloud 1536-dim vs offline 64-dim)
        if not q_words:
            return 0.0
        f_words = set(fact["content"].lower().split())
        return len(q_words & f_words) / math.sqrt(len(q_words) * max(1, len(f_words)))

    for f in facts:
        if f["embedding"] is None:          # backfill older facts lazily
            f["embedding"] = _keyword_embed(f["content"])
            memory.set_fact_embedding(f["id"], f["embedding"])
        f["_score"] = score(f)
    facts.sort(key=lambda f: f["_score"], reverse=True)
    return [{"content": f["content"], "ts": f["ts"], "tags": f["tags"],
             "score": round(f["_score"], 3)} for f in facts[:k]]


def recall_context(query: str, k: int = 5) -> str:
    """Render recall results as a context block for the brain's system prompt."""
    hits = recall(query, k)
    if not hits:
        return ""
    return "\n".join(f"- ({h['ts']}) {h['content']}" for h in hits)
