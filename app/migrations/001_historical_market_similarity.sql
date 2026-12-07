CREATE SCHEMA IF NOT EXISTS market_research;

CREATE TABLE IF NOT EXISTS market_research.historical_market_features (
    instrument text NOT NULL,
    feature_version text NOT NULL,
    observed_at timestamptz NOT NULL,
    actual_contract text NOT NULL,
    timeframe text NOT NULL DEFAULT '5m',
    ohlcv jsonb NOT NULL,
    features jsonb NOT NULL,
    market_regime text NOT NULL,
    session text NOT NULL,
    data_quality text NOT NULL DEFAULT 'COMPLETE_OBSERVATION',
    coverage jsonb NOT NULL,
    calculated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (instrument, feature_version, observed_at)
);

CREATE TABLE IF NOT EXISTS market_research.historical_market_outcomes (
    instrument text NOT NULL,
    feature_version text NOT NULL,
    observed_at timestamptz NOT NULL,
    methodology_version text NOT NULL,
    horizons jsonb NOT NULL,
    calculated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (instrument, feature_version, observed_at, methodology_version),
    FOREIGN KEY (instrument, feature_version, observed_at)
        REFERENCES market_research.historical_market_features
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS market_research.hmse_checkpoints (
    instrument text NOT NULL,
    feature_version text NOT NULL,
    methodology_version text NOT NULL,
    day date NOT NULL,
    source_rows integer NOT NULL,
    expected_rows integer NOT NULL,
    next_due timestamptz,
    processed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (instrument, feature_version, methodology_version, day)
);

ALTER TABLE market_research.hmse_checkpoints
    ADD COLUMN IF NOT EXISTS feature_exclusions jsonb;
