============================================================
  BEGINNER QUICK START - READ THIS FIRST
============================================================

You only need to do ONE thing:


  ON WINDOWS:
  -----------
  Double-click:   START_HERE_WINDOWS.bat


  ON MAC / LINUX:
  ---------------
  Open Terminal in this folder and run:
      bash START_HERE_MAC_LINUX.sh


That's it. The script will:
  1. Check that Python is installed
  2. Create a private Python environment (.venv)
  3. Install all dependencies (Flask, etc.)
  4. Auto-generate your encryption key (.env file)
  5. Start the dashboard
  6. Open your browser to http://127.0.0.1:8080

Login password the first time:   1234
(You'll be forced to change it immediately - this is normal.)


============================================================
  TROUBLESHOOTING - "Failed to fetch" / dashboard blank
============================================================

That error means the Python server crashed or never started.
99% of the time the cause is ONE of these:

  A) You opened webui/index.html directly by double-clicking it.
     --> WRONG. You must run START_HERE_WINDOWS.bat (or .sh)
         and then visit http://127.0.0.1:8080 in your browser.
         The dashboard needs the Python server running.

  B) Python isn't installed, or the "Add to PATH" box wasn't
     ticked during Python install.
     --> Reinstall Python from https://python.org and
         TICK "Add Python to PATH" on the first screen.

  C) Port 8080 is already in use.
     --> Open .env in Notepad, change  WEB_PORT=8080
         to e.g.  WEB_PORT=8090
         and visit http://127.0.0.1:8090

  D) The terminal said "can't find requirements.txt".
     --> You ran pip from the WRONG folder. The launcher
         scripts force the correct folder automatically -
         use them instead of running pip by hand.

  E) "SyntaxError" in Python.
     --> Your Python is too old. You need 3.10 or newer.
         Run:   python --version
         Upgrade from https://python.org if needed.


============================================================
  WHAT EACH FILE DOES (just for reference, you can ignore)
============================================================

  START_HERE_WINDOWS.bat    <- double-click this on Windows
  START_HERE_MAC_LINUX.sh   <- run this on Mac/Linux
  web.py                    <- the dashboard server
  main.py                   <- the Telegram bot (optional)
  .env                      <- your secret keys (auto-created)
  requirements.txt          <- list of Python packages needed
  webui/index.html          <- the dashboard web page
  bot/                      <- bot source code
  data/bot.db               <- your saved settings (auto-created)


============================================================
  STOPPING THE DASHBOARD
============================================================

Just close the black terminal window, or press Ctrl+C in it.


============================================================
  USING THE TELEGRAM BOT TOO (OPTIONAL)
============================================================

1. Talk to @BotFather on Telegram, type /newbot, follow steps,
   copy the token it gives you (looks like 12345:ABCdef...).
2. Open .env in Notepad.
3. Replace the placeholder on the TELEGRAM_BOT_TOKEN= line
   with your real token.
4. Save the file.
5. Open a SECOND terminal in this folder and run:
       .venv\Scripts\activate           (Windows)
       source .venv/bin/activate        (Mac/Linux)
       python main.py

The web dashboard and the Telegram bot share the same
database, so they stay in sync automatically.
