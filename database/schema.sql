-- Generated from SQLAlchemy models (SQLite dialect). Re-generate with: flask --app app export-schema

CREATE TABLE users (
	id INTEGER NOT NULL, 
	username VARCHAR(40) NOT NULL, 
	email VARCHAR(120) NOT NULL, 
	full_name VARCHAR(120), 
	password_hash VARCHAR(255) NOT NULL, 
	role VARCHAR(20) NOT NULL, 
	workspace_id INTEGER, 
	prefs_json TEXT, 
	created_at DATETIME, 
	last_login_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(workspace_id) REFERENCES users (id)
);

CREATE UNIQUE INDEX ix_users_email ON users (email);

CREATE INDEX ix_users_workspace_id ON users (workspace_id);

CREATE UNIQUE INDEX ix_users_username ON users (username);

CREATE TABLE audit_log (
	id INTEGER NOT NULL, 
	owner_id INTEGER, 
	user_id INTEGER, 
	action VARCHAR(40) NOT NULL, 
	entity VARCHAR(40), 
	entity_id INTEGER, 
	detail VARCHAR(400), 
	at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE INDEX ix_audit_log_at ON audit_log (at);

CREATE INDEX ix_audit_log_owner_id ON audit_log (owner_id);

CREATE TABLE datasets (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	name VARCHAR(120) NOT NULL, 
	version VARCHAR(30) NOT NULL, 
	source_type VARCHAR(12), 
	is_synthetic BOOLEAN, 
	provenance TEXT, 
	raw_path VARCHAR(300), 
	processed_path VARCHAR(300), 
	rows_raw INTEGER, 
	rows_clean INTEGER, 
	has_shelf_life_labels BOOLEAN, 
	imported_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id)
);

CREATE INDEX ix_datasets_owner_id ON datasets (owner_id);

CREATE TABLE food_categories (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	name VARCHAR(60) NOT NULL, 
	temp_min FLOAT NOT NULL, 
	temp_max FLOAT NOT NULL, 
	hum_min FLOAT NOT NULL, 
	hum_max FLOAT NOT NULL, 
	reference_shelf_life_days INTEGER, 
	notes TEXT, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_cat_owner_name UNIQUE (owner_id, name), 
	FOREIGN KEY(owner_id) REFERENCES users (id)
);

CREATE INDEX ix_food_categories_owner_id ON food_categories (owner_id);

CREATE TABLE simulator_runs (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	run_uid VARCHAR(24) NOT NULL, 
	name VARCHAR(80), 
	scenario VARCHAR(40) NOT NULL, 
	seed INTEGER NOT NULL, 
	interval_seconds FLOAT NOT NULL, 
	duration_seconds FLOAT NOT NULL, 
	planned_ticks INTEGER NOT NULL, 
	ticks_done INTEGER, 
	readings_generated INTEGER, 
	quality_tests_json TEXT, 
	room_ids_json TEXT, 
	status VARCHAR(12), 
	started_at DATETIME, 
	ended_at DATETIME, 
	last_reading_at DATETIME, 
	source_type VARCHAR(12), 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	UNIQUE (run_uid)
);

CREATE INDEX ix_simulator_runs_owner_id ON simulator_runs (owner_id);

CREATE TABLE storage_rooms (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	code VARCHAR(20) NOT NULL, 
	name VARCHAR(80) NOT NULL, 
	description TEXT, 
	temp_min FLOAT, 
	temp_max FLOAT, 
	hum_min FLOAT, 
	hum_max FLOAT, 
	expected_interval_seconds INTEGER, 
	is_active BOOLEAN, 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_room_owner_code UNIQUE (owner_id, code), 
	FOREIGN KEY(owner_id) REFERENCES users (id)
);

CREATE INDEX ix_storage_rooms_owner_id ON storage_rooms (owner_id);

CREATE TABLE threshold_history (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	threshold_id INTEGER, 
	category_name VARCHAR(60), 
	room_code VARCHAR(20), 
	action VARCHAR(15) NOT NULL, 
	old_json TEXT, 
	new_json TEXT, 
	reason VARCHAR(240) NOT NULL, 
	editor_id INTEGER, 
	effective_from DATETIME, 
	at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(editor_id) REFERENCES users (id)
);

CREATE INDEX ix_threshold_history_owner_id ON threshold_history (owner_id);

CREATE INDEX ix_threshold_history_at ON threshold_history (at);

CREATE INDEX ix_threshold_history_threshold_id ON threshold_history (threshold_id);

CREATE TABLE whatif_scenarios (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	inputs_json TEXT NOT NULL, 
	outputs_json TEXT NOT NULL, 
	source_type VARCHAR(12), 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id)
);

CREATE INDEX ix_whatif_scenarios_owner_id ON whatif_scenarios (owner_id);

CREATE TABLE breach_states (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	room_id INTEGER NOT NULL, 
	metric VARCHAR(12) NOT NULL, 
	scope VARCHAR(24) NOT NULL, 
	direction VARCHAR(6), 
	started_at DATETIME NOT NULL, 
	last_breach_at DATETIME NOT NULL, 
	peak_deviation FLOAT, 
	in_range_streak INTEGER, 
	ended_at DATETIME, 
	active BOOLEAN, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(room_id) REFERENCES storage_rooms (id)
);

CREATE INDEX ix_breach_states_owner_id ON breach_states (owner_id);

CREATE INDEX ix_breach_states_room_id ON breach_states (room_id);

CREATE TABLE food_items (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	name VARCHAR(80) NOT NULL, 
	category_id INTEGER NOT NULL, 
	description TEXT, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(category_id) REFERENCES food_categories (id)
);

CREATE INDEX ix_food_items_owner_id ON food_items (owner_id);

CREATE TABLE model_versions (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	version_tag VARCHAR(30) NOT NULL, 
	kind VARCHAR(15), 
	algorithm VARCHAR(40) NOT NULL, 
	artifact_path VARCHAR(300) NOT NULL, 
	preprocessing_path VARCHAR(300), 
	preprocessing_version VARCHAR(20), 
	features_json TEXT, 
	dataset_id INTEGER, 
	metrics_json TEXT, 
	baseline_json TEXT, 
	status VARCHAR(12), 
	acceptance_json TEXT, 
	notes TEXT, 
	created_at DATETIME, 
	promoted_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(dataset_id) REFERENCES datasets (id)
);

CREATE INDEX ix_model_versions_owner_id ON model_versions (owner_id);

CREATE TABLE monitoring_heartbeats (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	room_id INTEGER NOT NULL, 
	last_reading_at DATETIME, 
	last_source VARCHAR(12), 
	missing_count INTEGER, 
	updated_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	UNIQUE (room_id), 
	FOREIGN KEY(room_id) REFERENCES storage_rooms (id)
);

CREATE INDEX ix_monitoring_heartbeats_owner_id ON monitoring_heartbeats (owner_id);

CREATE TABLE preprocessing_runs (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	dataset_id INTEGER NOT NULL, 
	pipeline_version VARCHAR(20) NOT NULL, 
	config_json TEXT, 
	report_json TEXT, 
	status VARCHAR(12), 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(dataset_id) REFERENCES datasets (id)
);

CREATE INDEX ix_preprocessing_runs_owner_id ON preprocessing_runs (owner_id);

CREATE TABLE sensor_readings (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	room_id INTEGER NOT NULL, 
	recorded_at DATETIME NOT NULL, 
	temperature_c FLOAT NOT NULL, 
	humidity_pct FLOAT NOT NULL, 
	source_type VARCHAR(12) NOT NULL, 
	simulator_run_id INTEGER, 
	scenario VARCHAR(40), 
	quality_flag VARCHAR(30), 
	original_value VARCHAR(40), 
	original_unit VARCHAR(4), 
	entered_by INTEGER, 
	notes VARCHAR(240), 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(room_id) REFERENCES storage_rooms (id), 
	FOREIGN KEY(simulator_run_id) REFERENCES simulator_runs (id), 
	FOREIGN KEY(entered_by) REFERENCES users (id)
);

CREATE INDEX ix_sensor_readings_simulator_run_id ON sensor_readings (simulator_run_id);

CREATE INDEX ix_reading_room_time ON sensor_readings (room_id, recorded_at);

CREATE INDEX ix_sensor_readings_owner_id ON sensor_readings (owner_id);

CREATE TABLE threshold_configs (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	category_id INTEGER NOT NULL, 
	room_id INTEGER, 
	temp_min FLOAT NOT NULL, 
	temp_max FLOAT NOT NULL, 
	hum_min FLOAT NOT NULL, 
	hum_max FLOAT NOT NULL, 
	effective_from DATETIME, 
	is_active BOOLEAN, 
	updated_by INTEGER, 
	updated_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(category_id) REFERENCES food_categories (id), 
	FOREIGN KEY(room_id) REFERENCES storage_rooms (id), 
	FOREIGN KEY(updated_by) REFERENCES users (id)
);

CREATE INDEX ix_threshold_configs_owner_id ON threshold_configs (owner_id);

CREATE TABLE food_batches (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	batch_code VARCHAR(40) NOT NULL, 
	item_id INTEGER NOT NULL, 
	room_id INTEGER NOT NULL, 
	quantity FLOAT NOT NULL, 
	unit VARCHAR(12) NOT NULL, 
	storage_date DATE NOT NULL, 
	expiry_date DATE, 
	lifecycle VARCHAR(15) NOT NULL, 
	lifecycle_at DATETIME, 
	lifecycle_note VARCHAR(200), 
	latest_class VARCHAR(20), 
	qr_token VARCHAR(64) NOT NULL, 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(item_id) REFERENCES food_items (id), 
	FOREIGN KEY(room_id) REFERENCES storage_rooms (id), 
	UNIQUE (qr_token)
);

CREATE INDEX ix_food_batches_owner_id ON food_batches (owner_id);

CREATE UNIQUE INDEX ix_food_batches_batch_code ON food_batches (batch_code);

CREATE TABLE alerts (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	alert_type VARCHAR(30) NOT NULL, 
	dedup_key VARCHAR(120) NOT NULL, 
	severity VARCHAR(10) NOT NULL, 
	title VARCHAR(160) NOT NULL, 
	message TEXT, 
	room_id INTEGER, 
	batch_id INTEGER, 
	deviation FLOAT, 
	duration_minutes FLOAT, 
	state VARCHAR(15) NOT NULL, 
	assigned_to INTEGER, 
	occurrence_count INTEGER, 
	escalation_level INTEGER, 
	first_seen DATETIME, 
	last_seen DATETIME, 
	suppressed_until DATETIME, 
	acknowledged_at DATETIME, 
	acknowledged_by INTEGER, 
	resolved_at DATETIME, 
	resolved_by INTEGER, 
	closed_at DATETIME, 
	source_type VARCHAR(12), 
	is_read BOOLEAN, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(room_id) REFERENCES storage_rooms (id), 
	FOREIGN KEY(batch_id) REFERENCES food_batches (id), 
	FOREIGN KEY(assigned_to) REFERENCES users (id), 
	FOREIGN KEY(acknowledged_by) REFERENCES users (id), 
	FOREIGN KEY(resolved_by) REFERENCES users (id)
);

CREATE INDEX ix_alerts_owner_id ON alerts (owner_id);

CREATE INDEX ix_alert_dedup ON alerts (owner_id, dedup_key);

CREATE TABLE batch_transfers (
	id INTEGER NOT NULL, 
	batch_id INTEGER NOT NULL, 
	from_room_id INTEGER, 
	to_room_id INTEGER NOT NULL, 
	user_id INTEGER, 
	note VARCHAR(200), 
	at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(batch_id) REFERENCES food_batches (id), 
	FOREIGN KEY(from_room_id) REFERENCES storage_rooms (id), 
	FOREIGN KEY(to_room_id) REFERENCES storage_rooms (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE INDEX ix_batch_transfers_batch_id ON batch_transfers (batch_id);

CREATE TABLE monitoring_events (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	room_id INTEGER, 
	batch_id INTEGER, 
	event_type VARCHAR(30) NOT NULL, 
	severity VARCHAR(10), 
	message VARCHAR(300) NOT NULL, 
	source_type VARCHAR(12), 
	at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(room_id) REFERENCES storage_rooms (id), 
	FOREIGN KEY(batch_id) REFERENCES food_batches (id)
);

CREATE INDEX ix_monitoring_events_owner_id ON monitoring_events (owner_id);

CREATE INDEX ix_monitoring_events_batch_id ON monitoring_events (batch_id);

CREATE INDEX ix_monitoring_events_at ON monitoring_events (at);

CREATE INDEX ix_monitoring_events_room_id ON monitoring_events (room_id);

CREATE TABLE shelf_life_predictions (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	batch_id INTEGER NOT NULL, 
	predicted_at DATETIME, 
	remaining_days FLOAT, 
	estimated_date DATE, 
	model_version_id INTEGER, 
	limitations VARCHAR(240), 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(batch_id) REFERENCES food_batches (id), 
	FOREIGN KEY(model_version_id) REFERENCES model_versions (id)
);

CREATE INDEX ix_shelf_life_predictions_owner_id ON shelf_life_predictions (owner_id);

CREATE INDEX ix_shelf_life_predictions_batch_id ON shelf_life_predictions (batch_id);

CREATE TABLE spoilage_predictions (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	batch_id INTEGER, 
	room_id INTEGER, 
	reading_id INTEGER, 
	predicted_at DATETIME, 
	status VARCHAR(20), 
	insufficient_reason VARCHAR(200), 
	predicted_class VARCHAR(12), 
	risk_score FLOAT, 
	confidence FLOAT, 
	confidence_note VARCHAR(120), 
	features_json TEXT, 
	factors_json TEXT, 
	source_refs_json TEXT, 
	model_version_id INTEGER, 
	preprocessing_version VARCHAR(20), 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(batch_id) REFERENCES food_batches (id), 
	FOREIGN KEY(room_id) REFERENCES storage_rooms (id), 
	FOREIGN KEY(reading_id) REFERENCES sensor_readings (id), 
	FOREIGN KEY(model_version_id) REFERENCES model_versions (id)
);

CREATE INDEX ix_spoilage_predictions_predicted_at ON spoilage_predictions (predicted_at);

CREATE INDEX ix_spoilage_predictions_owner_id ON spoilage_predictions (owner_id);

CREATE INDEX ix_spoilage_predictions_batch_id ON spoilage_predictions (batch_id);

CREATE TABLE alert_events (
	id INTEGER NOT NULL, 
	alert_id INTEGER NOT NULL, 
	event_type VARCHAR(25) NOT NULL, 
	old_state VARCHAR(15), 
	new_state VARCHAR(15), 
	user_id INTEGER, 
	note TEXT, 
	at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(alert_id) REFERENCES alerts (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
);

CREATE INDEX ix_alert_events_alert_id ON alert_events (alert_id);

CREATE TABLE notifications (
	id INTEGER NOT NULL, 
	user_id INTEGER NOT NULL, 
	alert_id INTEGER, 
	message VARCHAR(240) NOT NULL, 
	severity VARCHAR(10), 
	is_read BOOLEAN, 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id), 
	FOREIGN KEY(alert_id) REFERENCES alerts (id)
);

CREATE INDEX ix_notifications_created_at ON notifications (created_at);

CREATE INDEX ix_notifications_user_id ON notifications (user_id);

CREATE TABLE verified_outcomes (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	batch_id INTEGER NOT NULL, 
	prediction_id INTEGER, 
	outcome_class VARCHAR(12) NOT NULL, 
	inspector_id INTEGER, 
	inspected_at DATETIME, 
	notes TEXT, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES users (id), 
	FOREIGN KEY(batch_id) REFERENCES food_batches (id), 
	FOREIGN KEY(prediction_id) REFERENCES spoilage_predictions (id), 
	FOREIGN KEY(inspector_id) REFERENCES users (id)
);

CREATE INDEX ix_verified_outcomes_batch_id ON verified_outcomes (batch_id);

CREATE INDEX ix_verified_outcomes_owner_id ON verified_outcomes (owner_id);
