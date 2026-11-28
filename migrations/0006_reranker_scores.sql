BEGIN;

-- S-16: optional reranker scores stored next to B2/P1 scores.
-- total_score remains the B2/P1 score; reranker_score is NULL when disabled
-- or not backfilled. API ranking=reranker selects reranker_score.

ALTER TABLE match_score
    ADD COLUMN IF NOT EXISTS reranker_score DOUBLE PRECISION;

ALTER TABLE match_score
    ADD COLUMN IF NOT EXISTS reranker_model TEXT;

ALTER TABLE match_score
    ADD COLUMN IF NOT EXISTS reranker_version TEXT;

ALTER TABLE match_score
    DROP CONSTRAINT IF EXISTS match_score_reranker_score_check;

ALTER TABLE match_score
    ADD CONSTRAINT match_score_reranker_score_check
    CHECK (
        reranker_score IS NULL
        OR (reranker_score >= 0 AND reranker_score <= 100)
    );

CREATE INDEX IF NOT EXISTS ix_match_score_demand_reranker
    ON match_score (demand_id, reranker_score DESC)
    WHERE reranker_score IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_match_score_achievement_reranker
    ON match_score (achievement_id, reranker_score DESC)
    WHERE reranker_score IS NOT NULL;

COMMIT;
