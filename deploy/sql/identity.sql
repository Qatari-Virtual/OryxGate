-- Tables for the sign-in service (docs/identity-service-spec.md).
-- Run by hand, as a database user that may create tables. The application never does this.

CREATE TABLE IF NOT EXISTS auth_sessions (
    session_hash CHAR(64) NOT NULL PRIMARY KEY,
    pilot_id INT NOT NULL,
    password_fingerprint CHAR(64) NOT NULL,
    auth_time DATETIME NOT NULL,
    expires_at DATETIME NOT NULL,
    KEY idx_auth_sessions_expires (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS auth_codes (
    code_hash CHAR(64) NOT NULL PRIMARY KEY,
    client_id VARCHAR(100) NOT NULL,
    pilot_id INT NOT NULL,
    redirect_uri VARCHAR(500) NOT NULL,
    code_challenge VARCHAR(128) NOT NULL,
    nonce VARCHAR(255) NULL,
    scope VARCHAR(255) NOT NULL,
    auth_time DATETIME NOT NULL,
    expires_at DATETIME NOT NULL,
    used_at DATETIME NULL,
    KEY idx_auth_codes_expires (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
