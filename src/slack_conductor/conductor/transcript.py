"""Read the native event log alongside legacy Conductor transcript rows."""

# Leave old persisted SQLite rowid cursors intact. Event offsets fit in JavaScript
# safe integers when the cursor crosses the worker protocol.
EVENT_OFFSET = 1 << 40

LEGACY_TRANSCRIPT = "SELECT rowid,* FROM session_messages WHERE session_id=?1"
EMPTY_TRANSCRIPT = """
    SELECT NULL AS rowid, NULL AS id, NULL AS session_id, NULL AS role,
           NULL AS content, NULL AS turn_id, NULL AS sent_at, NULL AS cancelled_at,
           NULL AS created_at WHERE 0
"""


def transcript_cte(tables):
    if "session_events" not in tables:
        return f"transcript AS ({LEGACY_TRANSCRIPT})"

    legacy = LEGACY_TRANSCRIPT if "session_messages" in tables else EMPTY_TRANSCRIPT
    # SQLite can push a caller's filter into the projection before the source
    # filter, so extraction must stay guarded even for invalid stored payloads.
    event_json = "CASE WHEN json_valid(e.content) THEN e.content END"
    return f"""
        legacy_transcript AS ({legacy}),
        migration_boundary AS (
            -- Conductor backfilled the old transcript into the event index. A
            -- persisted user message ID or agent payload UUID identifies its
            -- copied prefix. Legacy result rows can omit the payload UUID.
            SELECT coalesce((
                SELECT e.session_index
                FROM session_events e
                WHERE e.session_id=?1 AND e.event_type IN ('userMessage','agent')
                  AND CASE WHEN json_valid(e.content) THEN
                    CASE e.event_type
                      WHEN 'userMessage' THEN json_extract(e.content,'$.id') IN (
                        SELECT id FROM legacy_transcript WHERE role='user' AND sent_at IS NOT NULL
                      )
                      WHEN 'agent' THEN json_extract(e.content,'$.rawPayload.uuid') IN (
                        SELECT CASE WHEN json_valid(content) THEN json_extract(content,'$.uuid') END
                        FROM legacy_transcript WHERE role='assistant'
                      )
                      OR (
                        json_extract(e.content,'$.rawPayload.type')='result'
                        AND EXISTS (
                          SELECT 1 FROM legacy_transcript m
                          WHERE m.role='assistant' AND m.created_at>=e.received_at
                            AND m.turn_id=json_extract(e.content,'$.turnId')
                            AND CASE WHEN json_valid(m.content) THEN
                              json_extract(m.content,'$.type')='result'
                              AND json_extract(m.content,'$.uuid') IS NULL
                              AND json_extract(m.content,'$.subtype')
                                IS json_extract(e.content,'$.rawPayload.subtype')
                              AND json_extract(m.content,'$.result')
                                IS json_extract(e.content,'$.rawPayload.result')
                            END
                        )
                      )
                    END
                  END
                ORDER BY e.session_index DESC LIMIT 1
            ), -1) AS last_index
        ),
        latest_user_events AS (
            SELECT json_extract(content,'$.id') AS id, max(session_index) AS session_index
            FROM session_events
            WHERE session_id=?1 AND event_type='userMessage' AND reverted_at IS NULL
              AND session_index>(SELECT last_index FROM migration_boundary)
              AND CASE WHEN json_valid(content) THEN
                    json_type(content,'$.id')='text' AND json_type(content,'$.message')='text'
                  END
            GROUP BY id
        ),
        transcript AS (
            SELECT m.rowid, m.id, m.session_id, m.role, m.content, m.turn_id,
                   m.sent_at, m.cancelled_at, m.created_at
            FROM legacy_transcript m
            WHERE m.role<>'user' OR m.sent_at IS NOT NULL OR NOT EXISTS (
                SELECT 1 FROM latest_user_events e WHERE e.id=m.id
            )
            UNION ALL
            SELECT {EVENT_OFFSET} + e.session_index,
                   CASE e.event_type
                     WHEN 'userMessage' THEN json_extract({event_json},'$.id')
                     ELSE e.event_id
                   END,
                   e.session_id,
                   CASE e.event_type WHEN 'userMessage' THEN 'user' ELSE 'assistant' END,
                   CASE e.event_type
                     WHEN 'userMessage' THEN json_extract({event_json},'$.message')
                     ELSE json_extract({event_json},'$.rawPayload')
                   END,
                   json_extract({event_json},'$.turnId'),
                   CASE WHEN e.event_type='userMessage'
                        AND json_extract({event_json},'$.state')='sent' THEN e.received_at END,
                   CASE WHEN e.event_type='userMessage'
                        AND json_extract({event_json},'$.state')='cancelled' THEN e.received_at END,
                   e.received_at
            FROM session_events e
            WHERE e.session_id=?1 AND e.session_index>(SELECT last_index FROM migration_boundary)
              AND e.reverted_at IS NULL
              AND CASE e.event_type
                    WHEN 'userMessage' THEN e.session_index IN (
                        SELECT session_index FROM latest_user_events
                    )
                    WHEN 'agent' THEN CASE WHEN json_valid(e.content) THEN
                        json_type(e.content,'$.rawPayload')='object'
                    END
                  END
        )
    """
