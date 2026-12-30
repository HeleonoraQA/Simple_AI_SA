"""Память агента: гибридный индекс (лексика + вектор) и граф подтверждённых требований."""

from app.memory.candidate_extractor import (
    LLMExtractionError,
    extract_candidate_requirements,
)
from app.memory.conflicts import ConflictDetector, contradiction_reason
from app.memory.embeddings import HashEmbedder, OpenAIEmbedder, get_embedder
from app.memory.extractor import extract_requirements
from app.memory.graph import GraphMemory
from app.memory.indexer import MemoryIndexer, make_chunks
from app.memory.store import MemoryStore, rrf_merge

__all__ = [
    "ConflictDetector",
    "GraphMemory",
    "HashEmbedder",
    "LLMExtractionError",
    "MemoryIndexer",
    "MemoryStore",
    "OpenAIEmbedder",
    "contradiction_reason",
    "extract_candidate_requirements",
    "extract_requirements",
    "get_embedder",
    "make_chunks",
    "rrf_merge",
]
