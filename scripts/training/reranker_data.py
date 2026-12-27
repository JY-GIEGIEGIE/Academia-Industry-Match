#!/usr/bin/env python3
"""S-16 reranker data loading and feature extraction.

Reads the frozen v0.1.2 artifacts from ``AIM_DATA_DIR`` (defaults to the
repository ``data/`` directory) and builds deterministic demand-achievement
features for weak labelling, training and evaluation.

The 50 human pair labels and 20 query candidate lists are never used to build
training labels; they are exposed only for the final evaluation scripts.
"""

from __future__ import annotations

import json
import math
import os
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = Path(os.getenv("AIM_DATA_DIR", str(ROOT / "data")))
VERSION = "v0.1.2"

PROCESSED = DATA_DIR / "processed"
EVAL = DATA_DIR / "eval"

# Eight taxonomy tech-field codes in v0.1.2. They are one-hot encoded for the
# reranker so field-specific thresholds can be learned without a text model.
TECH_FIELDS = (
    "cathode_material",
    "anode_material",
    "electrolyte",
    "separator",
    "cell_system",
    "recycling",
    "flow_battery",
    "supercapacitor",
)

# Coarse material-family indicators. They are intentionally small and
# interpretable; the weak-labelled model decides how much to trust them.
MATERIAL_PATTERNS = {
    "ternary": ("三元", "ncm", "nca", "高镍", "ni-rich", "high-nickel"),
    "lfp": ("磷酸铁锂", "lfp", "lithium iron phosphate"),
    "graphite": ("石墨", "graphite"),
    "silicon": ("硅碳", "硅基", "silicon", "si-c", "siox"),
    "sulfide": ("硫化物", "sulfide", "argyrodite"),
    "oxide": ("氧化物", "oxide", "llzo"),
    "polymer": ("聚合物", "polymer", "peo"),
    "sodium": ("钠离子", "钠电", "sodium", "na-ion"),
    "separator": ("隔膜", "separator"),
    "recycling": ("回收", "再生", "recycling", "regeneration"),
    "flow": ("液流", "flow battery", "vanadium", "全钒"),
}

MATERIAL_CONFLICTS = (
    ("ternary", "lfp"),
    ("graphite", "silicon"),
    ("sulfide", "oxide"),
    ("sodium", "lithium"),
)


def _demand_text(demand: dict[str, Any]) -> str:
    return " ".join(
        [
            str(demand.get("title") or ""),
            str(demand.get("pain_point") or ""),
            str(demand.get("expected_solution") or ""),
            " ".join(
                str(m.get("name", "")) + str(m.get("value", ""))
                for m in _as_list(demand.get("technical_metrics"))
            ),
        ]
    )


def _achievement_text(
    achievement: dict[str, Any],
    label: dict[str, Any],
    profile: dict[str, Any],
) -> str:
    extraction = label.get("extraction") or {}
    return " ".join(
        [
            str(achievement.get("title_original") or ""),
            str(achievement.get("abstract_original") or "")[:3000],
            str(profile.get("text") or ""),
            str(extraction.get("material_system") or ""),
            " ".join(
                str(m.get("name", "")) + str(m.get("value", ""))
                for m in _as_list(extraction.get("key_metrics"))
                if isinstance(m, dict)
            ),
        ]
    )


def _material_tokens(text: str) -> set[str]:
    lowered = _normalize_text(text).lower()
    tokens: set[str] = set()
    for token, patterns in MATERIAL_PATTERNS.items():
        if any(pattern in lowered for pattern in patterns):
            tokens.add(token)
    return tokens


def _material_conflict(demand_tokens: set[str], ach_tokens: set[str]) -> float:
    for left, right in MATERIAL_CONFLICTS:
        if (left in demand_tokens and right in ach_tokens) or (
            right in demand_tokens and left in ach_tokens
        ):
            return 1.0
    return 0.0


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not path.exists():
        raise FileNotFoundError(path)
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def pair_key(demand_id: str, achievement_id: str) -> str:
    return f"{demand_id}|{achievement_id}"


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _normalize_text(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def _char_ngrams(text: str, n: int = 2) -> set[str]:
    """CJK/digit character n-grams; used for Chinese profile/demand overlap."""
    text = _normalize_text(text).lower()
    chars = re.findall(r"[一-鿿0-9a-z]", text)
    if len(chars) < n:
        return set()
    return {"".join(chars[i : i + n]) for i in range(len(chars) - n + 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _cosine(a: np.ndarray | None, b: np.ndarray | None) -> float:
    if a is None or b is None:
        return 0.0
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


def _parse_number(value: Any) -> float | None:
    text = _normalize_text(value).replace(",", "")
    match = re.search(r"[-+]?\d+(?:\.\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _normalize_unit(value: Any) -> str:
    text = _normalize_text(value).lower()
    text = text.split("@")[0]
    text = text.replace("μ", "u").replace("µ", "u")
    text = re.sub(r"\s+", "", text)
    return text


def _metric_operator(value: Any) -> str:
    text = _normalize_text(value)
    if any(token in text for token in (">=", "≥", "不低于", "至少")):
        return ">="
    if any(token in text for token in ("<=", "≤", "不高于", "至多")):
        return "<="
    if any(token in text for token in (">", "高于")):
        return ">"
    if any(token in text for token in ("<", "低于")):
        return "<"
    return "="


def _tag_codes(label: dict[str, Any], dimension: str) -> list[str]:
    return [
        str(tag.get("code"))
        for tag in (label.get("tags") or [])
        if tag.get("dimension") == dimension and tag.get("code")
    ]


def _primary_tech(label: dict[str, Any]) -> tuple[str | None, float | None]:
    for tag in label.get("tags") or []:
        if (
            tag.get("dimension") == "tech_field"
            and tag.get("is_primary")
            and tag.get("code")
        ):
            confidence = tag.get("confidence")
            return str(tag["code"]), (
                float(confidence) if confidence is not None else None
            )
    return None, None


def build_pair_features(
    *,
    demand: dict[str, Any],
    achievement: dict[str, Any],
    label: dict[str, Any],
    profile: dict[str, Any],
    b2: dict[str, Any] | None,
    b2_rank: int,
    n_b2: int,
    semantic_cosine: float,
    semantic_rank: int,
    n_semantic: int,
    semantic_mean: float,
    semantic_std: float,
    tfidf_sim: float,
    tfidf_rank: int,
    n_tfidf: int,
) -> dict[str, float]:
    """Compute the 74-dim hybrid reranker features for any demand/achievement pair."""
    demand_fields = {str(x) for x in _as_list(demand.get("tech_fields"))}
    demand_scenarios = {
        str(x) for x in _as_list(demand.get("application_scenarios"))
    }
    demand_coops = {str(x) for x in _as_list(demand.get("cooperation_modes"))}

    tech_codes = set(_tag_codes(label, "tech_field"))
    scenario_codes = set(_tag_codes(label, "application_scenario"))
    coop_codes = set(_tag_codes(label, "cooperation_mode"))
    primary, primary_conf = _primary_tech(label)

    field_overlap = len(tech_codes & demand_fields)
    scenario_overlap = len(scenario_codes & demand_scenarios)
    coop_overlap = len(coop_codes & demand_coops)

    extraction = label.get("extraction") or {}
    trl = extraction.get("trl")
    trl_value = float(trl) if trl is not None else math.nan
    required_trl = float(demand.get("required_trl") or 0)
    trl_gap = required_trl - trl_value if not math.isnan(trl_value) else math.nan
    trl_meets = (
        1.0 if not math.isnan(trl_value) and trl_value >= required_trl else 0.0
    )

    # B2 fields. Missing hard-filter pairs are represented as 0 / absent.
    b2_total = float(b2.get("total_score", 0.0)) if b2 else 0.0
    b2_tag = float(b2.get("tag_score", 0.0)) if b2 else 0.0
    b2_semantic = float(b2.get("semantic_score", 0.0)) if b2 else 0.0
    n_b2 = max(1, n_b2)
    n_semantic = max(1, n_semantic)
    n_tfidf = max(1, n_tfidf)

    demand_text = _demand_text(demand)
    profile_text = str(profile.get("text") or "")
    achievement_text = _achievement_text(achievement, label, profile)
    profile_sim = _jaccard(_char_ngrams(demand_text), _char_ngrams(profile_text))
    demand_materials = _material_tokens(demand_text)
    ach_materials = _material_tokens(achievement_text)
    material_match = len(demand_materials & ach_materials)
    material_conflict = _material_conflict(demand_materials, ach_materials)

    # Metric comparison by normalized units.
    demand_metrics = [
        m for m in _as_list(demand.get("technical_metrics")) if isinstance(m, dict)
    ]
    ach_metrics = [
        m for m in _as_list(extraction.get("key_metrics")) if isinstance(m, dict)
    ]
    demand_units = {_normalize_unit(m.get("unit")) for m in demand_metrics}
    ach_units = {_normalize_unit(m.get("unit")) for m in ach_metrics}
    demand_units.discard("")
    ach_units.discard("")
    metric_comparable = 0
    metric_meets = 0
    for d_metric in demand_metrics:
        d_value = _parse_number(d_metric.get("value"))
        d_unit = _normalize_unit(d_metric.get("unit"))
        if d_value is None or not d_unit:
            continue
        operator = _metric_operator(d_metric.get("value"))
        for a_metric in ach_metrics:
            if _normalize_unit(a_metric.get("unit")) != d_unit:
                continue
            a_value = _parse_number(a_metric.get("value"))
            if a_value is None:
                continue
            metric_comparable += 1
            if operator in (">=", ">") and a_value >= d_value:
                metric_meets += 1
                break
            if operator in ("<=", "<") and a_value <= d_value:
                metric_meets += 1
                break
            if operator == "=" and abs(a_value - d_value) <= max(
                1.0, abs(d_value) * 0.1
            ):
                metric_meets += 1
                break

    topic_count = len(_as_list(achievement.get("topics")))
    keyword_count = len(_as_list(achievement.get("keywords")))
    countries = _as_list(achievement.get("countries"))
    institutions = _as_list(achievement.get("institutions"))
    year = achievement.get("publication_year")
    year_value = float(year) if year is not None else math.nan
    cited = achievement.get("cited_by_count")
    cited_value = float(cited) if cited is not None else 0.0

    result: dict[str, float] = {
        # B2 baseline signals
        "b2_present": 1.0 if b2 else 0.0,
        "b2_total": b2_total,
        "b2_tag": b2_tag,
        "b2_semantic": b2_semantic,
        "b2_rank_pct": b2_rank / n_b2,
        # Dense semantic rank over all achievements (not just B2 pool)
        "semantic_cosine": semantic_cosine,
        "semantic_rank_pct": semantic_rank / n_semantic,
        "semantic_top10": 1.0 if semantic_rank < 10 else 0.0,
        "semantic_z": (
            (semantic_cosine - semantic_mean) / semantic_std
            if semantic_std > 0
            else 0.0
        ),
        "tfidf_cosine": tfidf_sim,
        "tfidf_rank_pct": tfidf_rank / n_tfidf,
        "tfidf_top10": 1.0 if tfidf_rank < 10 else 0.0,
        # Material family / hard-negative signals
        "material_match_count": float(material_match),
        "material_demand_count": float(len(demand_materials)),
        "material_ach_count": float(len(ach_materials)),
        "material_conflict": material_conflict,
        # Taxonomy overlap
        "primary_field_match": 1.0 if primary in demand_fields else 0.0,
        "secondary_field_match": (
            1.0
            if any(code in demand_fields for code in tech_codes if code != primary)
            else 0.0
        ),
        "field_overlap_count": float(field_overlap),
        "field_jaccard": _jaccard(tech_codes, demand_fields),
        "scenario_overlap_count": float(scenario_overlap),
        "scenario_jaccard": _jaccard(scenario_codes, demand_scenarios),
        "scenario_missing": 0.0 if scenario_codes else 1.0,
        "coop_overlap_count": float(coop_overlap),
        "coop_jaccard": _jaccard(coop_codes, demand_coops),
        # TRL
        "ach_trl": trl_value,
        "required_trl": required_trl,
        "trl_gap": trl_gap,
        "trl_meets": trl_meets,
        "trl_missing": 1.0 if math.isnan(trl_value) else 0.0,
        "trl_confidence": float(extraction.get("trl_confidence") or 0.0),
        # Text / semantics
        "profile_char_jaccard": profile_sim,
        "abstract_len": float(len(str(achievement.get("abstract_original") or ""))),
        "profile_len": float(len(profile_text)),
        "demand_text_len": float(len(demand_text)),
        # Metrics
        "demand_metric_count": float(len(demand_metrics)),
        "ach_metric_count": float(len(ach_metrics)),
        "metric_unit_overlap": float(len(demand_units & ach_units)),
        "metric_comparable": float(metric_comparable),
        "metric_meets": float(metric_meets),
        "metric_meets_ratio": (
            metric_meets / metric_comparable if metric_comparable else 0.0
        ),
        # Metadata
        "publication_year": year_value,
        "age": 2026.0 - year_value if not math.isnan(year_value) else math.nan,
        "cited_log": math.log1p(max(0.0, cited_value)),
        "topic_count": float(topic_count),
        "keyword_count": float(keyword_count),
        "country_count": float(len(countries)),
        "institution_count": float(len(institutions)),
        "is_simulated_ach": 1.0 if achievement.get("is_simulated") else 0.0,
        "is_simulated_demand": 1.0 if demand.get("is_simulated") else 0.0,
        "type_article": 1.0 if achievement.get("type") == "article" else 0.0,
        "type_review": 1.0 if achievement.get("type") == "review" else 0.0,
        "type_preprint": 1.0 if achievement.get("type") == "preprint" else 0.0,
        "type_patent": 1.0 if achievement.get("type") == "patent" else 0.0,
        "has_doi": 1.0 if achievement.get("doi") else 0.0,
        # Tag density / confidence
        "tag_count": float(len(label.get("tags") or [])),
        "tech_tag_count": float(len(tech_codes)),
        "primary_conf": float(primary_conf or 0.0),
    }
    for field in TECH_FIELDS:
        result[f"demand_field_{field}"] = 1.0 if field in demand_fields else 0.0
        result[f"ach_primary_{field}"] = 1.0 if primary == field else 0.0
    return result


@dataclass
class Dataset:
    demands: dict[str, dict[str, Any]]
    achievements: dict[str, dict[str, Any]]
    labels: dict[str, dict[str, Any]]
    profiles: dict[str, dict[str, Any]]
    ach_vectors: dict[str, np.ndarray]
    demand_vectors: dict[str, np.ndarray]
    b2: dict[str, dict[str, Any]]
    b2_by_demand: dict[str, list[dict[str, Any]]]
    b2_rank: dict[str, int]
    semantic_rank: dict[str, int]
    semantic_n: dict[str, int]
    semantic_mean: dict[str, float]
    semantic_std: dict[str, float]
    tfidf_sim: dict[str, float]
    tfidf_rank: dict[str, int]
    tfidf_n: dict[str, int]
    pairs: list[dict[str, Any]]
    queries: list[dict[str, Any]]
    pair_test_keys: set[str]
    query_pair_keys: set[str]
    tfidf_vectorizer: Any = None
    ach_tfidf: Any = None
    ach_tfidf_ids: tuple[str, ...] = ()
    demand_tfidf: Any = None
    demand_tfidf_ids: tuple[str, ...] = ()

    def b2_row(self, demand_id: str, achievement_id: str) -> dict[str, Any] | None:
        return self.b2.get(pair_key(demand_id, achievement_id))

    def features(self, demand_id: str, achievement_id: str) -> dict[str, float]:
        key = pair_key(demand_id, achievement_id)
        return build_pair_features(
            demand=self.demands[demand_id],
            achievement=self.achievements[achievement_id],
            label=self.labels[achievement_id],
            profile=self.profiles.get(achievement_id) or {},
            b2=self.b2_row(demand_id, achievement_id),
            b2_rank=self.b2_rank.get(key, 999),
            n_b2=max(1, len(self.b2_by_demand.get(demand_id, []))),
            semantic_cosine=_cosine(
                self.demand_vectors.get(demand_id),
                self.ach_vectors.get(achievement_id),
            ),
            semantic_rank=self.semantic_rank.get(key, 999),
            n_semantic=max(1, self.semantic_n.get(demand_id, 1)),
            semantic_mean=self.semantic_mean.get(demand_id, 0.0),
            semantic_std=self.semantic_std.get(demand_id, 0.0),
            tfidf_sim=self.tfidf_sim.get(key, 0.0),
            tfidf_rank=self.tfidf_rank.get(key, 999),
            n_tfidf=max(1, self.tfidf_n.get(demand_id, 1)),
        )

    def dynamic_features(
        self,
        *,
        demand: dict[str, Any],
        achievement: dict[str, Any],
        label: dict[str, Any],
        profile: dict[str, Any],
        b2: dict[str, Any] | None,
        b2_rank: int,
        n_b2: int,
        semantic_cosine: float,
        semantic_rank: int,
        n_semantic: int,
        semantic_mean: float,
        semantic_std: float,
        tfidf_sim: float,
        tfidf_rank: int,
        n_tfidf: int,
    ) -> dict[str, float]:
        return build_pair_features(
            demand=demand,
            achievement=achievement,
            label=label,
            profile=profile,
            b2=b2,
            b2_rank=b2_rank,
            n_b2=n_b2,
            semantic_cosine=semantic_cosine,
            semantic_rank=semantic_rank,
            n_semantic=n_semantic,
            semantic_mean=semantic_mean,
            semantic_std=semantic_std,
            tfidf_sim=tfidf_sim,
            tfidf_rank=tfidf_rank,
            n_tfidf=n_tfidf,
        )


def load_dataset(data_dir: Path | None = None) -> Dataset:
    global DATA_DIR, PROCESSED, EVAL
    if data_dir is not None:
        DATA_DIR = Path(data_dir)
        PROCESSED = DATA_DIR / "processed"
        EVAL = DATA_DIR / "eval"

    demands_list = read_jsonl(PROCESSED / f"demands_{VERSION}.jsonl")
    achievements_list = read_jsonl(PROCESSED / f"achievements_clean_{VERSION}.jsonl")
    labels_list = read_jsonl(PROCESSED / f"achievements_labeled_{VERSION}.jsonl")
    profiles_list = read_jsonl(PROCESSED / f"capability_profiles_{VERSION}.jsonl")
    embeddings_list = read_jsonl(PROCESSED / f"embeddings_{VERSION}.jsonl")
    b2_path = PROCESSED / f"matches_b2_{VERSION}.jsonl"
    b2_list = read_jsonl(b2_path) if b2_path.exists() else []
    pairs_path = EVAL / f"pair_labels_{VERSION}.jsonl"
    pairs = read_jsonl(pairs_path) if pairs_path.exists() else []
    queries_path = EVAL / f"retrieval_queries_{VERSION}.jsonl"
    queries = read_jsonl(queries_path) if queries_path.exists() else []

    demands = {str(d["demand_id"]): d for d in demands_list}
    achievements = {str(a["achievement_id"]): a for a in achievements_list}
    labels = {str(x["achievement_id"]): x for x in labels_list}
    profiles = {str(x["achievement_id"]): x for x in profiles_list}

    ach_vectors: dict[str, np.ndarray] = {}
    demand_vectors: dict[str, np.ndarray] = {}
    for row in embeddings_list:
        object_type = row.get("object_type")
        object_id = str(row.get("object_id"))
        vector = row.get("vector")
        if not isinstance(vector, list):
            continue
        array = np.asarray(vector, dtype=np.float32)
        if object_type == "achievement":
            ach_vectors[object_id] = array
        elif object_type == "demand":
            demand_vectors[object_id] = array

    b2: dict[str, dict[str, Any]] = {}
    b2_by_demand: dict[str, list[dict[str, Any]]] = {}
    for row in b2_list:
        key = pair_key(str(row["demand_id"]), str(row["achievement_id"]))
        b2[key] = row
        b2_by_demand.setdefault(str(row["demand_id"]), []).append(row)
    for rows in b2_by_demand.values():
        rows.sort(key=lambda r: (-float(r["total_score"]), str(r["achievement_id"])))

    b2_rank: dict[str, int] = {}
    for demand_id, rows in b2_by_demand.items():
        for rank, row in enumerate(rows):
            b2_rank[pair_key(demand_id, str(row["achievement_id"]))] = rank

    # Semantic rank over all 300 achievements, independent of the B2 hard
    # filter. This is the main signal for cross-field / secondary-field pairs.
    semantic_rank: dict[str, int] = {}
    semantic_n: dict[str, int] = {}
    semantic_mean: dict[str, float] = {}
    semantic_std: dict[str, float] = {}
    for demand_id, demand_vector in demand_vectors.items():
        scores = {
            achievement_id: _cosine(demand_vector, achievement_vector)
            for achievement_id, achievement_vector in ach_vectors.items()
        }
        ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        for rank, (achievement_id, _) in enumerate(ordered):
            semantic_rank[pair_key(demand_id, achievement_id)] = rank
        values = list(scores.values())
        semantic_n[demand_id] = len(values)
        mean = float(np.mean(values)) if values else 0.0
        std = float(np.std(values)) if values else 0.0
        semantic_mean[demand_id] = mean
        semantic_std[demand_id] = std

    # Character n-gram TF-IDF over demand text and achievement text (profile,
    # title, abstract, material system, metrics). This complements the frozen
    # embedding vectors and is robust to short/vocabulary-mismatched pairs.
    demand_ids = sorted(demands)
    achievement_ids = sorted(achievements)
    demand_texts = [_demand_text(demands[did]) for did in demand_ids]
    ach_texts = [
        _achievement_text(achievements[aid], labels[aid], profiles.get(aid, {}))
        for aid in achievement_ids
    ]
    vectorizer = TfidfVectorizer(
        analyzer="char",
        ngram_range=(2, 3),
        min_df=2,
        max_features=30000,
        sublinear_tf=True,
    )
    matrix = vectorizer.fit_transform(demand_texts + ach_texts)
    demand_matrix = matrix[: len(demand_ids)]
    ach_matrix = matrix[len(demand_ids) :]
    similarity = (demand_matrix @ ach_matrix.T).toarray()
    tfidf_sim: dict[str, float] = {}
    tfidf_rank: dict[str, int] = {}
    tfidf_n: dict[str, int] = {}
    for row_index, demand_id in enumerate(demand_ids):
        scores = {
            achievement_id: float(similarity[row_index, col_index])
            for col_index, achievement_id in enumerate(achievement_ids)
        }
        ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        for rank, (achievement_id, score) in enumerate(ordered):
            key = pair_key(demand_id, achievement_id)
            tfidf_sim[key] = score
            tfidf_rank[key] = rank
        tfidf_n[demand_id] = len(scores)

    pair_test_keys = {
        pair_key(str(p["demand_id"]), str(p["achievement_id"])) for p in pairs
    }
    query_by_id = {str(q["query_id"]): q for q in queries}
    query_pair_keys: set[str] = set()
    for query_id, demand_id in _query_demand_map(queries).items():
        query = query_by_id.get(query_id)
        if not query:
            continue
        for achievement_id in query.get("candidate_achievement_ids") or []:
            query_pair_keys.add(pair_key(demand_id, str(achievement_id)))

    return Dataset(
        demands=demands,
        achievements=achievements,
        labels=labels,
        profiles=profiles,
        ach_vectors=ach_vectors,
        demand_vectors=demand_vectors,
        b2=b2,
        b2_by_demand=b2_by_demand,
        b2_rank=b2_rank,
        semantic_rank=semantic_rank,
        semantic_n=semantic_n,
        semantic_mean=semantic_mean,
        semantic_std=semantic_std,
        tfidf_sim=tfidf_sim,
        tfidf_rank=tfidf_rank,
        tfidf_n=tfidf_n,
        pairs=pairs,
        queries=queries,
        pair_test_keys=pair_test_keys,
        query_pair_keys=query_pair_keys,
        tfidf_vectorizer=vectorizer,
        ach_tfidf=ach_matrix,
        ach_tfidf_ids=tuple(achievement_ids),
        demand_tfidf=demand_matrix,
        demand_tfidf_ids=tuple(demand_ids),
    )


def _query_demand_map(queries: list[dict[str, Any]]) -> dict[str, str]:
    """Map q01-q10 to their demand; q11-q20 reuse q01-q10's demand.

    The annotator notes contain ``dem_XXX`` for q01-q10 and ``qXX`` for the
    English mirror queries. We keep the mapping deterministic and reject
    queries we cannot map, instead of guessing from candidate lists.
    """
    direct: dict[str, str] = {}
    for query in queries:
        qid = str(query.get("query_id"))
        match = re.search(r"dem[_-]?(\d{3})", str(query.get("notes") or ""))
        if match:
            direct[qid] = f"dem_{match.group(1)}"
    for query in queries:
        qid = str(query.get("query_id"))
        if qid in direct:
            continue
        match = re.search(r"q(\d{2})", str(query.get("notes") or ""))
        if match:
            source = f"q{match.group(1)}"
            if source in direct:
                direct[qid] = direct[source]
    return direct


def map_queries_to_demands(queries: list[dict[str, Any]]) -> dict[str, str]:
    return _query_demand_map(queries)


def test_exclusion_keys(dataset: Dataset) -> set[str]:
    return dataset.pair_test_keys | dataset.query_pair_keys


def sample_weak_candidates(
    dataset: Dataset,
    per_demand: int = 13,
    seed: int = 20261129,
) -> list[dict[str, Any]]:
    """Sample demand-achievement pairs for weak labelling.

    Slots per demand: top/mid/next B2 ranks, bottom B2, 2 secondary-tech-field
    candidates and 3 cross-field candidates. Secondary/cross candidates are
    selected by semantic rank (best first), not at random, so the weak labels
    cover the cross-field positives the B2 hard filter misses. Test and query
    pairs are excluded so human labels never enter the weak training set.
    """
    import random

    rng = random.Random(seed)
    excluded = test_exclusion_keys(dataset)
    all_achievement_ids = sorted(dataset.achievements)
    rows: list[dict[str, Any]] = []

    for demand_id in sorted(dataset.demands):
        demand = dataset.demands[demand_id]
        demand_fields = {str(x) for x in _as_list(demand.get("tech_fields"))}
        candidates: list[tuple[str, str]] = []
        seen: set[str] = set()

        def add(
            achievement_id: str,
            slot: str,
            seen: set[str] = seen,
            candidates: list[tuple[str, str]] = candidates,
        ) -> None:
            if achievement_id not in seen:
                seen.add(achievement_id)
                candidates.append((achievement_id, slot))

        b2_rows = dataset.b2_by_demand.get(demand_id, [])
        if b2_rows:
            indexes = list(range(min(3, len(b2_rows))))
            indexes += list(range(3, min(6, len(b2_rows))))
            indexes += list(range(6, min(9, len(b2_rows))))
            indexes += list(range(max(0, len(b2_rows) - 2), len(b2_rows)))
            indexes = list(dict.fromkeys(indexes))
            for index in indexes:
                add(str(b2_rows[index]["achievement_id"]), "b2")

        secondary = []
        cross = []
        for achievement_id in all_achievement_ids:
            if achievement_id in seen:
                continue
            label = dataset.labels[achievement_id]
            primary, _ = _primary_tech(label)
            tech_codes = set(_tag_codes(label, "tech_field"))
            if primary in demand_fields:
                continue
            if tech_codes & demand_fields:
                secondary.append(achievement_id)
            else:
                cross.append(achievement_id)
        secondary.sort(
            key=lambda aid: (
                dataset.semantic_rank.get(pair_key(demand_id, aid), 999),
                aid,
            )
        )
        cross.sort(
            key=lambda aid: (
                dataset.semantic_rank.get(pair_key(demand_id, aid), 999),
                aid,
            )
        )
        for achievement_id in secondary[:2]:
            add(achievement_id, "secondary")
        for achievement_id in cross[:3]:
            add(achievement_id, "cross")

        # Fill any shortfall with random non-test achievements.
        if len(candidates) < per_demand:
            pool = [aid for aid in all_achievement_ids if aid not in seen]
            rng.shuffle(pool)
            for achievement_id in pool[: per_demand - len(candidates)]:
                add(achievement_id, "random")

        for achievement_id, slot in candidates[:per_demand]:
            key = pair_key(demand_id, achievement_id)
            if key in excluded:
                continue
            rows.append(
                {
                    "demand_id": demand_id,
                    "achievement_id": achievement_id,
                    "slot": slot,
                }
            )
    return rows


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--sample", type=int, default=0)
    args = parser.parse_args()
    ds = load_dataset(Path(args.data_dir) if args.data_dir else None)
    print(
        f"demands={len(ds.demands)} achievements={len(ds.achievements)} "
        f"b2={len(ds.b2)} pairs={len(ds.pairs)} queries={len(ds.queries)}"
    )
    if args.sample:
        sample = sample_weak_candidates(ds)
        print(f"weak candidates={len(sample)}")
        for row in sample[: args.sample]:
            feats = ds.features(row["demand_id"], row["achievement_id"])
            print(
                row,
                {
                    k: round(v, 3) if isinstance(v, float) else v
                    for k, v in feats.items()
                },
            )
