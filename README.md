# Autonomous Hotel Agent

A local Python program that monitors the Azzurro Hotels interview challenge API and performs hotel operations automatically.

## Requirements

- Python 3.10+
- Your challenge API key
- Internet access to the challenge API

## Setup

### Windows (PowerShell)

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env
```

### Linux / macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
nano .env
```

Put your real API key in `.env`:

```env
HOTEL_API_KEY=your_real_key
```

Do not share your key or commit `.env` to GitHub.

## Run

1. Start a practice day on the challenge website.
2. Run the program on your computer:

```bash
python hotel_agent.py
```

3. Watch the terminal and `hotel_agent.log`.
4. Stop with Ctrl+C if needed. Local state is saved in `hotel_state.json`.

For the final run, start the final day only when you are ready and run the program promptly.

## What it does

- Polls `/status`, `/events`, `/rooms`, and `/bookings`.
- Assigns rooms using room category, availability, cleanliness, floor and step-free constraints.
- Uses guest comments for a few explicit room preferences.
- Retries pending arrivals when rooms become available.
- Queues housekeeping and dispatches at most two cleaning jobs at once.
- Queues repairs and dispatches at most one repair at once.
- Classifies guest messages, replies once, and escalates refund and safety messages.
- Logs notices and attempts conservative actions when the notice clearly identifies a room and action.

## Important limitations — test before the final run

This is a starter implementation, not a guaranteed full-score solution. The challenge API documentation does not specify every JSON response field or all notice formats. Verify the actual responses during practice.

In particular:

- Confirm the `/status` finished field and `/events` cursor field against real responses.
- Confirm the API's booking status values and whether `occupied_by` is a guest name or another identifier.
- The program's comment interpretation and message classification are rule-based and may need more phrases.
- The notice handler intentionally logs unclear instructions for human intervention rather than guessing.
- Hotel-clock deadlines (30-minute arrival wait, 4-hour cleaning, 2-hour replies/repairs) should be monitored against the actual `hotel_time`. This starter does not yet guarantee deadline compliance.
- A request accepted by the API is treated as successful; review logs and live room state to verify outcomes.
- If you manually intervene through the website/API, keep the local state file in mind. Do not delete it during a running day.

## Files

- `hotel_agent.py` — agent and API integration
- `.env.example` — environment variable template
- `requirements.txt` — Python dependencies
- `hotel_state.json` — created at runtime; local progress/cursor
- `hotel_agent.log` — created at runtime; operation log

## GitHub

Before pushing:
1. Keep `.env` private.
2. Keep the API key out of screenshots and logs.
3. Include `README.md`, `hotel_agent.py`, `requirements.txt`, and `.env.example`.
4. Do not commit runtime state or logs.
