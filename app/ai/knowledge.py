"""Lightweight offline CJK + English local knowledge base retriever (zero external ML downloads)."""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_WORD_RE = re.compile(r"[a-z0-9_]+")
_STOP_CHARS = set("的了是在我有和就人不都一个上也很到说要去你会着没有看好好吧呢啊呀哦吗嘛哈")


def tokenize_cjk(text: str) -> list[str]:
    """Tokenize mixed Chinese/English text into overlapping CJK bigrams + unigrams + alphanumeric words."""
    low = (text or "").lower()
    tokens: list[str] = []
    tokens.extend(_WORD_RE.findall(low))
    for run in _CJK_RE.findall(low):
        # Overlapping bigrams carry strong Chinese semantic signal
        if len(run) >= 2:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
        for ch in run:
            if ch not in _STOP_CHARS:
                tokens.append(ch)
    return tokens


def chunk_text(text: str, max_chars: int = 280) -> list[str]:
    """Split a knowledge document into clean searchable chunks."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n+", text or "") if p.strip()]
    chunks: list[str] = []
    for para in paragraphs:
        if len(para) <= max_chars:
            chunks.append(para)
        else:
            lines = [ln.strip() for ln in para.splitlines() if ln.strip()]
            buf = ""
            for ln in lines:
                if len(buf) + len(ln) + 1 <= max_chars:
                    buf = f"{buf}\n{ln}".strip()
                else:
                    if buf:
                        chunks.append(buf)
                    buf = ln
            if buf:
                chunks.append(buf)
    return chunks or ([text.strip()] if (text or "").strip() else [])


def retrieve_knowledge(
    query: str,
    docs: list[dict[str, Any]],
    *,
    top_k: int = 3,
    min_score: float = 0.12,
) -> list[dict[str, Any]]:
    """Score enabled knowledge base docs against query using BM25-like CJK overlap + title boost."""
    q_tokens = tokenize_cjk(query)
    if not q_tokens:
        return []
    q_counts = Counter(q_tokens)
    q_unique = set(q_counts.keys())

    candidates: list[tuple[dict[str, Any], str, list[str]]] = []
    for doc in docs:
        if not doc.get("enabled", 1):
            continue
        title = str(doc.get("title", ""))
        tags = str(doc.get("tags", ""))
        for idx, chunk in enumerate(chunk_text(str(doc.get("content", "")))):
            toks = tokenize_cjk(f"{title} {tags} {chunk}")
            if toks:
                candidates.append(
                    (
                        {
                            "doc_id": doc.get("id"),
                            "title": title,
                            "tags": tags,
                            "chunk_index": idx,
                            "content": chunk,
                        },
                        f"{title} {tags}".lower(),
                        toks,
                    )
                )

    if not candidates:
        return []

    n_docs = len(candidates)
    df: Counter[str] = Counter()
    for _, _, toks in candidates:
        for t in set(toks):
            df[t] += 1

    avg_len = sum(len(t) for _, _, t in candidates) / max(1, n_docs)
    k1 = 1.4
    b = 0.65

    scored: list[dict[str, Any]] = []
    for meta, header_low, toks in candidates:
        tf = Counter(toks)
        doc_len = len(toks)
        score = 0.0
        matched_terms = 0
        for term in q_unique:
            f = tf.get(term, 0)
            if f == 0:
                continue
            matched_terms += 1
            idf = math.log(1.0 + (n_docs - df[term] + 0.5) / (df[term] + 0.5))
            # Slightly higher weight for multi-char bigrams/words vs single chars
            term_weight = 1.6 if len(term) >= 2 else 0.7
            bm25 = (f * (k1 + 1.0)) / (f + k1 * (1.0 - b + b * (doc_len / max(1.0, avg_len))))
            score += idf * bm25 * term_weight

        if matched_terms == 0:
            continue

        # Bonus if query directly mentions title or tags
        q_low = query.lower()
        if meta["title"] and meta["title"].lower() in q_low:
            score += 2.5
        coverage = matched_terms / max(1, len(q_unique))
        final_score = round(score * (0.55 + 0.45 * coverage), 4)
        if final_score >= min_score:
            scored.append({**meta, "score": final_score})

    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[:top_k]
