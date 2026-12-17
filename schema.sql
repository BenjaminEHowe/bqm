-- Run in the database created for the BQM collector.
CREATE TABLE bqms (
    id CHAR(26) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    name VARCHAR(200) NOT NULL,
    csv_url VARCHAR(2048) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    source_timezone VARCHAR(64) CHARACTER SET ascii NOT NULL,
    collect_from DATE NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE bqm_readings (
    bqm_id CHAR(26) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    sampled_at_utc DATETIME(6) NOT NULL,
    source_date DATE NOT NULL,
    sent_polls INT UNSIGNED NOT NULL,
    lost_polls INT UNSIGNED NOT NULL,
    rejected_polls INT UNSIGNED NULL,
    min_latency_ns BIGINT UNSIGNED NULL,
    avg_latency_ns BIGINT UNSIGNED NULL,
    max_latency_ns BIGINT UNSIGNED NULL,
    PRIMARY KEY (bqm_id, sampled_at_utc),
    KEY readings_by_source_date (bqm_id, source_date),
    FOREIGN KEY (bqm_id) REFERENCES bqms (id)
) ENGINE=InnoDB;

CREATE TABLE bqm_import_days (
    bqm_id CHAR(26) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    source_date DATE NOT NULL,
    sample_count SMALLINT UNSIGNED NOT NULL,
    expected_count SMALLINT UNSIGNED NOT NULL,
    archive_key VARCHAR(512) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    imported_at_utc DATETIME NOT NULL,
    PRIMARY KEY (bqm_id, source_date),
    FOREIGN KEY (bqm_id) REFERENCES bqms (id)
) ENGINE=InnoDB;
