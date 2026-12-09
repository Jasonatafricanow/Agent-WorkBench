CREATE TABLE coding_devices (
  id TEXT PRIMARY KEY,
  workspace_id TEXT NOT NULL REFERENCES workspaces(id),
  label TEXT NOT NULL,
  created_at TEXT NOT NULL,
  revoked_at TEXT,
  UNIQUE(workspace_id,id)
);
CREATE TABLE coding_device_clients (
  workspace_id TEXT NOT NULL,
  device_id TEXT NOT NULL,
  client TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  card_id TEXT NOT NULL REFERENCES tasks(id),
  assignment_id TEXT NOT NULL REFERENCES wake_events(id),
  PRIMARY KEY(device_id,client),
  UNIQUE(workspace_id,principal_id),
  FOREIGN KEY(workspace_id,device_id) REFERENCES coding_devices(workspace_id,id),
  FOREIGN KEY(workspace_id,principal_id) REFERENCES memberships(workspace_id,principal_id)
);
