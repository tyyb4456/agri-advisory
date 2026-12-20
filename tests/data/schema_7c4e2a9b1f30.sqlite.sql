-- The schema at revision 7c4e2a9b1f30 (Phase 3), as SQLite DDL. Generated from the
-- models before Phase 4 changed them. Used by tests/test_migrations.py.

CREATE TABLE farmers (
	id UUID NOT NULL, 
	phone_number VARCHAR(20) NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	village VARCHAR(100), 
	district VARCHAR(100), 
	preferred_language VARCHAR(10) NOT NULL, 
	crop_profile JSON, 
	is_active BOOLEAN NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (phone_number)
);

CREATE INDEX ix_farmers_is_active ON farmers (is_active);

CREATE INDEX ix_farmers_district ON farmers (district);

CREATE TABLE users (
	id UUID NOT NULL, 
	email VARCHAR(255) NOT NULL, 
	phone_number VARCHAR(20), 
	hashed_password VARCHAR(255) NOT NULL, 
	role VARCHAR(16) NOT NULL, 
	is_active BOOLEAN NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (email), 
	UNIQUE (phone_number)
);

CREATE TABLE whatsapp_messages (
	id INTEGER NOT NULL, 
	message_id VARCHAR(100) NOT NULL, 
	phone VARCHAR(20) NOT NULL, 
	kind VARCHAR(20) NOT NULL, 
	text TEXT, 
	image_url TEXT, 
	latitude FLOAT, 
	longitude FLOAT, 
	sent_at DATETIME NOT NULL, 
	status VARCHAR(10) NOT NULL, 
	agent_attempts INTEGER NOT NULL, 
	send_attempts INTEGER NOT NULL, 
	next_attempt_at DATETIME, 
	processing_started_at DATETIME, 
	reply_kind VARCHAR(20), 
	reply_text TEXT, 
	reply_sent_at DATETIME, 
	reply_wamid VARCHAR(100), 
	error TEXT, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (message_id)
);

CREATE INDEX ix_whatsapp_messages_phone_status ON whatsapp_messages (phone, status);

CREATE INDEX ix_whatsapp_messages_reply_wamid ON whatsapp_messages (reply_wamid);

CREATE INDEX ix_whatsapp_messages_status_updated_at ON whatsapp_messages (status, updated_at);

CREATE TABLE advisory_requests (
	id UUID NOT NULL, 
	farmer_phone VARCHAR(20) NOT NULL, 
	message_id VARCHAR(100), 
	query_text TEXT, 
	image_url TEXT, 
	image_b64 TEXT, 
	image_media_type VARCHAR(50), 
	response_text TEXT, 
	status VARCHAR(10) NOT NULL, 
	channel VARCHAR(20) NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	processing_started_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(farmer_phone) REFERENCES farmers (phone_number) ON DELETE CASCADE, 
	UNIQUE (message_id)
);

CREATE INDEX ix_advisory_farmer_phone ON advisory_requests (farmer_phone);

CREATE INDEX ix_advisory_farmer_phone_status ON advisory_requests (farmer_phone, status);

CREATE INDEX ix_advisory_status ON advisory_requests (status);

CREATE INDEX ix_advisory_created_at ON advisory_requests (created_at);

CREATE INDEX ix_advisory_status_updated_at ON advisory_requests (status, updated_at);

CREATE TABLE fields (
	id UUID NOT NULL, 
	farmer_phone VARCHAR(20) NOT NULL, 
	name VARCHAR(100) NOT NULL, 
	crop_type VARCHAR(50) NOT NULL, 
	area_ha FLOAT, 
	latitude FLOAT, 
	longitude FLOAT, 
	soil_type VARCHAR(50), 
	irrigation_method VARCHAR(50), 
	ndvi_score FLOAT, 
	ndvi_updated_at DATETIME, 
	extra_data JSON, 
	is_active BOOLEAN NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(farmer_phone) REFERENCES farmers (phone_number) ON DELETE CASCADE
);

CREATE INDEX ix_fields_lat_lng ON fields (latitude, longitude);

CREATE INDEX ix_fields_farmer_phone_active ON fields (farmer_phone, is_active);

CREATE INDEX ix_fields_ndvi_score ON fields (ndvi_score);

CREATE INDEX ix_fields_farmer_phone ON fields (farmer_phone);

CREATE TABLE detections (
	id UUID NOT NULL, 
	advisory_request_id UUID, 
	farmer_phone VARCHAR(20) NOT NULL, 
	image_url TEXT NOT NULL, 
	image_media_type VARCHAR(50) NOT NULL, 
	predicted_class VARCHAR(100), 
	confidence FLOAT, 
	severity VARCHAR(20), 
	has_disease BOOLEAN, 
	raw_diagnosis JSON, 
	treatment_plan JSON, 
	channel VARCHAR(20) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(advisory_request_id) REFERENCES advisory_requests (id) ON DELETE SET NULL, 
	FOREIGN KEY(farmer_phone) REFERENCES farmers (phone_number) ON DELETE CASCADE
);

CREATE INDEX ix_detections_predicted_class ON detections (predicted_class);

CREATE INDEX ix_detections_created_at ON detections (created_at);

CREATE INDEX ix_detections_farmer_phone ON detections (farmer_phone);
