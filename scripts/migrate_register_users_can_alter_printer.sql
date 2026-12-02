ALTER TABLE register_users
  ADD COLUMN can_alter_printer BOOLEAN NOT NULL DEFAULT FALSE;
