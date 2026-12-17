"""Backfill SQL of migration 0013 (a copy lives in the migration; a test keeps them equal)."""

BACKFILL = """
INSERT INTO caso_hdr (caso_id, fuente, nur, origen)
SELECT id, split_part(codice_expediente, ':', 1),
       substr(codice_expediente, position(':' in codice_expediente) + 1), 'codice'
FROM caso
WHERE codice_expediente ~ '^[^:]+:.+$'
ORDER BY created_at, id
ON CONFLICT (fuente, nur) DO NOTHING
"""
