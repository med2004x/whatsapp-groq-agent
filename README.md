# WhatsApp Groq Agent

Standalone extraction of the WhatsApp outreach agent and Groq JSON generation flow from `lead_sourcer`.

## What It Includes
- WhatsApp Graph API send helpers
- Webhook verification and inbound handling
- SQLite-backed conversation state
- Groq-powered reply generation with deterministic fallback templates
- Dataset sample export and sample-send flow

## Diagrams
- [Architecture](docs/diagrams/architecture.mmd)
- [Request Flow](docs/diagrams/request-flow.mmd)
- [Data Flow](docs/diagrams/data-flow.mmd)
- [Full Project](docs/diagrams/full-project.mmd)

## Quick Start
```bash
copy .env.example .env
python run_agent.py run-campaign
```

## Common Commands
```bash
python run_agent.py handle-inbound --phone +15551234567 --text "send sample"
python run_agent.py run-webhook
python run_agent.py export-sample --dataset-key dental_la --rows 30 --formats csv,json
```

## Docker
```bash
docker compose up --build
```
