# Mortgage Analyzer

A Flask-based mortgage analytics app for managing customer records, requesting
UWM price quotes through an SSH SOCKS proxy, and identifying potential
refinance leads. The app includes a browser-based dashboard and tools for
customer analysis, quote payloads, and optional Retell AI calls.

## Features

- Dashboard and customer management, including customer import and a downloadable
  spreadsheet template.
- Customer history tracking: updates create versioned records, while deleted
  customers are deactivated rather than physically removed.
- UWM quote analysis and lead qualification based on customer data, potential
  monthly savings, and loan scenarios.
- A payload builder for storing and reusing UWM request payload templates.
- Optional outbound lead calls and status updates through Retell AI.
- A local SQLite database created automatically when the app starts.

## Requirements

- Python 3.10 or later.
- OpenSSH client (`ssh`) for the UWM SOCKS tunnel.
- UWM API credentials and access to the configured SSH tunnel host for quote
  requests.
- The private SSH key used to access that host. Do not commit the key or put it
  in `.env`.

## Setup

From the mortgage-helper.zip extract the instance folder and attached_assets folder and add it in project root.

Instance folder is db setup.

Run these commands from the repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` and set the credentials and secret values:

| Variable | Purpose |
| --- | --- |
| `UWM_USERNAME` | UWM account username |
| `UWM_PASSWORD` | UWM account password |
| `UWM_CLIENT_ID` | UWM OAuth client ID |
| `UWM_CLIENT_SECRET` | UWM OAuth client secret |
| `UWM_SCOPE` | OAuth scope required by the UWM integration |
| `SESSION_SECRET` | Flask session signing secret; use a private random value |
| `SOCKS_PROXY` | SOCKS proxy URL; the launcher sets this to the tunnel it starts |
| `TOKEN_URL` | UWM OAuth token endpoint |
| `PRICEQUOTE_URL` | UWM price quote endpoint |

The UWM endpoint values and local SOCKS proxy URL are prefilled in
`.env.example`. The application can start without UWM credentials, but UWM
quote and lead-analysis features require valid credentials and a working
tunnel.

Place the SSH private key at `valargen-staging_key.pem` in the repository root,
or set `SSH_KEY_FILE` to its path when starting the app. The launcher applies
private-key file permissions before using it. Keep the key out of source
control; it is listed in `.gitignore`.

## Run the app and tunnel together

With the virtual environment activated and `.env` configured, run this from
the repository root:

```bash
bash run.sh
```

The launcher:

1. Starts the SSH dynamic SOCKS tunnel on `127.0.0.1:1080` using the configured
   key and tunnel target.
2. Waits for the local SOCKS5 service to respond before starting Flask.
3. Starts the app with its proxy configured to use that tunnel.
4. Stops the tunnel it started when the app exits (for example, when you press
   `Ctrl+C`).

If a valid SOCKS5 tunnel is already listening on the configured port, the
launcher reuses it and leaves that existing process running.

The defaults for the key file and SSH target are set in `run.sh`. They can be
overridden for a launch:

```bash
SSH_KEY_FILE=/path/to/key.pem \
SSH_TUNNEL_TARGET=user@example-host \
SOCKS_PORT=1081 \
bash run.sh
```

Relative `SSH_KEY_FILE` paths are resolved from the repository root. If
changing the SOCKS port, the launcher also points the app at that port.

By default, the app listens on port `8000`; open
[http://127.0.0.1:8000](http://127.0.0.1:8000). Set `PORT` to use another port,
for example:

```bash
PORT=5000 bash run.sh
```

## Optional Retell AI configuration

Outbound calls are optional. To enable them, configure these environment
variables in `.env`:

- `RETELL_API_KEY`
- `RETELL_FROM_NUMBER`
- `RETELL_AGENT_ID` (optional; an agent can be created if one is not supplied)
- `REPLIT_DEV_DOMAIN` (optional webhook domain, if applicable)

The app reports a configuration error for call requests when the required
Retell settings are missing.

## Project layout

```text
.
├── README.md               Project setup, configuration, and run guide
├── main.py                 Flask app, API routes, UWM and Retell integrations
├── models.py               SQLAlchemy models for customers and payloads
├── run.sh                  Combined tunnel and app launcher
├── requirements.txt        Python dependencies
├── .env.example            Environment variable template
├── static/
│   ├── index.html          Dashboard
│   ├── customers.html      Customer management
│   ├── analysis.html       Customer quote analysis
│   ├── leads.html          Qualified lead search
│   ├── builder.html        UWM payload builder
│   ├── *.js                Front-end behavior
│   └── style.css           Shared styles
├── attached_assets/        Local spreadsheet and other app assets (not tracked)
├── instance/               Local SQLite database (not tracked)
└── test_filter.py          Standalone sample for rate filtering
```

The main API areas include customer CRUD/history and spreadsheet import,
zipcode lookup, UWM quote analysis, analysis results, payload template
management, and Retell call/webhook endpoints. The Flask app also serves the
frontend files from `static/`.

## Data and tests

Flask-SQLAlchemy uses SQLite by default and creates its tables at startup. The
database is stored in the Flask instance directory (normally
`instance/mortgage_analyzer.db`); database files are local runtime data and
should not be committed.

`test_filter.py` is a runnable sample demonstrating the rate-filtering
behavior:

```bash
python test_filter.py
```

It prints example results; it is not an automated test suite.
