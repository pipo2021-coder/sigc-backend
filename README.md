# SIGC Backend

Backend for an early-warning and case-management system for social conflicts in Bolivia.
It reads from several institutional data sources, uses LLM agents to classify and relate
cases, and keeps a human analyst in the loop: agents only create proposals, and an analyst
approves them.

## Stack

Python · FastAPI · SQLAlchemy + Alembic · PostgreSQL · LLM agents · pytest

## Structure

| Path | What it holds |
| --- | --- |
| `backend/app/agents` | LLM agents (classifier, associator, recommender, risk and others) |
| `backend/app/integrations` | Read-only connectors to external systems |
| `backend/app/services` | Business logic |
| `backend/alembic` | Database migrations |
| `backend/tests` | Test suite |

## Notes

Hostnames, credentials, internal addresses, datasets and institutional documents were
removed. Configuration comes from environment variables. This is a sanitized copy for
portfolio purposes.
