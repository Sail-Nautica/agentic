from __future__ import annotations
import aiosqlite
import asyncio
from collections.abc import Iterator
from http import HTTPStatus
import math
from msgspec import DecodeError, Raw, Struct, UNSET, UnsetType, json
import numpy as np
import sys
import threading

MAX_RECENT_TURNS = 20            # newest turns served verbatim from _retrieveHistory,
                                 # lower it for smaller demo conversations
MAX_FALLBACK_TURNS = 200         # newest turns served when recall is unavailable
MAX_VECTOR_LEG_CANDIDATES = 48   # vector leg candidate depth before selection
MAX_RECALL_ITEMS = 24            # hard ceiling on recall bullets
MAX_RECALL_CHARS = 16_000        # recall block budget in display chars (~4K tokens)
MAX_RECALL_ITEM_CHARS = 4000     # recalled user-utterance chars per turn
MAX_MATCH_TERMS = 32               # initial prompt words, incl. stop words, to match against
RRF_K = 60                         # rrf formula's damping constant
UNRANKED = float("inf")            # if a turn appears in one leg but not the other
MAX_CONVICTION_RANK = 8            # conviction gate: single-leg always pass
MAX_CONVICTION_ITEMS = 24          # max number of turns the gate may pass
MAX_KEYWORD_LEG_CANDIDATES = 512   # max turns in keyword leg
MMR_LAMBDA = 0.5                   # relevance/diversity weight in MMR selection

# OpenAI embeddings response: {"data": [{"embedding": [...], ...}, ...]}
class EmbeddingData(Struct):
    embedding: list[float] = []

class EmbeddingResponse(Struct):
    data: list[EmbeddingData] = []

class PromptMessage(Struct):
    role: str | None = None
    content: Raw | UnsetType = UNSET

class ContentPart(Struct):
    text: str | None = None

def _contentText(content: Raw) -> Iterator[str]:
    body = bytes(content)
    match body[:1]:
        # string content decodes directly
        case b'"':
            try:
                yield json.decode(content, type=str)
            except DecodeError:
                return
        # array content (multimodal) yields its text parts
        case b'[':
            try:
                parts = json.decode(content, type=list[ContentPart])
            except DecodeError:
                return
            yield from (part.text for part in parts if part.text)

def _messageText(raw: Raw) -> Iterator[str]:
    try:
        message = json.decode(raw, type=PromptMessage)
    except DecodeError:
        return
    if message.role == "user" and message.content is not UNSET:
        yield from _contentText(message.content)

def _promptPlaintext(promptJson: bytes | Raw) -> str:
    try:
        messages = json.decode(promptJson, type=list[Raw])
    except DecodeError:
        return ""
    return "\n".join(text for raw in messages for text in _messageText(raw))

localEmbedLock = threading.Lock()
_embedLongInputWarned = False

async def _embedText(state, text: str) -> np.ndarray:
    global _embedLongInputWarned
    embed = state.runners.embed
    if embed is None:
        raise RuntimeError("no embedding runner configured")

    inputCap = 2_000 if embed.local is not None else 24_000
    if not _embedLongInputWarned and len(text) > inputCap:
        _embedLongInputWarned = True
        print(f"embed input exceeds the ~{inputCap}-char embedder context; the "
              f"tail is truncated or rejected by the embedder, not by this check",
              file=sys.stderr)

    if embed.local is not None:
        # handle local embed
        def embedLocal() -> np.ndarray:
            with localEmbedLock:
                return next(state.embedModel.embed([text]))
        vec = np.asarray(
            await asyncio.wait_for(asyncio.to_thread(embedLocal), 15.0), dtype="<f4")
        got = len(vec)
    else:
        headers = {"Authorization": f"Bearer {embed.api.key}"} if embed.api.key else {}
        response = await state.client.post(
            f"{embed.api.url}/v1/embeddings",
            json={"model": embed.model, "input": [text]},
            headers=headers,
            timeout=15.0,
        )
        if response.status_code != HTTPStatus.OK:
            raise RuntimeError(f"embedding runner returned {response.status_code}")

        parsed = json.decode(response.content, type=EmbeddingResponse)
        vec = parsed.data[0].embedding if parsed.data else []
        got = len(vec)
    if got != embed.dim:
        raise RuntimeError(f"embedding dim {got}, expected {embed.dim}")
    # unit-normalize vector
    vec = np.asarray(vec, dtype="<f4")
    norm = math.sqrt(float(vec @ vec))
    if not math.isfinite(norm) or norm <= 0.0:
        raise ValueError(f"degenerate embedding norm {norm}")
    vec /= norm
    return vec

def _blobFromUnit(embedding: np.ndarray) -> bytes:
    return np.asarray(embedding, dtype="<f4").tobytes()

async def _vectorLeg(rwdb: aiosqlite.Connection, appID: str, embedding: np.ndarray | None, scanFloor: int) -> list[int]:
    if embedding is None:
        return []
        
    async with rwdb.execute(
        "SELECT v.rowid"
        " FROM vector_quantize_scan('turns','embedding', ?) AS v"
        " JOIN turns t ON t.turnID = v.rowid"
        " WHERE t.appID = ? AND t.turnID < ?"
        " ORDER BY v.distance LIMIT ?",
        (_blobFromUnit(embedding), appID, scanFloor, MAX_VECTOR_LEG_CANDIDATES),
    ) as cur:
        return [row[0] for row in await cur.fetchall()]

async def _keywordLeg(rwdb: aiosqlite.Connection, appID: str, matchQuery: str, scanFloor: int) -> list[int]:
    if not matchQuery:
        return []
    async with rwdb.execute(
        "SELECT rowid FROM turns_kw_idx"
        " WHERE turns_kw_idx MATCH ? AND rowid IN ("
            "SELECT turnID FROM turns WHERE appID = ? AND turnID < ?"
            " ORDER BY turnID DESC LIMIT ?)"
        " ORDER BY rank",
        (matchQuery, appID, scanFloor, MAX_KEYWORD_LEG_CANDIDATES),
    ) as cur:
        return [row[0] for row in await cur.fetchall()]

def _buildMatchQuery(prompt: str) -> str:
    return " OR ".join(
        '"' + token.replace('"', '""') + '"'
        for token in prompt.split()[:MAX_MATCH_TERMS]
    )

# RRF: sum 1/(k+rank) per leg
def _rrfFuse(vecLeg: list[int], kwLeg: list[int]) -> list[tuple[int, tuple[int, int]]]:
    fused: dict[int, list] = {}
    for legIdx, leg in enumerate((vecLeg, kwLeg)):
        for rank, turnID in enumerate(leg):
            entry = fused.setdefault(turnID, [0.0, [UNRANKED, UNRANKED]])
            entry[0] += 1.0 / (RRF_K + rank)
            entry[1][legIdx] = min(entry[1][legIdx], rank)
            
    return [(turnID, (ranks[0], ranks[1]))
            for turnID, (_, ranks) in sorted(fused.items(), key=lambda item: (-item[1][0], item[0]))]

async def _recallGate(rwdb: aiosqlite.Connection, appID: str, limit: int) -> tuple[int, int]:
    row = await (await rwdb.execute(
        "WITH last AS ("
        " SELECT turnID, ROW_NUMBER() OVER (ORDER BY turnID DESC) AS rn"
        " FROM turns WHERE appID = ? AND completed = 1"
        " ORDER BY turnID DESC LIMIT ?)"
        " SELECT COUNT(*), COALESCE(MIN(CASE WHEN rn <= ? THEN turnID END), 0) FROM last",
        (appID, limit + 1, limit),
    )).fetchone()
    assert row is not None  # aggregate without GROUP BY always returns exactly one row
    return row[0], row[1]

class Recall(Struct):
    turnID:    int
    prompt: str

async def _recallBlock(state, rwdb: aiosqlite.Connection, appID: str, prompt: str) -> tuple[list[Recall], int]:
    try:
        turnCount, scanFloor = await _recallGate(rwdb, appID, MAX_RECENT_TURNS)
        if turnCount <= MAX_RECENT_TURNS:
            # 0..=MAX_RECENT_TURNS turns: the window serves everything, floor stays 0
            return [], 0

        recall = await _recallTurns(state, rwdb, appID, prompt, scanFloor)
        if recall:
            return recall, scanFloor

    except Exception as e:
        print(f"recall failed (serving the fallback window): {e}", file=sys.stderr)

    _, floor = await _recallGate(rwdb, appID, MAX_FALLBACK_TURNS)
    return [], floor

# one hydrated recall candidate for use by MMR
class RecallCandidate(Struct):
    turnID:    int
    prompt: str
    embedding: bytes | None

async def _recallTurns(state, rwdb: aiosqlite.Connection, appID: str, prompt: str, scanFloor: int) -> list[Recall]:
    if state.runners.embed is None or state.vectorOptions is None:
        embedding = None
    else:
        try:
            embedding = await _embedText(state, prompt)
        except Exception as e:
            print(f"vector leg failed: {e} (keyword-only recall)", file=sys.stderr)
            embedding = None

    matchQuery = _buildMatchQuery(prompt)
    vecIDs: list[int] = []
    kwIDs: list[int] = []
    legErrs: list[str] = []
    try:
        vecIDs = await _vectorLeg(rwdb, appID, embedding, scanFloor)
    except Exception as e:
        legErrs.append(f"vector: {e}")
        print(f"vector leg failed: {e}", file=sys.stderr)
        
    if matchQuery:
        try:
            kwIDs = await _keywordLeg(rwdb, appID, matchQuery, scanFloor)
        except Exception as e:
            legErrs.append(f"keyword: {e}")
            print(f"keyword leg failed: {e}", file=sys.stderr)
    if len(legErrs) == 2:
        raise RuntimeError("; ".join(legErrs))
    if not vecIDs and not kwIDs:
        return []

    # conviction gate: top of either leg, or found on both legs
    fusedList = [turnID for turnID, ranks in _rrfFuse(vecIDs, kwIDs)
            if ranks[0] < MAX_CONVICTION_RANK or ranks[1] < MAX_CONVICTION_RANK
            or (ranks[0] != UNRANKED and ranks[1] != UNRANKED)][:MAX_CONVICTION_ITEMS]
    if not fusedList:
        return []

    async with rwdb.execute(
        "SELECT turnID, prompt, embedding FROM turns WHERE turnID IN (SELECT value FROM json_each(?))",
        (json.encode(fusedList).decode(),),
    ) as cur:
        # hydrated turn, plus embedding for use by MMR
        fusedTurns = {row[0]: (row[1], row[2]) for row in await cur.fetchall()}

    embed = state.runners.embed
    dim = embed.dim if embed else 0
    
    # prepare RecallCandidate
    candidates: list[RecallCandidate] = []
    for turnID in fusedList:
        if turnID not in fusedTurns:
            continue
        turnPrompt, turnEmbedding = fusedTurns[turnID]  # python has no for-loop local scoping

        # cap the per-turn display text
        plaintext = _promptPlaintext(turnPrompt)[:MAX_RECALL_ITEM_CHARS]
        if not plaintext:
            continue
            
        candidates.append(RecallCandidate(
            turnID, plaintext,
            turnEmbedding if turnEmbedding is not None and len(turnEmbedding) == dim * 4 else None,
        ))

    return _mmrSelect(candidates, embedding)  # remove redundancy, widen diversity

def _mmrSelect(candidates: list[RecallCandidate], prompt: np.ndarray | None) -> list[Recall]:
    recall: list[Recall] = []
    selected: list[int] = []
    skipped: set[int] = set()
    remaining = MAX_RECALL_CHARS
    
    if not candidates:
        return []

    dim = prompt.shape[0] if prompt is not None else \
        len(next((candidate.embedding for candidate in candidates if candidate.embedding is not None), b"")) // 4
        
    viableCandidates = np.zeros((len(candidates), dim), dtype="<f4")
    
    for idx, candidate in enumerate(candidates):
        if candidate.embedding is not None:
            viableCandidates[idx] = np.frombuffer(candidate.embedding, dtype="<f4")

    # relevance against the current prompt is loop-invariant; compute once per candidate
    relevance = viableCandidates @ prompt if prompt is not None else np.zeros(len(candidates))
    dotProducts = viableCandidates @ viableCandidates.T
    
    # can do selection only if current prompt can be embedded and 
    # some candidates have summary embeddings
    canSelect = prompt is not None and any(candidate.embedding is not None for candidate in candidates)
    
    remaining = MAX_RECALL_CHARS
    while True:  # worst-case time complexity: O(N^3)
        scores = MMR_LAMBDA * relevance \
            - (1 - MMR_LAMBDA) * (np.maximum(dotProducts[:, selected].max(axis=1), 0.0) if selected else 0.0)
        scores[selected] = -np.inf
        scores[list(skipped)] = -np.inf
        nextBestTurn = int(scores.argmax())
        if scores[nextBestTurn] == -np.inf:
            break
        if canSelect and scores[nextBestTurn] <= 0.0 and recall:
            break

        # update budget
        cost = len(candidates[nextBestTurn].prompt)
        if cost > remaining:
            skipped.add(nextBestTurn)
            continue
        remaining -= cost

        # hydrate selected
        recall.append(Recall(candidates[nextBestTurn].turnID, candidates[nextBestTurn].prompt))

        # keep the selected
        selected.append(nextBestTurn)

        # stop when we have MAX_RECALL_ITEMS
        if len(recall) >= MAX_RECALL_ITEMS:
            break
    return recall

def _recallMessage(recall: list[Recall]) -> Raw:
    from handlers import Message  # call-time: handlers imports pensieve at startup
    return Raw(json.encode(Message(
        role="system",
        content="Semantic search results from earlier turns in this conversation matching current prompt:\n"
            + "".join(f"- [turn {item.turnID}] {item.prompt}\n" for item in recall),
    )))
