# portfolio-manager

Jae Hyeok's personal app that keeps an IBKR account at target ETF weights (core/satellite portfolio, LSE USD lines). README.md (Korean) is the user guide; read it before changing behaviour.

## Layout

- `rebalancer/planner.py`: monthly buys (most underweight first, at most `max_buy_orders`) and rebalances. Fixed holdings (`fixed:` in portfolio.yaml, shares or amount) are fitted first; the % targets are shares of the whole account and get scaled to fill what is left
- `rebalancer/jobs.py`, `execute.py`: order jobs; every IBKR warning waits for a human answer
- `rebalancer/brokers/`: `mock` (example files) and `ibkr` (Client Portal Gateway on https://127.0.0.1:5000)
- `rebalancer/server.py` + `static/`: FastAPI web screen on 127.0.0.1 (Host check, per-run session token, CSP). From outside it is reached through Caddy (HTTPS) with a password (`webauth.py`)
- `rebalancer/assistant.py`, `llm.py`, `chatgpt_auth.py`: chat that edits the draft only and can search the web (`search_web`); default provider is the user's ChatGPT plan via Sign in with ChatGPT
- `config.yaml` (rules, fees, broker, assistant), `portfolio.yaml` (targets; the web screen saves here and backs up to `history/`)
- `deploy/`: `push.sh` and `tunnel.sh` run on the PC; `install.sh`, `install-ibkr-gateway.sh` and `install-https.sh` run on the server

## Commands

- Tests: `.venv/bin/python -m pytest -q` (create the venv with `python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"`)
- Dry-run plan with the mock account: `python -m rebalancer plan`
- Web screen locally: `python -m rebalancer ui`

## Rules that must keep holding

- Orders go out only when the user presses the button in the plan dialog and confirms. The chat has no order tool and must never get one.
- The model that sees the account never reads the web. `search_web` is a separate provider request with only the hosted search tool: no account data, no draft tools. Addresses in a query must come from the user or an earlier result (`_unknown_address`), and reply links work only for cited sources. The app itself never fetches a model-chosen URL, because the Gateway on 127.0.0.1 holds a live session.
- Every IBKR order warning needs an explicit human answer. Never auto-confirm.
- The app never asks for or stores the IBKR username or password. Login happens on the Gateway page.
- Secrets stay out of git: `.env` (IBKR_ACCOUNT_ID, API keys) and `chatgpt-auth.json` (mode 600). Never print them.
- ChatGPT plan use goes through this app's own sign-in. Never reuse tokens from Codex or other apps.
- Never disable TLS verification. The Gateway on 127.0.0.1 has its own certificate (made by install-https.sh); Caddy and the app verify against it (`broker.ibkr.ca_file`).
- Anything reachable from outside goes through the password login. The Gateway's paths (`/sso/*`, `/v1/api/*`, ...) are only passed on after Caddy's `forward_auth` to `/auth/check`. Ports 8765 and 5000 stay closed to the internet.

## UI copy and replies

- Korean, polite 존댓말 (~해요), short plain sentences. No em dashes, no decorative emoji.
- Avoid Korean particles right after a variable value; write `SYM: ...` or use parentheses.

## Deployment

- Server: EC2 `openclaw-singapore` (`i-0d80fbe5857aa1141`, ap-southeast-1, Ubuntu 22.04, user `ubuntu`), Elastic IP 54.255.220.60. The user's key is `~/.ssh/openclaw-sg-key.pem` on the PC. The AWS CLI on the PC is configured for this account.
- Web screen: https://pm.54-255-220-60.sslip.io (Caddy, Let's Encrypt; HTTP/1.1 and HTTP/2 only). The bare IP has a 6-day IP certificate (`default_sni` set, browsers send no SNI for IPs) and redirects to the name. It must be a name: IBKR's login script stores its session cookies for a domain cut from location.hostname at the first dot, which is invalid for an IP. Security group `sg-080a2968d0cd3c9e9` allows 22, 80, 443 (and an unrelated 3000).
- The Hermes agent runs on the same server. Leave `~/.hermes` and `hermes-gateway.service` alone. About 1.6 GiB RAM is free, so our services are capped (portfolio-ui 256M, ibkr-gateway 640M, caddy 192M) and yield first under memory pressure.
- Update code from the PC repo folder: `SSH_KEY=~/.ssh/openclaw-sg-key.pem bash deploy/push.sh ubuntu@54.255.220.60`. Re-running updates code only; the server's `config.yaml`, `portfolio.yaml`, `.env`, `chatgpt-auth.json`, `web-auth.json` and `history/` are kept.
- ChatGPT sign-in from the public address: the return address stays http://127.0.0.1:8765/auth/callback (loopback, as OpenAI requires); the user pastes it into the chat panel (`/api/chatgpt/callback-url`).

## Status (2026-10-20)

- Running on the server: `portfolio-ui`, `ibkr-gateway`, `caddy`. Web password set by the user. IBKR live account connected through https://pm.54-255-220-60.sslip.io at 20:02 (authenticated, connected); live LSE quotes arrive for all six ETFs.
- IBKR lessons: the IP-address login fails on cookie domains; `sso/validate` Access Denied came from a session left behind when the Gateway was restarted without logging out (fixed: ExecStop logs out) and from other logins on the same username; `ssodh/init` needs `compete=true` for this account, and the app must not call it right after a login (it waits 20 s).
- conids in the server's `portfolio.yaml` (LSEETF USD lines): VWRA 375855577, AGGU 297482848, IGLN 86656182, SMH 458512500, ZAPP 880582689, WDGF 868938564. Avoid the NASDAQ listings of SMH and WDGF.
- Account cash is SGD 1,550 only, no positions yet. The app spends SGD through IBKR's automatic conversion (cash account, ~0.03% on the rate): rate from `iserver/exchangerate`, 1% safety margin (`rules.auto_fx`, `rules.fx_buffer_pct`, `fees.auto_fx_pct`). A live dry run on 2026-10-20 planned VWRA 2, SMH 1, IGLN 2 (USD 648.59) with about USD 655 converted from SGD. No order has been sent yet; UK trading permission still unconfirmed.
- IBKR Pro, Tiered pricing (config default). A paper account (DUQ621293) exists but was not usable today. A second username for the server is recommended so phone/web logins don't end the server session.
- ChatGPT is signed in. Monthly contributions of about USD 3,000 start in January 2027.
