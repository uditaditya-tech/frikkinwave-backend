-- What happened to the newest avatar upload, so that its owner can be told.
-- pending_avatar_id stays set after a rejection, until the next upload.
ALTER TABLE profiles
    ADD COLUMN pending_avatar_type   text CHECK (pending_avatar_type IN ('image/jpeg', 'image/png', 'image/webp')),
    ADD COLUMN pending_avatar_status text CHECK (pending_avatar_status IN ('uploading', 'processing', 'rejected')),
    ADD COLUMN avatar_reject_reason  text CHECK (avatar_reject_reason IN ('invalid_file', 'moderation')),
    -- Nothing has ever set pending_avatar_id before, so every row passes.
    ADD CONSTRAINT pending_avatars_are_complete CHECK (
        num_nulls(pending_avatar_id, pending_avatar_type, pending_avatar_status) IN (0, 3)
        AND (pending_avatar_status IS NOT DISTINCT FROM 'rejected') = (avatar_reject_reason IS NOT NULL)
    );
