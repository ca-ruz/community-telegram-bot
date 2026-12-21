# Roster Export

The bot can publish the list of active members to a members-only website, so
that members can log in there with their Telegram account. It is off unless
configured.

## What is sent

Only the Telegram IDs of members whose roster record is active:

```json
{"telegram_ids": [123456789, 987654321]}
```

Names, plans, quantities, payment status and invoices are never sent.
Deactivating a member with `/members deactivate` removes them from the next
export.

## Configuration

Set these values in the private `.env` file and restart the service:

```dotenv
ROSTER_EXPORT_URL=https://members.example.org/roster
ROSTER_EXPORT_TOKEN=long_random_token_shared_with_the_website
ROSTER_EXPORT_INTERVAL_SECONDS=900
```

- The URL must use `https`.
- The token is sent as `Authorization: Bearer <token>`. Treat it like a
  password: keep it out of Git and out of chat.
- The roster is sent with an HTTP `PUT` shortly after startup and then every
  interval (minimum 60 seconds), so roster changes reach the website within one
  interval.

A failed export is logged as a warning and retried at the next interval. It
never interrupts reminders or payments. The journal shows
`Roster export sent: N active members.` after each successful export.
