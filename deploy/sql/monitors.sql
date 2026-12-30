-- Tables for takeoff timers, stopped flights and route alerts (docs/upstream-integrations.md).
-- Run by hand, as a database user that may create tables. The application never does this.
-- Then grant the OryxGate user SELECT, INSERT, UPDATE on both and set MONITOR_ENABLED=true.
-- if_dm_events belongs to Oryxie and is not part of this file.

CREATE TABLE IF NOT EXISTS if_schedule_monitor_state (
    schedule_id VARCHAR(64) NOT NULL PRIMARY KEY,
    monitor_type VARCHAR(16) NOT NULL,
    aircraft_id VARCHAR(64) NOT NULL,
    registration VARCHAR(32) NOT NULL,
    lifecycle VARCHAR(16) NOT NULL DEFAULT 'monitoring',
    timer_started_at DATETIME NOT NULL,
    parked_icao VARCHAR(8) NULL,
    limit_hours INT NULL,
    warning_sent_at DATETIME NULL,
    warning_attempts INT NOT NULL DEFAULT 0,
    claim_user_id VARCHAR(64) NULL,
    alert_channel_id VARCHAR(32) NULL,
    alert_message_id VARCHAR(32) NULL,
    snapshot_json TEXT NULL,
    updated_at DATETIME NOT NULL,
    KEY idx_if_schedule_monitor_type_lifecycle (monitor_type, lifecycle)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS if_aircraft_alerts (
    aircraft_id VARCHAR(64) NOT NULL PRIMARY KEY,
    registration VARCHAR(32) NOT NULL,
    status_text VARCHAR(128) NOT NULL,
    has_active_routes TINYINT(1) NOT NULL DEFAULT 0,
    route_alert_sent TINYINT(1) NOT NULL DEFAULT 1,
    updated_at DATETIME NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Optional: copy what is running now from the bot's tables. They are only read.
-- The worker closes copied rows whose flight is already over.

INSERT IGNORE INTO if_schedule_monitor_state
    (schedule_id, monitor_type, aircraft_id, registration, lifecycle, timer_started_at,
     parked_icao, limit_hours, warning_sent_at, warning_attempts, claim_user_id, snapshot_json,
     updated_at)
SELECT schedule_id, 'takeoff', aircraft_id, registration,
       IF(warning_sent = 1, 'warned', 'monitoring'), assigned_since,
       parked_icao, takeoff_limit_hours, warning_sent_at, warning_sent,
       JSON_UNQUOTE(JSON_EXTRACT(crew_json, '$[0]')),
       JSON_OBJECT('callsign', callsign, 'origin_icao', origin_icao,
                   'destination_icao', destination_icao,
                   'crew_user_ids', JSON_EXTRACT(crew_json, '$')),
       UTC_TIMESTAMP()
FROM if_ground_takeoff_monitor_state
WHERE unassigned = 0;

INSERT IGNORE INTO if_schedule_monitor_state
    (schedule_id, monitor_type, aircraft_id, registration, lifecycle, timer_started_at,
     claim_user_id, alert_channel_id, alert_message_id, snapshot_json, updated_at)
SELECT schedule_id, 'stopped', aircraft_id, registration,
       IF(lifecycle = 'claimed', 'claimed', 'monitoring'),
       COALESCE(stopped_since, UTC_TIMESTAMP()),
       claim_user_id, alert_channel_id, alert_message_id,
       JSON_OBJECT('callsign', callsign, 'origin_icao', origin_icao,
                   'destination_icao', destination_icao,
                   'crew_user_ids', JSON_EXTRACT(original_crew_json, '$')),
       UTC_TIMESTAMP()
FROM if_stopped_flight_incidents
WHERE lifecycle NOT IN ('completed', 'resolved');

INSERT IGNORE INTO if_aircraft_alerts
    (aircraft_id, registration, status_text, has_active_routes, route_alert_sent, updated_at)
SELECT s.aircraft_id, s.registration, s.status_text,
       COALESCE(r.has_active_routes, 0), COALESCE(r.alert_sent, 1), UTC_TIMESTAMP()
FROM if_aircraft_status_logs s
LEFT JOIN if_aircraft_route_availability r ON r.aircraft_id = s.aircraft_id;
