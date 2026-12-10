import sqlite3

from stellenradar.matching.bm25 import keyword_scores
from stellenradar.profile import Profile

PROFILE = Profile(
    target_titles=["Cloud Platform Engineer"],
    must_have=["Kubernetes", "Terraform"],
)


def _row(i: int, title: str, description: str) -> sqlite3.Row:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE j (id INTEGER, title_norm TEXT, description TEXT)"
    )
    conn.execute("INSERT INTO j VALUES (?, ?, ?)", (i, title.lower(), description))
    row = conn.execute("SELECT * FROM j").fetchone()
    conn.close()
    return row


def _match_row() -> sqlite3.Row:
    return _row(
        1,
        "Cloud Platform Engineer Kubernetes Terraform",
        "Wir betreiben Kubernetes-Plattformen mit Terraform und CI/CD. " * 5,
    )


def test_score_independent_of_corpus_size():
    match = _match_row()
    alone = keyword_scores([match], PROFILE)[match["id"]]
    noisy = keyword_scores(
        [match] + [_row(i, f"Verkaufsberater {i}", f"Job {i} ohne Bezug") for i in range(2, 22)],
        PROFILE,
    )[match["id"]]
    assert alone >= 80  # long match doc pays the avgdl penalty; stable across corpora
    assert noisy >= 80
    assert abs(alone - noisy) < 1.0  # same score with 1 or 20 unrelated jobs


def test_empty_description_capped_at_50():
    title_only = _row(2, "Cloud Platform Engineer Kubernetes Terraform", "")
    score = keyword_scores([title_only], PROFILE)[title_only["id"]]
    assert score <= 50.0


def test_no_query_zero():
    empty_profile = Profile()
    row = _row(1, "Anything", "whatever")
    assert keyword_scores([row], empty_profile)[row["id"]] == 0.0


def test_empty_jobs():
    assert keyword_scores([], PROFILE) == {}


def test_repeated_query_tokens_do_not_deflate_the_score():
    base = Profile(target_titles=["Cloud Platform Engineer"], nice_to_have=["Kubernetes"])
    repeated = Profile(target_titles=["Cloud Platform Engineer Kubernetes"], nice_to_have=["Kubernetes"])
    doc = _row(1, "Cloud Platform Engineer Kubernetes", "Wir betreiben Kubernetes Plattformen. " * 4)
    deduped = Profile(target_titles=["Cloud Platform Engineer Kubernetes"])
    assert keyword_scores([doc], repeated)[1] == keyword_scores([doc], deduped)[1]
    assert keyword_scores([doc], base)[1] > 0


def test_single_letter_skills_are_scored():
    profile = Profile(nice_to_have=["C"])
    row = _row(1, "Entwickler", "Erfahrung in C")
    assert keyword_scores([row], profile)[1] > 0
