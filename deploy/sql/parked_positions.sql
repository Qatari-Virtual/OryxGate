-- Where parked aircraft were last seen (docs/fleet-fusion-engine.md section 5b).
-- Run by hand, as a database user that may create tables. The application never does this.
-- The application user needs SELECT, INSERT and UPDATE on it.

CREATE TABLE IF NOT EXISTS oryxgate_parked_positions (
    aircraft_id VARCHAR(64) NOT NULL PRIMARY KEY,
    latitude DOUBLE NOT NULL,
    longitude DOUBLE NOT NULL,
    altitude DOUBLE NOT NULL DEFAULT 0,
    heading DOUBLE NOT NULL DEFAULT 0,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
