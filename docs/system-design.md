# System Design

## Reply Generation

The agent builds a structured prompt from dataset context, conversation state, and inbound text. It first tries Groq with JSON-only output and then falls back to deterministic templates if Groq is disabled, misconfigured, or returns invalid content.

## State Model

SQLite stores the operational truth for:

- `contacts`
- `conversations`
- `message_events`
- `inbound_dedup`
- `payments`

This keeps the extracted repo portable and removes any dependency on the larger `lead_sourcer` database layer.

## Delivery Model

Outbound messages go through WhatsApp Graph API helper functions for:

- text messages
- template messages
- document delivery
- media upload

Each send is recorded with provider payloads and success flags so dry-run and production behavior share the same execution path.

## Webhook Model

The webhook server supports:

- verification challenge handling
- inbound message ingestion
- message status ingestion
- health and policy endpoints

Signature verification is enforced when `WHATSAPP_APP_SECRET` is set.
