# Free Claude Code gateway (optional)

[Free Claude Code](https://github.com/Alishahryar1/free-claude-code) (FCC) is a
local proxy that connects coding agents and API clients to many AI providers
(NVIDIA NIM, OpenRouter, Groq, Gemini, Cloudflare, and more). It adds automatic
retries, rate limits, weighted routing and model/key fallback.

tlbot can use FCC as its top model gateway. When `FCC_BASE_URL` is set, every
tlbot AI call tries FCC first, then falls back to the direct provider keys
(Gemini, NVIDIA, Groq, Cloudflare, OpenRouter, ...):

- the 9 Quant Desk roles (`/desk run`, `/desk` swarm, Mainframe Quant Desk)
- Ultron chat, `/think`, `/debate`, `/code` and `/memory` answers
- Partner, specialists, agents, chart vision (`chat_completion`) and advisors

## 1. Run FCC

Install FCC on the machine that will run it (Python 3.14 is required by FCC):

```bash
curl -fsSL "https://raw.githubusercontent.com/Alishahryar1/free-claude-code/main/scripts/install.sh" | sh
fcc-server
```

FCC opens its Admin UI. Add your provider keys there (for example NVIDIA NIM,
OpenRouter, Groq, Gemini, Cloudflare Workers AI) and click **Apply**. If you
turn on **Proxy Authentication**, copy the token for step 2. The default
OpenAI-compatible URL is `http://127.0.0.1:8082/v1`.

## 2. Point tlbot at FCC

Set these environment variables in tlbot (host dashboard env vars, or `.env`):

| Variable | Meaning |
| --- | --- |
| `FCC_BASE_URL` | FCC origin, e.g. `http://127.0.0.1:8082` (a trailing `/v1` is fine). Also accepts `FREE_CLAUDE_CODE_URL`. |
| `FCC_API_KEY` | Only needed when Proxy Authentication is on in FCC. |
| `FCC_MODELS` | Optional comma-separated FCC model IDs. Default: `nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b`. |

Check **Mainframe → AI Models** or send `/ultron` in Telegram. The provider
`free_claude_code` appears as ready when the gateway is enabled.

## 3. Where FCC can run

- **Same server as tlbot**: set `FCC_BASE_URL=http://127.0.0.1:8082`. FCC must be
  started by the same host (for example a process supervisor or a startup
  command).
- **Another machine / VPS**: set `FCC_BASE_URL` to its reachable URL and turn on
  Proxy Authentication, then set the same token as `FCC_API_KEY` in tlbot.
- **No FCC running**: leave `FCC_BASE_URL` empty. tlbot uses the direct
  provider keys in the usual order.

## Provider key names

FCC and tlbot use slightly different names for some providers. tlbot accepts
both:

| Provider | tlbot variable | Other accepted name |
| --- | --- | --- |
| NVIDIA NIM | `NVIDIA_API_KEY` | `NVIDIA_NIM_API_KEY` (FCC name) |
| Cloudflare Workers AI token | `CLOUDFLARE_API_TOKEN` | `CLOUDFARE_API_TOKEN` |
| Cloudflare account ID | `CLOUDFLARE_ACCOUNT_ID` | `CLOUDFARE_ACCOUNT_ID` |

Keys can be comma-separated in any provider variable (for example
`GROQ_API_KEY=key1,key2`) to try several keys in order before moving to the next
model or provider.
