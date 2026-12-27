# Community Message Bot

A Telegram bot for community event reminders, optional membership payments,
and AI-assisted event promotions.

## Features

*   **Natural Language Assistant:** Manage your community hands-free. The bot understands plain Spanish for adding, editing, or deleting events (optimized for voice notes and talk-to-text dictation).
*   **AI Voice-to-Text:** Send voice messages directly to the bot. It uses OpenAI Whisper to transcribe your instructions and perform actions automatically.
*   **Voice Feedback (TTS):** When you interact via voice, the bot responds with voice messages using OpenAI TTS, allowing for a fully hands-free experience.
*   **Calendar Management:** Create, edit, and delete Google Calendar events directly from Telegram with the `/addevent`, `/editevent`, and `/deleteevent` commands.
*   **Proactive AI Marketing:** Automatically detects new calendar events and offers to generate AI-powered flyers and Telegram posts using GPT-4o and configurable GPT Image models.
*   **Manual Event Promos:** Admins can upload an existing flyer and publication text with `/manualpromo`; the bot schedules delivery without calling OpenAI. Linked events due at the same reminder stage are consolidated into one notification.
*   **Interactive Refinement:** Don't like a draft? Just reply to it with instructions (e.g., "Make it more professional") and the AI will regenerate it.
*   **Automated Reminders:** Notifies eligible DMs and configured groups at 1 week, 3 days, and 24 hours before an event, followed by a configurable same-day reminder (default 1:00 PM). Events before that time use the configured morning fallback.
*   **Notification Preferences:** Users can choose event, coffee-host, and membership notification categories from `/suscripciones`.
*   **Smart Formatting:** Professional HTML-formatted messages with 12h AM/PM time and clean date display.
*   **Link Extraction:** Automatically finds registration links in the Google Calendar event description.
*   **Timezone Aware:** Handles scheduled and displayed times in the configured IANA timezone (`COMMUNITY_TIMEZONE`, default `America/Mexico_City`).
*   **Multi-Channel Broadcast:** One-click publishing to all community groups and individual subscribers.
*   **Deduplication:** Ensures users don't receive redundant notifications for the same event and filters recurring series to show only the closest instance.
*   **Private User Interaction:** Interactive user commands and menus are handled in private chats, while scheduled notifications continue reaching configured groups.
*   **Membership Payments:** Authorized administrators can maintain a member roster, review monthly payment status, and send scheduled public and private reminders.

## Prerequisites

*   Python 3.13+
*   A Telegram Bot Token (from [@BotFather](https://t.me/botfather))
*   Google Cloud Project with **Calendar API** enabled and **Writer** access granted to the Service Account.
*   A Google **Service Account JSON key**.

## Installation

1.  **Clone the repository:**
    ```bash
    git clone https://github.com/ORG/REPOSITORY.git community-bot
    cd community-bot
    ```
    Replace `ORG/REPOSITORY` with the repository you are deploying.

2.  **Create and activate a virtual environment:**
    ```bash
    python -m venv .venv
    source .venv/bin/activate  # On Windows use: .venv\Scripts\activate
    ```

3.  **Install dependencies:**
    ```bash
    pip install -r requirements.txt
    ```

4.  **Configure Environment Variables:**
    Copy the template and fill in your credentials:
    ```bash
    cp .env.example .env
    ```
    Edit `.env` with your values:
    *   `TELEGRAM_BOT_TOKEN`: Your bot API key.
    *   `TELEGRAM_ADMIN_ID`: Your Telegram numeric user ID.
    *   `COMMUNITY_NAME`, `COMMUNITY_DISPLAY_NAME`, and `COMMUNITY_CITY`: Names used in generated content and menus.
    *   `COMMUNITY_TIMEZONE`: IANA timezone for community schedules and local dates (default `America/Mexico_City`).
    *   `COMMUNITY_WEBSITE_URL`, `COMMUNITY_EVENTS_URL`, `COMMUNITY_MEETUP_URL`, and `COMMUNITY_BITDEVS_URL`: Community links.
    *   `WELCOME_IMAGE_PATH`: Path to the image sent to new users.
    *   `GOOGLE_CALENDAR_ID`: Your Gmail or the ID of the shared calendar.
    *   `EVENT_SOURCE`: Event provider (`google_calendar` by default, or `meetup_ics`).
    *   `MEETUP_ICS_URL`: Meetup group's iCalendar feed URL when using `meetup_ics`.
    *   `MEETUP_ICS_LOOKAHEAD_DAYS`: Days ahead to import and reconcile Meetup events (default `35`).
    *   `MEETUP_ICS_USER_AGENT`: Descriptive HTTP User-Agent sent when fetching the Meetup feed.
    *   `OPENAI_API_KEY`: Your OpenAI Platform API key.
    *   `OPENAI_IMAGE_MODEL`: Flyer image model (`gpt-image-1-mini`).
    *   `OPENAI_IMAGE_QUALITY`: Flyer quality (`medium`).
    *   `OPENAI_IMAGE_SIZE`: Flyer dimensions (`1024x1536`).
    *   `EVENT_SAME_DAY_REMINDER_HOUR`: Same-day reminder hour in `COMMUNITY_TIMEZONE` (default `13`).
    *   `EVENT_MORNING_REMINDER_LEAD_HOURS`: Lead time for events before the same-day hour (default `2`).

The repository retains BTC GDL-compatible identity defaults when these
settings are omitted. Forks should set the community identity, timezone, URLs,
welcome image, and Meetup User-Agent in `.env`.

When `EVENT_SOURCE=meetup_ics`, the bot imports events up to the configured
lookahead and uses that same window when reconciling previously imported events.
Importing an event early does not send its reminder early; existing reminder
timing rules still determine when notifications are due.

### Liderazgo Call Reminders

Liderazgo calls are read from Google Calendar; the calendar recurrence is the
source of truth. Enable reminders with `ENABLE_LIDERAZGO_REMINDERS=true`, set
`LIDERAZGO_GROUP_ID`, and optionally set `LIDERAZGO_CALENDAR_ID` to a dedicated
calendar ID. If it is blank, the bot uses `GOOGLE_CALENDAR_ID`. Only timed events
whose titles contain `LIDERAZGO_CALL_TITLE_MARKER` are selected.

The default schedule is 7, 3, and 1 day before the call, plus a same-day reminder
at 9 a.m. in `COMMUNITY_TIMEZONE`. Set `LIDERAZGO_SAME_DAY_MODE=hours_before`
to send the same-day reminder the configured number of hours before the call.
Reminder delivery state is stored in
`LIDERAZGO_REMINDER_STATE_FILE` so successful sends are not repeated after a
restart.

The bot sends group reminders to `LIDERAZGO_GROUP_ID` and direct reminders only
to known bot users that Telegram confirms are current members of that group.
Add the bot as an administrator in the Liderazgo group so `getChatMember` can
reliably verify other users' membership. The bot fails closed for a DM when
membership cannot be verified; a failed DM does not stop other deliveries.

### Membership Payment Configuration

The membership payment workflow uses these additional variables:

*   `PAYMENT_ADMIN_ID`: Optional Telegram user ID for the administrator who manages membership payments. The primary administrator retains access.
*   `MEMBERS_FILE`: Runtime JSON file containing the member roster (default `data/members.json`).
*   `MEMBERSHIP_PLANS_FILE`: JSON file containing plan names and MXN prices (default `data/membership_plans.json`).
*   `PAYMENT_STATE_FILE`: Runtime JSON file containing the current monthly payment state (default `data/payment_state.json`).
*   `MEMBERS_GROUP_ID`: Telegram chat ID for the group that receives anonymous public payment reminders.
*   `GROUP_NOTIFICATION_CATEGORIES_FILE`: Runtime JSON file for per-group notification categories (default `data/group_notification_categories.json`).
*   `PAYMENT_EXCHANGE_RATE_URL`: JSON endpoint returning the current MXN-per-BTC rate.
*   `PAYMENT_EXCHANGE_RATE_CACHE_FILE`: Runtime cache file for the fetched rate (default `data/payment_exchange_rate.json`).
*   `PAYMENT_EXCHANGE_RATE_MAX_AGE_SECONDS`: Maximum cache age before invoice creation fails closed (default `900`).
*   `PAYMENT_EXCHANGE_RATE_TIMEOUT_SECONDS`: HTTP timeout for exchange-rate requests (default `10`).
*   `PAYMENT_INVOICE_EXPIRY_SECONDS`: Lifetime of isolated `/paymenttest` invoices (default `259200`, three days). Membership invoices expire after 24 hours.
*   `PAYMENT_TEST_INVOICE_AMOUNT_SATS`: Low-value primary-administrator test amount, capped at `100` sats.
*   `PAYMENT_TEST_STATE_FILE`: Separate runtime file for test invoices (default `data/payment_test_state.json`).
*   `PAYMENT_REMINDER_HOUR`: Local reminder hour in `COMMUNITY_TIMEZONE` (default `9`).
*   `PAYMENT_ADVANCE_REMINDER_DAYS`: Days before a billing period for the advance reminder (default `3`).
*   `ENABLE_PAYMENT_REMINDERS`: Set to `false` to disable scheduled payment reminders while retaining the roster and payment state.

The bot sends public payment reminders only to groups assigned to the `payments` category and private reminders only to active unpaid members whose payment notifications are enabled. Use `/groupnotifications` in the administrator chat to inspect or change group categories. Payment state, member data, notification preferences, logs, `.env`, and service-account credentials are runtime data and must not be committed.

Optional Google Sheets payment reconciliation is configured separately and
keeps local payment state authoritative. See
[Google Sheets Payment Sync](docs/google-sheets-payment-sync.md) for the test
worksheet schema, service-account access, and deployment settings.

The primary administrator can use `/paymenttest` to create one isolated
low-value NWC invoice and `/paymenttest status` to inspect it. The test amount
is capped at 100 sats, is sent only to the administrator, and is stored outside
the production membership payment state. A settled test invoice confirms the
NWC connection and lookup flow but never marks a real membership as paid.

5.  **Google Calendar Credentials:**
    Place your Service Account JSON file in the root directory and name it `google_calendar.json`. Ensure the service account email has **"Make changes to events"** permissions on your calendar.

## Usage

For a generic Orange Pi deployment with systemd and optional private network
access, see [the deployment guide](docs/orange-pi-deployment.md).

### Running the Bot
Ensure you are inside your virtual environment, then run:
```bash
python main.py
```

### Testing the Calendar Connection
You can verify that your Google credentials and Calendar ID are correct by running:
```bash
python test_calendar.py
```

### User Commands
*   `/menu`: Open the public bot menu.
*   `/suscripciones`: Choose which notification categories to receive or disable all notifications.

The subscription categories are currently events, coffee-host reminders, membership/payment notices, and coworking invitations. New subscriptions enable all available categories by default; users can change them or disable all notifications from this menu.

### Telegram Group Behavior

Users should open a private chat with the bot to use interactive commands and menus, including `/menu`, `/suscripciones`, `/cafe`, `/meetup`, `/eventos`, `/bitdevs`, and `/web`. The bot ignores these user interactions in groups so public conversations are not filled with command responses or private menu content.

The bot must remain in configured groups so it can deliver scheduled event, payment, and coworking notifications. The primary administrator can still use the group-management commands `/addgroup` and `/removegroup` where group context is required.

For additional group privacy, open the bot's conversation with [@BotFather](https://t.me/botfather), run `/setprivacy`, select the bot, and choose **Enable**. Do not use `/setjoingroups`; the bot needs to remain able to join groups for scheduled delivery.

### Admin Commands
*   `/groupnotifications`: List or change the notification categories assigned to groups.
*   `/addevent [desc]`: Create a new event using natural language.
*   `/editevent`: Interactively edit an existing event.
*   `/deleteevent`: Interactively delete an event from the calendar.
*   `/draft`: Manually trigger a promo generation for an upcoming event.
*   `/manualpromo AAAA-MM-DD HH:MM | Title | Location | Publication text`: Stage an existing flyer for scheduled subscriber reminders, then upload the flyer as a photo. Example: `/manualpromo 2027-05-20 18:00 | Community Meetup | Community Center | Publication text`.
    The final preview and delivery caption preserve the publication text and append the formatted Spanish date, time, and location when those details are not already included.
    Links found in the publication text are moved to the end of the caption, after the event details.
    The preview includes **🧪 Enviar prueba**, which sends the flyer only to the administrator's DM without changing reminder state.
*   `/remind test | event | event-id`: Send a calendar event reminder test only to the administrator's DM. Test delivery does not notify subscribers or groups and does not consume the real reminder state.
*   `/sendtest <member-id-or-telegram-id> | <message>`: Preview and confirm a test message to exactly one registered member or subscriber. This primary-admin-only command is available in private chat, never targets groups or performs broadcasts, and reports if Telegram rejects delivery. The recipient must be reachable by the bot.
*   `/pendingpromo`: View and publish the currently staged draft.
*   `/status`: Check bot health, runtime counts, and read-only detail views.
*   `/checkprompt`: Show the most recent image prompt.
*   `/checkprompts`: Show the last 5 image prompts.
*   `/helpadmin`: Show all available admin tools.

**💡 Pro Tip:** You can also just talk to the bot! Try sending a **voice note** or typing *"Agrega un meetup para mañana a las 5pm"* or *"Cómo va el status?"* without any slashes.

## License
MIT License.
