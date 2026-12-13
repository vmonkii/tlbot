# New features (all optional, free services)

## Commands
- Send a voice note or audio file: transcribed, answered, spoken back. Any action it asks for needs a Run tap.
- Send a chart photo: analysed with your symbol and strategy in mind. Follow up with /ask.
- /search <question>: web answer with source links
- /news <symbol>: pre-trade briefing (defaults to your bot's symbol)
- /imagine <description>: generate a picture
- /say <text>: voice message. /voice on|off|auto: spoken replies

## Keys (add in Render > Environment; skip any you don't have)
| Variable | Gives you | Get it at |
|---|---|---|
| TELEGRAM_CHAT_ID | required for voice, images, search, news | your Telegram id |
| GROQ_API_KEY | chat + voice transcription | console.groq.com |
| GEMINI_API_KEY | chat, photos, backup transcription | aistudio.google.com |
| MISTRAL_API_KEY | chat + photo backup | console.mistral.ai |
| ZAI_API_KEY | GLM flash chat | z.ai |
| COHERE_API_KEY | chat (trial key, monthly cap) | cohere.com |
| OPENROUTER_API_KEY | free chat + photo backup | openrouter.ai |
| CLOUDFLARE_API_TOKEN + CLOUDFLARE_ACCOUNT_ID | chat + better images | dash.cloudflare.com |

Web search (DuckDuckGo), spoken replies (edge-tts) and backup images (Pollinations) need no key.

## Protecting your free tier
- MEDIA_DAILY_LIMIT (default 30) caps voice, speech, images, search and news per user per day, each.
- Leave GEMINI_PAID unset.
- Don't add payment cards to these providers if you want to stay at zero cost.
- Free tiers may log or train on what you send. Don't send passwords or account numbers.

## Deploy
Push these files to your GitHub repo. requirements.txt now includes edge-tts, so let Render rebuild.

## Chart pictures
/chart MNQ, /setups, /alerts on. Env: CHART_ALERTS=1 keeps alerts on after restarts; CHART_WATCHLIST=MNQ,MES,MGC,MCL,BTC


While /run is on, fresh chart setups (every one by default; /minscore N to filter) on the traded symbol go to the engine automatically, no tap. Nothing to toggle.
