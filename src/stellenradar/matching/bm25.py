"""BM25 keyword scoring over active jobs."""

from __future__ import annotations

import re
import sqlite3

from ..profile import Profile

STOPWORDS = frozenset(
    [
        "aber",
        "alle",
        "als",
        "also",
        "am",
        "an",
        "auch",
        "auf",
        "aus",
        "bei",
        "bin",
        "bis",
        "bit",
        "bist",
        "da",
        "damit",
        "dann",
        "denn",
        "der",
        "den",
        "des",
        "dem",
        "die",
        "das",
        "dass",
        "doch",
        "dort",
        "du",
        "tun",
        "tut",
        "ihr",
        "war",
        "waren",
        "was",
        "wenn",
        "wer",
        "wird",
        "werde",
        "werden",
        "wie",
        "wir",
        "uns",
        "euch",
        "ihretwegen",
        "ist",
        "been",
        "being",
        "below",
        "both",
        "but",
        "can",
        "cannot",
        "could",
        "did",
        "does",
        "doing",
        "down",
        "during",
        "each",
        "few",
        "for",
        "from",
        "further",
        "had",
        "has",
        "have",
        "having",
        "her",
        "here",
        "hers",
        "him",
        "his",
        "how",
        "into",
        "its",
        "itself",
        "just",
        "me",
        "more",
        "most",
        "my",
        "no",
        "nor",
        "not",
        "now",
        "of",
        "off",
        "on",
        "once",
        "only",
        "other",
        "our",
        "out",
        "over",
        "own",
        "same",
        "she",
        "should",
        "so",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "too",
        "under",
        "until",
        "very",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "you",
        "your",
        "across",
        "about",
        "above",
        "after",
        "again",
        "against",
        "because",
        "before",
        "beneath",
        "beside",
        "between",
        "by",
        "despite",
        "except",
        "forth",
        "hence",
        "among",
        "around",
        "per",
        "via",
        "plus",
        "und",
        "oder",
        "weil",
        "durch",
        "gegen",
        "ohne",
        "sein",
        "sind",
        "hatte",
        "haben",
        "hat",
        "kann",
        "noch",
        "nur",
        "mal",
        "sehr",
        "mehr",
        "um",
        "zu",
        "im",
        "in",
        "mit",
        "nach",
        "vor",
        "über",
        "unter",
        "neben",
        "zwischen",
        "sollte",
        "könnten",
        "könnte",
        "wäre",
        "wären",
        "würde",
        "würden",
        "muss",
        "müssen",
        "soll",
        "sollen",
        "darf",
        "dürfen",
        "wollen",
        "möge",
        "bitte",
        "ca",
        "z.b",
        "bzw",
        "etc",
        "eg",
        "al",
        "teleworking",
        "homeoffice",
        "fulltime",
        "remote",
        "onsite",
        "onsiteoffice",
    ]
)

_TOKEN_RE = re.compile(r"[^\wäöüß+#.]+")
# Single-character tokens that are real skills (C, R); every other one is noise.
_KEEP_SINGLE_CHAR = frozenset({"c", "r"})


def tokenize(text: str) -> list[str]:
    text = text.casefold()
    tokens = []
    for raw in _TOKEN_RE.split(text):
        tok = raw.rstrip(".")
        if len(tok) <= 1 and tok not in _KEEP_SINGLE_CHAR:
            continue
        if tok in STOPWORDS:
            continue
        tokens.append(tok)
    return tokens


def _query_tokens(profile: Profile) -> list[str]:
    tokens: list[str] = []
    for title in profile.target_titles:
        tokens.extend(tokenize(title))
    for item in list(profile.must_have) + list(profile.nice_to_have):
        alternatives = item if isinstance(item, list) else [item]
        for alt in alternatives:
            tokens.extend(tokenize(alt))
    return tokens


# Reference document length for the BM25 length normalization: a realistic
# job description is a few hundred tokens. Normalizing against the (tiny)
# ideal-document length instead made every real description score far below
# the ideal (length penalty b*len/ideal_len exploded), inverting the LLM
# queue: title-only jobs outranked jobs with real matching descriptions.
_REFERENCE_LEN = 500


def keyword_scores(jobs: list[sqlite3.Row], profile: Profile) -> dict[int, float]:
    """BM25 keyword scores (0..100) against a fixed ideal document.

    The score orders the LLM queue (best keyword matches are assessed first) and
    is the final score only for jobs without an LLM rating.

    Normalizing to the batch max made scores drift with every new job (a
    title-only match could score 100), and rank_bm25's idf/avgdl make even
    same-corpus normalization corpus-size dependent. Instead each job is scored
    with BM25 tf-saturation (k1=1.2, b=0.75) against a fixed reference:
    avgdl = _REFERENCE_LEN (a realistic description length), idf = 1. Scores
    are independent of the batch, comparable across runs, and a document
    containing every query token at realistic density reaches ~100. Jobs
    without a description are capped at 50: title tokens alone must not clear
    the LLM gate.
    """
    if not jobs:
        return {}
    query = list(dict.fromkeys(_query_tokens(profile)))
    if not query:
        return {job["id"]: 0.0 for job in jobs}
    k1, b = 1.2, 0.75

    def saturation(tokens: list[str]) -> float:
        total = 0.0
        for tok in query:
            tf = tokens.count(tok)
            if tf:
                total += (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * len(tokens) / _REFERENCE_LEN))
        return total

    # ideal document: every query token three times (the density a perfect match has)
    ideal_score = saturation([tok for tok in query for _ in range(3)])
    if ideal_score <= 0:
        return {job["id"]: 0.0 for job in jobs}
    scores: dict[int, float] = {}
    for job in jobs:
        tokens = tokenize(job["title_norm"]) + tokenize(job["description"] or "")
        score = 100.0 * min(1.0, saturation(tokens) / ideal_score)
        if not (job["description"] or "").strip():
            score = min(score, 50.0)
        scores[job["id"]] = score
    return scores
