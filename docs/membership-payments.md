# Membership Payments

This guide covers the manual membership-payment workflow. It assumes the bot is
already installed and running with a valid `.env` file.

## Configuration

Set these values in the private `.env` file:

```dotenv
PAYMENT_ADMIN_ID=telegram_user_id_for_the_payment_admin
MEMBERS_FILE=data/members.json
MEMBERSHIP_PLANS_FILE=data/membership_plans.json
PAYMENT_STATE_FILE=data/payment_state.json
MEMBERS_GROUP_ID=0
PAYMENT_REMINDER_HOUR=9
PAYMENT_ADVANCE_REMINDER_DAYS=3
PAYMENT_ADMIN_FOLLOWUP_DELAY_HOURS=2
ENABLE_PAYMENT_REMINDERS=true
PAYMENT_DELIVERY_MODE=off
PAYMENT_PILOT_MEMBER_IDS=
PAYMENT_VERIFICATION_ENABLED=false
PAYMENT_NAMED_OVERDUE_REMINDERS_ENABLED=false
PAYMENT_NWC_URI=
PAYMENT_EXCHANGE_RATE_URL=https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=mxn
PAYMENT_EXCHANGE_RATE_CACHE_FILE=data/payment_exchange_rate.json
PAYMENT_MONTHLY_EXCHANGE_RATES_FILE=data/payment_monthly_exchange_rates.json
PAYMENT_EXCHANGE_RATE_MAX_AGE_SECONDS=900
PAYMENT_EXCHANGE_RATE_TIMEOUT_SECONDS=10
PAYMENT_TEST_INVOICE_AMOUNT_SATS=100
PAYMENT_TEST_STATE_FILE=data/payment_test_state.json
PAYMENT_VERIFICATION_POLL_INTERVAL_SECONDS=300
MEMBERSHIP_INVOICE_EXCEPTION_CUTOFF=2026-12-05T00:00:00
MEMBERSHIP_INVOICE_NEW_POLICY_START=2026-12-07T00:00:00
MEMBERSHIP_INVOICE_EXCEPTION_EXPIRY_SECONDS=172800
```

The December 2026 invoice policy boundaries are local datetimes interpreted in
`COMMUNITY_TIMEZONE`. The exception cutoff defaults to Friday, December 4 at
11:59 p.m.; requests are paused until the new policy starts Monday, December 7
at midnight. The exception invoice lifetime defaults to 48 hours. These values
are temporary cutover settings and should be updated or removed after the
December transition.

### December 2026 Cutover Deployment

Before deploying the cutover, confirm `PAYMENT_MONTHLY_EXCHANGE_RATES_FILE`
contains the December 2026 rate using `/paymentrate list`. Set the three
`MEMBERSHIP_INVOICE_*` values above in the OPi's private `.env`, using the
community's local time, then restart the service. On startup, check the journal
for `Membership invoice policy=...`; it reports the selected policy, timezone,
boundaries, and active invoice lifetime without logging the NWC URI.

```bash
sudo systemctl restart community-bot.service
sudo journalctl -u community-bot.service -n 80 --no-pager \
  | grep "Membership invoice policy="
```

Before the cutoff (Saturday, December 5 at 00:00 local), the bot issues new
invoices using the saved December 1 rate and gives them a 48-hour lifetime. From
that cutoff until Monday, December 7 at midnight, new invoices are paused;
existing invoices can still be resent and retain their original amount and
expiry. At Monday midnight, the standard pricing policy and 24-hour lifetime
activate automatically. No code rollback or Monday service restart is needed
for the policy transition.
After the December cutover, remove or update these temporary settings so they
do not mislead future operators.

`TELEGRAM_ADMIN_ID` is the primary administrator. That account and
`PAYMENT_ADMIN_ID` may manage payment records. `MEMBERS_GROUP_ID` is the
fallback Telegram group for payment reminders when category-based group routing
has not been configured. Replace `0` with your group's numeric Telegram chat ID
before enabling public payment reminders.

The reminder hour uses `COMMUNITY_TIMEZONE` (default `America/Mexico_City`).
Billing-period keys continue to use UTC. The payment and member JSON files are
runtime data and must remain outside Git.

Automated payment delivery requires an explicit `PAYMENT_DELIVERY_MODE`:

- `off`: scheduled payment reminders and invoice delivery are disabled.
- `pilot`: delivery is limited to exactly one existing stable member ID in
  `PAYMENT_PILOT_MEMBER_IDS`, for example `member-001`. Group broadcasts and
  payment-administrator follow-ups are suppressed.
- `full`: normal delivery to eligible members and configured payment groups.
  Clear `PAYMENT_PILOT_MEMBER_IDS` before selecting this mode.

Missing, invalid, or inconsistent mode/allowlist settings fail closed. The
pilot allowlist must contain one existing ID; paid and inactive members still
do not receive reminders. The verifier continues reconciling invoices already
issued, since wallet lookups do not send member or group messages.

The repository includes `data/membership_plans.json.example` as a template.
Copy it to the configured runtime path and edit the plan names and MXN prices
when the community uses different plans. The plan key is the value stored on
each member record.

The advance reminder lead time defaults to three days. No `.env` change is
required when using that default; set `PAYMENT_ADVANCE_REMINDER_DAYS` only if
the lead time needs to be different. The five-day grace period and public
reminder frequency are built into the scheduler.

After each successful public reminder, the bot waits the configured number of
hours before privately notifying `PAYMENT_ADMIN_ID`. The follow-up includes a
`Revisar pagos` button that opens the authorized review screen for the same
billing period. Set the delay to `0` to send the follow-up during the same
scheduler check as the public reminder.

The bot captures the first-day MXN/BTC rate on the first day of each month in
`COMMUNITY_TIMEZONE` and stores it in
`PAYMENT_MONTHLY_EXCHANGE_RATES_FILE`. The capture job checks hourly. A primary
or payment administrator can inspect saved rates with `/paymentrate list` and
manually add a missing historical rate with
`/paymentrate set | YYYY-MM | MXN/BTC | source`. Existing snapshots cannot be
overwritten by that command. When a first-day snapshot is available, invoice
pricing compares the sats calculated from that snapshot with the current
MXN/BTC quote and charges the higher sats amount. If no first-day snapshot is
available, pricing uses the current quote alone.

## Initial Setup

1. Add the bot to the membership group.
2. Give it permission to send messages in that group.
3. Find the group chat ID and set `MEMBERS_GROUP_ID` in `.env`.
4. Set `PAYMENT_ADMIN_ID` to the Telegram user ID of the payment administrator.
5. Restart the bot and run `/status` as the primary administrator.
6. Confirm that payment reminders are enabled and the membership group is configured.

If `MEMBERS_GROUP_ID` is empty or zero, public reminders are skipped. Personal
reminders can still be enabled later when the scheduler is configured.

## Single-Member Pilot Checklist

Keep automated delivery off until the pilot is deliberately prepared. Do not
temporarily mark another member unpaid or assign an artificial plan to test the
workflow.

1. Back up `data/members.json`, `data/membership_plans.json`, and
   `data/payment_state.json` to protected storage. Verify the backup can be
   read, and do not put runtime data or `.env` in Git.
2. Confirm the selected member has explicitly consented to receive a private
   invoice. Review their active status, Telegram ID, plan, and quantity in the
   member roster. Confirm the configured plan and MXN price are correct.
3. Confirm the exchange-rate provider is reachable and its cached rate is
   within `PAYMENT_EXCHANGE_RATE_MAX_AGE_SECONDS`. Run `/paymenttest` and
   `/paymenttest status` first; leave the test unpaid through two verifier
   polls before paying it.
4. Set `PAYMENT_DELIVERY_MODE=pilot` and set
   `PAYMENT_PILOT_MEMBER_IDS` to exactly the selected stable member ID. Keep
   `PAYMENT_VERIFICATION_ENABLED=true` and the NWC URI configured privately.
5. Restart the service. Confirm `/status` and service logs show no startup
   failure. Observe the private invoice delivery; verify no payment-group or
   payment-administrator message was sent by the pilot run.
6. Confirm the saved member-period record contains the expected invoice,
   amount, pricing snapshot, and delivery history. Restart the service and
   verify the record remains intact and retries reuse the same invoice.
7. Leave the member's invoice unpaid through at least two scheduled verifier
   polls. Confirm it remains pending. Pay the invoice, then confirm the
   scheduled verifier marks only that member-period paid without a manual
   recheck. Review the persisted record after another restart.
8. For rollback, set `PAYMENT_DELIVERY_MODE=off` and restart the service.
   Preserve the payment state and investigate any uncertain invoice before
   changing its status. Do not delete invoice history to make a retry succeed.
9. To enable normal delivery, first review the pilot results and obtain
   operator approval. Clear `PAYMENT_PILOT_MEMBER_IDS`, explicitly set
   `PAYMENT_DELIVERY_MODE=full`, then restart and verify the configuration.

Changing from `pilot` to `off` does not turn on full delivery. Selecting
`full` with a non-empty pilot allowlist is invalid and suppresses delivery.

### Create One Real Member Invoice

`/memberinvoice` is a production-invoice pilot, not a low-value test. It
creates an invoice for the member's actual current-period plan and quantity,
using the current MXN/BTC rate. The member is responsible for the full quoted
amount if they pay it. Use `/paymenttest` first to test NWC connectivity with
the isolated, capped test invoice.

To prepare one real member pilot:

1. Set `PAYMENT_DELIVERY_MODE=pilot`,
   `PAYMENT_PILOT_MEMBER_IDS=<one-member-id>`, and
   `PAYMENT_VERIFICATION_ENABLED=true`. Keep the NWC URI private.
2. Confirm the allowlisted member has agreed to receive an invoice. Verify
   their active status, Telegram ID, payment-notification preference, plan,
   quantity, current-period payment status, and configured plan price.
3. As the primary or payment administrator, open a private chat with the bot
   and run:

   ```text
   /memberinvoice member-001
   ```

4. Review the member ID, billing period, plan, MXN price, and exact sats/msat
   quote. The command does not create an invoice until you confirm. The
   confirmation expires after ten minutes; if the quote changes, start again
   and review the new amount.
5. After confirmation, the bot creates or records one real invoice and sends
   it privately to that member. No payment-group or payment-administrator
   reminder is sent by this command.
6. Verify the saved invoice and delivery record with `/payments` and inspect
   the service logs without exposing the NWC URI. Leave the invoice unpaid
   through at least two verifier polls. It must remain unpaid; after the
   member actually pays, the normal verifier must mark only that member and
   period paid, then privately notify the member and configured payment
   administrators.

The command refuses non-allowlisted, inactive, paid, opted-out, or otherwise
ineligible members, and refuses a member-period with an existing pending,
unresolved, settled, or already-delivered invoice. If Telegram delivery fails
after invoice creation, the invoice remains recorded. Do not rerun the command
or create a replacement until you inspect `/payments` and reconcile the
existing invoice. Do not manually mark the member paid based only on a message,
screenshot, or claimed payment; use the verified settlement state.

After the pilot, keep delivery in `off` or `pilot` while reviewing its
results. Passing one member's test is not itself authorization to invoice
everyone. Enabling `full` delivery requires a separate operational decision:
clear the pilot allowlist, confirm member consent and all roster/pricing data,
then monitor the first scheduled delivery and verification cycle.

### Member-Requested Invoices

When invoice verification is enabled and the member has an active roster entry
with a Telegram ID, configured plan, and quantity, they can open a private chat
with the bot and send:

```text
/invoice
```

The bot identifies the member from their Telegram account and lists only their
unpaid billing periods. They choose a period, review the membership plan, MXN
price, exact sats/msat amount, exchange-rate basis, and invoice lifetime, then
confirm or cancel. A quote expires after ten minutes. The bot creates no
invoice until the member confirms. An invalid member record, paid period, or
unresolved settlement stops issuance.

For each new invoice, the bot compares the current MXN/BTC quote with the
period's saved first-day rate when available and charges the higher sats
amount. If no first-day snapshot is available, it uses the current quote alone.
The BOLT11 amount remains fixed after creation. If the bot already has a
pending invoice whose saved expiry is still in the future, `/invoice` resends
that exact invoice and does not refresh its price or expiry. A local expiry
timestamp by itself never permits a replacement. The wallet must explicitly
confirm expiry first; a replacement recalculates using the current quote and
the saved first-day snapshot, when available.

The verifier automatically creates and privately delivers a replacement after
the wallet reports `expired` for the matching payment hash. Pending, missing,
unmatched, and unknown wallet states never authorize a replacement. The member
stays unpaid, and the old invoice remains in history with a link to its
replacement. A replacement requires the billing period's saved first-day rate;
if that rate is missing, the bot does not issue an invoice. Record a missing
rate with `/paymentrate set | YYYY-MM | MXN/BTC | source` before retrying.

NIP-47 `make_invoice` has no standard idempotency key. If invoice creation times
out after the wallet may have created the invoice, the bot saves the attempt
and does not retry automatically, to avoid creating a duplicate payable
invoice. It privately alerts the payment administrators. Check the wallet for
the member/period replacement before taking action. Only after confirming that
no replacement invoice exists, an authorized administrator can run:

```text
/paymentrecover replacement <member-id> <YYYY-MM> confirm-no-invoice
```

This records the administrator confirmation and lets the next verification
cycle retry. If the wallet did create an invoice, do not release the attempt.
Instead adopt it by supplying its payment hash:

```text
/paymentrecover replacement <member-id> <YYYY-MM> adopt <payment-hash>
```

Adoption queries NWC and requires an explicit recognized wallet state, the exact
payment hash, matching saved amount, and invoice text. A pending invoice is
delivered to the member; an expired invoice becomes eligible for the next
replacement cycle. A settled response is not enough to mark the member paid:
the normal verifier still checks settlement evidence. Both actions are audited
with the administrator ID. See the
[NIP-47 specification](https://github.com/nostr-protocol/nips/blob/master/47.md#make_invoice).

During the December 2026 promotion window only, a new December invoice offers
two rate choices: the saved December 1 rate or the current live rate. The
selected basis, exact sats amount, and 48-hour expiry are shown before
confirmation. A current-rate quote is checked again when confirmed; if the
rate changed, the bot displays the updated quote and requires confirmation
again. This choice is not offered for January advance invoices or any other
billing period. A January invoice requested before January 1 uses the live quote
when the January first-day snapshot does not yet exist; the December promotion
rate is never applied to it. The active time-based invoice policy still
controls whether new requests are allowed and the invoice lifetime. Once the
January snapshot exists, the established first-day/current-rate comparison
applies. Existing invoices are always resent unchanged.

Member invoice delivery includes a QR/details message showing both rate
calculations, the amount due, their difference, and a public CoinGecko BTC/MXN
reference. The bot then sends the full Lightning invoice as a separate message
containing only the `lnbc...` string, so copying that message copies only the
invoice. If QR delivery fails, the details are sent as text followed by the
invoice-only message.

Members can request invoices for separate unpaid periods independently. Each
invoice is stored under its member and period and is reconciled by the existing
verification job. Once the wallet confirms settlement with matching invoice
identity and valid preimage, the bot marks only that period paid and sends the
usual private confirmation to the member and payment administrators. Invoice
QR codes and copyable BOLT11 strings are only sent in the member's private chat.

## Testing NWC Payment Automation

Before allowing the bot to create invoices for members, the primary
administrator can run this private test:

```text
/paymenttest
```

The bot creates one low-value invoice using the configured NWC connection and
sends it only to the primary administrator. The amount defaults to 100 sats
and values above 100 sats are rejected. The test invoice is stored in
`data/payment_test_state.json`, separate from `data/payment_state.json`.

After paying the invoice, the existing verification job checks it using NWC.
Use this command to inspect the current result:

```text
/paymenttest status
```

The bot sends private success messages only after settlement is verified. The
raw wallet lookup must explicitly report `state=settled`, match the exact
payment hash, and include a preimage whose SHA-256 matches that hash. A missing,
empty, or unknown state remains unresolved even if `settled_at`, a preimage, or
the SDK's derived `paid` flag is present. An explicit `pending` state is never
treated as paid, and an explicit `expired` state is never treated as settled.
When the wallet explicitly reports a settled invoice, a difference in the
returned amount does not block confirmation: the matching payment hash and
valid preimage are still required. Leave the test invoice unpaid through at
least two verification polls and confirm it remains unresolved before paying
it. See [the payment test guide](payment-test.md).

### Recovering a False Settlement

Use recovery only after independently confirming that the member-period is
unpaid. Keep payment verification and automated delivery disabled while
reviewing affected records. In a private chat with the bot, a primary or
payment administrator can run:

```text
/paymentrecover member-007 2026-11 confirm-unpaid
```

The command only proceeds when exactly one invoice for that member-period is
marked settled. It restores the member-period to unpaid and the invoice to
`unmatched`, preserves the invoice and recovery audit history, suppresses
unsent settlement notices, and keeps the invoice blocked from replacement
until the wallet explicitly confirms expiry. Notices already delivered cannot
be recalled. Review each affected member-period individually; the command does
not infer that other settled records are false.

The private confirmation identifies the member by display name and member ID
(or `Sin nombre` when no name is configured), shows the billing period and the
membership/invoice state transitions, and reports how many pending notices were
suppressed. It does not include invoice text, payment hashes, or preimages.

An unresolved response continues to leave the invoice unpaid. Only a later
explicit `state=settled` response with the matching hash and valid preimage can
mark it paid and create new settlement notices. Do not delete invoice history,
manually create a replacement, or re-enable broad automation before reviewing
all affected records.

A successful test does not mark any real member or billing period as paid, does
not send a group message, and does not trigger member reminders. It only
confirms invoice creation, payment lookup, settlement proof, and expiry
handling. Keep the NWC URI private during the test.

When a real membership invoice settles, the bot sends a private confirmation
to the member and private alerts to the configured primary and payment
administrators. The member message confirms the billing period. Administrator
messages include the member identity, period, and recorded invoice amount.
Successful recipient deliveries are recorded separately so a failed notice
can be retried without resending notices already recorded as delivered.

Private membership reminders include a QR code for each generated Lightning
invoice. The QR caption includes the billing period, amount, expiration, and
the full copyable invoice. If QR generation or Telegram photo delivery fails,
the bot sends the invoice as text instead. Invoice QR codes and BOLT11 strings
are sent only in private member chats and are never included in public group
reminders.

## Managing Members

The primary administrator or payment administrator can use `/members`:

```text
/members list
/members add | Name | Telegram ID
/members add | Name | Telegram ID | Plan | Quantity
/members update | member-id | Name | Telegram ID
/members update | member-id | Name | Telegram ID | Plan | Quantity
/members deactivate | member-id
```

The bot assigns IDs such as `member-001`. A member must have a valid Telegram
ID to receive private reminders. Deactivating a member excludes them from new
payment reminders without deleting their historical roster record.

## Reviewing Payments

Run:

```text
/payments
```

The bot shows the available billing periods and separates paid members from
pending members for the selected period. Each member has a button to toggle
their payment status. A follow-up button opens the period that caused that
follow-up, even if a newer period is already active.

Marking a member as paid records the UTC timestamp and stops future reminders
for that member. Marking them pending clears the payment timestamp and makes
them eligible for a later due stage.

## Reminder Schedule

All reminders are evaluated at the configured local hour in
`COMMUNITY_TIMEZONE` (default `America/Mexico_City`):

- Three days before the first day of a billing period, send one private
  reminder to each unpaid member and one anonymous reminder to the configured
  payment groups.
- On the first day of the month, send a private reminder for the new period and
  an anonymous reminder to the configured payment groups. If the previous
  period is still unpaid, include it in the same combined reminder.
- From the second through the fifth day, send a private reminder each day for
  unpaid current and previous periods. No additional public reminder is sent
  during this grace period.
- On day six, send one public reminder for the first week.
- During the second week, send public reminders on days eight and eleven.
- During the third week, send public reminders on days fifteen, seventeen, and
  nineteen.
- During the final week, send public reminders on days twenty-two, twenty-four,
  twenty-six, and twenty-eight.

Private reminders continue daily for active unpaid members after the grace
period. A member who is marked paid is excluded from later reminders for that
period. If the same member has more than one unpaid period, the bot combines
those periods into one private message.

Public messages do not include member names or payment details. The bot stores
each successful public reminder in `payment_state.json` so scheduler restarts
do not resend it. Daily private reminders are also tracked by date, so a
reminder is sent at most once per member and period per day. When several
public period reminders are due at the same scheduler run, the bot combines
them into one anonymous group message while preserving separate period state.

The payment administrator follow-up is sent only after the corresponding
public reminder succeeds. Each public stage produces at most one follow-up;
failed deliveries remain eligible for a later scheduler retry. Follow-ups are
private and never sent to the membership group or regular subscribers.

Automated invoice verification is disabled by default. To enable it, set
`PAYMENT_VERIFICATION_ENABLED=true`, provide the dedicated `PAYMENT_NWC_URI`,
and give each member a configured plan and quantity. The bot calculates the
MXN total, converts it to millisatoshis using the configured MXN-per-BTC
provider, and creates or reuses one invoice per unpaid member and billing
period in private reminders. The invoice record is saved to `payment_state.json`
before the invoice or QR code is sent. If that save fails, the bot does not send
the unrecorded invoice. A failed Telegram delivery leaves the saved invoice
available for retry after a restart.

A separate verification job checks pending and unresolved invoices using
`PAYMENT_VERIFICATION_POLL_INTERVAL_SECONDS`. It marks the matching period as
paid only after the wallet explicitly reports that exact invoice as settled and
provides a matching payment hash and preimage whose SHA-256 matches that hash.
A missing, empty, or unknown state remains unresolved even if a settlement
timestamp or preimage is present. An explicit `pending` state cannot be
overridden by a timestamp or preimage. A settled response may report a
different amount: the wallet's amount is not required to equal the locally
quoted millisatoshi amount once the explicit state, invoice identity, and
settlement proof match. Wallet errors or incomplete identity/proof data leave
the invoice unresolved for a later check. Legacy invoices that were marked
expired from their local timestamp alone are also rechecked. The manual
`/payments` workflow remains available. Each invoice stores a pricing snapshot
containing the plan, quantity, MXN total, and exchange rate used.

Expiry reconciliation also requires an authoritative wallet response. An
explicit `expired` state for the matching payment hash confirms expiry even if
the wallet omits or reports a different amount; amount metadata is not proof of
expiry. Missing or unknown wallet state remains unresolved, even after the
local expiry timestamp has passed, and blocks replacement invoice creation.
Do not edit payment state files or treat a preimage/timestamp alone as proof.
If the invoice remains unresolved, inspect its status directly in the wallet
and use the manual payment workflow only after independently verifying payment.

The local expiry timestamp stops an old invoice from being sent again, but
does not prove that it was unpaid. The bot checks the wallet before deciding
whether a late settlement should mark the period paid. A replacement invoice
is created only after the wallet explicitly confirms the old invoice expired.
When the wallet is unavailable or its answer is inconclusive, no replacement
is created for that member and period. Membership invoices expire 24 hours
after creation. The isolated `/paymenttest` invoice lifetime is configured
separately with `PAYMENT_INVOICE_EXPIRY_SECONDS`.

The exchange-rate cache is refreshed after `PAYMENT_EXCHANGE_RATE_MAX_AGE_SECONDS`
(15 minutes by default). If the provider is unavailable and the cached rate is
too old, invoice creation is skipped rather than using an unsafe stale rate.

Private reminders for each period are sent only when all of these conditions
are true:

- The member is active.
- The member is unpaid for the current period.
- The period is current, upcoming within the advance window, or a previous
  period with an unpaid balance.
- The member has a valid Telegram ID.
- The member's `payments` notification preference is enabled.
- That member has not already received the reminder for the current date.

Failed deliveries are not marked as complete and can be retried by the next
scheduler run.

## Preferences and Privacy

Users control payment notifications through `/suscripciones`. Disabling the
payment category prevents personal payment DMs; it does not remove the user
from the administrator's roster or change their payment status.

By default, public overdue reminders are anonymous. Set
`PAYMENT_NAMED_OVERDUE_REMINDERS_ENABLED=true` to replace anonymous overdue
reminders with a list of active unpaid members and their membership types in
configured payment groups. This is an operator-controlled setting, not a
member preference. Named messages do not depend on members' private payment-DM
preferences. They never include amounts, Telegram IDs, invoice/QR details, or
payment notes. Anonymous advance and first-day notices remain unchanged.

Named overdue reminders begin after the five-day grace period and use rolling
seven-day windows anchored to billing-period day 6: one reminder on day 6; two
on days 13 and 17; three on days 20, 23, and 26; then three spaced reminders
per seven-day window (for example, days 27, 30, and 33). Empty overdue lists
are not sent. Named reminders require `PAYMENT_DELIVERY_MODE=full`,
`PAYMENT_GROUP_BROADCASTS_ENABLED=true`, and at least one configured payment
group. Invoice and QR delivery remains private and is not changed by this
setting.

## Updating a Running Installation

From the deployed checkout, use the example service name from
[the deployment guide](orange-pi-deployment.md), replacing it with the name
used by your installation:

```bash
git switch main
git pull --ff-only origin main
.venv/bin/pip install -r requirements.txt
sudo systemctl restart community-bot.service
sudo systemctl status community-bot.service --no-pager
sudo journalctl -u community-bot.service -n 50 --no-pager
```

Do not overwrite `.env`, `data/members.json`, or `data/payment_state.json` while
updating. Back up runtime data before intentionally changing the deployment.
The bot migrates legacy single-period payment state automatically and keeps the
current and next billing periods available after startup.

## Troubleshooting

- No public reminder: verify `MEMBERS_GROUP_ID`, bot permissions, and `ENABLE_PAYMENT_REMINDERS=true`.
- No private reminder: verify the member is active, unpaid, has the correct Telegram ID, and has `payments` enabled.
- No payment-admin follow-up: verify `PAYMENT_ADMIN_ID`,
  `PAYMENT_ADMIN_FOLLOWUP_DELAY_HOURS`, and that the public reminder was
  delivered successfully.
- Repeated reminder after a restart: inspect `data/payment_state.json` and confirm the service user can write to the `data/` directory.
- Wrong time: check the device timezone, `PAYMENT_REMINDER_HOUR`, and
  `PAYMENT_ADVANCE_REMINDER_DAYS`; the schedule is evaluated in
  `COMMUNITY_TIMEZONE`.
- Check logs with `journalctl`; never paste `.env` or runtime JSON contents into public issues.

## Automated Payment Verification

Issue #16 implements optional payment automation through a receive-only Nostr
Wallet Connect (NWC) connection to a Core Lightning node, using the
[Daywalker cln-nip47 plugin](https://github.com/daywalker90/cln-nip47).

### Payment administrator setup

The payment administrator does not need to install Alby Hub for this design.
Alby's NWC relay is a relay service that can carry NIP-47 messages between the
Core Lightning plugin and the bot. The current public relay endpoint is
`wss://relay.getalby.com/v1`. Alby documents that the relay is intended for
NWC wallet services and does not require relay authentication. See the
[Alby NWC Relay guide](https://guides.getalby.com/developer-guide/developer-guide/nostr-wallet-connect-api/building-nwc-wallet-services/alby-nwc-relay).

The node operator should:

1. Confirm that the node is running Core Lightning on the intended network and
   has enough inbound liquidity to receive the membership payments. See the
   [Core Lightning receiving-payments FAQ](https://docs.corelightning.org/docs/faq).
2. Install a release of `cln-nip47` that matches the node's architecture. The
   plugin publishes binaries for common Linux architectures and can also be
   built from source.
3. Configure the plugin's `nip47-relays` option with
   `wss://relay.getalby.com/v1`, or use another compatible relay if the
   deployment later requires a private one.
4. Start the plugin through Core Lightning and confirm it is active with the
   Core Lightning `plugin list` command. See the [Core Lightning plugin
   reference](https://docs.corelightning.org/reference/plugin).
5. Create a dedicated connection for the bot with a descriptive label and a
   zero spending budget:

   ```text
   lightning-cli nip47-create membership-bot 0
   ```

   Do not set an interval when creating a receive-only connection. The plugin
   documents `budget_msat=0` as disabling outgoing payments for that connection.
6. Transfer the generated NWC connection URI to the bot operator through a
   secure channel. Treat it like a wallet credential: never paste it into an
   issue, chat, log, screenshot, or committed file.
7. Keep the connection dedicated to this bot. The plugin notes that NWC
   notifications are delivered to all NWC connections, so unrelated clients
   should not share this connection.

After configuring the `.env` values above, restart the service and verify the
configuration with `/status`. Start with a small test amount and confirm that
the private reminder contains an invoice, the invoice is paid from another
Lightning wallet, and the matching member-period changes to paid after the next
verification poll. Keep the feature disabled until the node operator and
primary administrator approve the test.

The bot will use the connection for invoice creation and invoice lookup. It
does not need the node's IP address, CLN RPC port, port forwarding, or direct
RPC credentials. Both the node and bot connect to the relay, while the plugin
uses the local CLN RPC interface on the node.

The Daywalker plugin documents budget control and supported methods, but does
not document a per-connection method allowlist in `nip47-create`. Therefore,
`budget_msat=0` is the required spending safeguard; the bot must only call the
receive-side methods it needs and the connection URI must remain secret. If a
strict method allowlist is required later, that should be evaluated separately
or enforced by a dedicated proxy.

The public Alby relay is suitable for initial testing, but it is rate-limited
and operated by a third party. A private relay can be introduced later for
stronger operational independence. The relay transports encrypted NWC
messages, but the bot must still reconcile invoice status with `lookup_invoice`
after restarts or missed notifications.

### Recommended flow

1. Create one unique invoice for each active member and billing period.
2. Send the invoice to the member by private message.
3. Persist the invoice identifier, payment hash, member ID, billing period,
   amount, creation time, expiration time, and current status.
4. Detect settlement through the NWC `payment_received` notification when
   available, then confirm the invoice with `lookup_invoice`.
5. Mark the matching member and period as paid only after the node confirms the
   invoice is settled.
6. Reconcile unpaid and pending invoices after restarts so a missed
   notification cannot leave a paid member marked as pending.

The NWC connection should be scoped to `make_invoice` and `lookup_invoice`,
with `get_info` and payment notifications enabled only if needed. It must not
grant payment or other spending methods. A receive-only connection with
`budget_msat=0` is the preferred setup. The NWC URI is a wallet credential and
must remain only in the private `.env`; it must never be committed, logged, or
included in tests.

The [NIP-47 specification](https://github.com/nostr-protocol/nips/blob/master/47.md)
defines the scoped wallet methods and invoice lookup states. Core Lightning's
[`listinvoices` RPC](https://docs.corelightning.org/reference/listinvoices)
also exposes invoice status, payment hash, expiration, and settlement data for
reconciliation.

### BOLT12 and zap receipts

BOLT12 offers are reusable payment requests, but they are not required for the
first automated membership workflow. They should be considered later, after the
unique-invoice flow is stable and the desired recurring-payment behavior is
clear. See the [BOLT12 specification](https://github.com/lightning/bolts/blob/master/12-offer-encoding.md).

NIP-57 zap receipts are a separate integration. A generic invoice created by
NWC does not automatically produce a zap receipt; zap receipts require the
LNURL/NIP-57 flow and a signed zap request embedded in the invoice metadata.
See the [NIP-57 specification](https://github.com/nostr-protocol/nips/blob/master/57.md).

### Security and rollout requirements

- Use a dedicated receive-only NWC connection and, where practical, a private
  relay. The plugin documents that notifications are delivered to all NWC
  connections, so unrelated connections should not be used for this workflow.
- Keep manual payment controls available as a fallback during rollout.
- Test unpaid, settled, expired, duplicate, late, wrong-amount, unmatched, and
  restart-reconciliation cases with mocked NWC responses.
- Perform a small real test payment before enabling automated membership billing.
- Never mark an invoice paid from a screenshot, user-provided preimage, or
  other unverified client input.
