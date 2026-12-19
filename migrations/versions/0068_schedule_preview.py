"""Rebuild pending display facts from frozen drafts and their creation receipts."""

from alembic import op

from migrations.task_lock_order import lock_task_tables

revision = "0068"
down_revision = "0067"
branch_labels = None
depends_on = None


def upgrade() -> None:
    lock_task_tables()
    op.execute("""
        WITH pending AS (
            SELECT id, tenant_id, (preview_json - 'when' - 'push_target_label') ||
                jsonb_build_object(
                    'effective_name', COALESCE(NULLIF(payload_json->>'name', ''),
                        left(trim(payload_json->>'instruction'), 160)),
                    'recurrence', payload_json->'recurrence',
                    'destination', jsonb_build_object(
                        'kind', CASE WHEN payload_json #>> '{delivery,intent}' = 'NONE'
                                      THEN 'NONE' ELSE 'OTHER' END,
                        'channel', payload_json #>> '{delivery,route,channel}', 'label', NULL)
                ) AS preview
            FROM task.task_schedule_draft
            WHERE status='PENDING' AND NOT is_deleted AND expires_at > now()
                AND NOT (preview_json ? 'destination')
        ), updated AS (
            UPDATE task.task_schedule_draft d SET preview_json=p.preview
            FROM pending p WHERE p.id=d.id AND d.tenant_id=p.tenant_id
            RETURNING d.id, d.tenant_id, d.preview_json
        )
        UPDATE task.task_submission s
        SET response_json=jsonb_set(s.response_json, '{preview}', d.preview_json)
        FROM updated d WHERE s.schedule_draft_id=d.id AND s.tenant_id=d.tenant_id
            AND NOT s.is_deleted AND s.response_json ? 'preview'
    """)


def downgrade() -> None:
    """Keep safe display facts. External identifiers cannot be restored to a label."""
