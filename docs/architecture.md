# Architecture

`whatsapp-groq-agent` is a self-contained WhatsApp sales automation service with four main runtime areas:

- a CLI and webhook entrypoint in `agent.py`
- a Groq JSON generation client used for reply synthesis and dataset idea generation
- a SQLite state store tracking contacts, conversations, message events, and payments
- filesystem-backed assets for prompts, dataset catalogs, lead exports, and metrics

The service can run in three modes:

- outbound campaign execution over lead files
- inbound webhook processing for WhatsApp replies and status callbacks
- utility flows for sample export and dataset research

## Runtime Boundaries

The agent owns conversation state, reply policy enforcement, outbound delivery, and webhook verification. It does not own:

- lead scraping
- payment capture
- CRM sync
- spreadsheet webhook hosting

Those remain external integrations or future follow-on services.
