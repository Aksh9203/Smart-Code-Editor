# Smart Code Editor

[![CI](https://github.com/Aksh9203/Smart-Code-Editor/actions/workflows/ci.yml/badge.svg)](https://github.com/Aksh9203/Smart-Code-Editor/actions/workflows/ci.yml)

A browser code editor with an AI tutor. You write or upload Python, JavaScript, Java or C++, run it on a [Piston](https://github.com/engineer-man/piston) server, and ask Google Gemini about it. Gemini replies with an explanation and a corrected version of the code.

## Features

* **Editor:** CodeMirror 5 with syntax highlighting, line numbers and auto-indentation for Python, JavaScript, Java and C++. You can load a `.py`, `.js`, `.java` or `.cpp` file from disk.
* **Run code:** the backend sends the code to a Piston server, which runs it in its sandbox and returns the output. The public Piston API at emkc.org has not been open to the public since 15 February 2026, so you need to run your own Piston server (see [Running code](#running-code)).
* **Test cases:** log in, add up to 10 pairs of input (stdin) and expected output, then run them all with **Run Tests**. Each case is a separate Piston run. The comparison ignores line endings, trailing whitespace and trailing blank lines. A case passes only if the output matches and the program exits with code 0 within Piston's limits. A default Piston allows 3 s of run time and 1024 bytes of stdout (newlines included), and kills a program that prints more, so such a case always fails. For each failing case the panel shows the expected and actual output, stderr, and Piston's reason (for example `Time limit exceeded`). In C++, a compile error is reported once and the remaining cases are skipped. Java is different: Piston compiles Java as part of each run, so a Java compile error makes every case fail, with the compiler output in stderr.
* **Ask AI:** sends the code, the language and your question to Gemini 2.5 Flash. The reply must match a fixed schema (an explanation plus code), and the page shows it as Markdown.
* **Accounts:** sign-up and login. Passwords are stored as salted hashes (Werkzeug, scrypt). Ask AI, Run Tests and feedback require login, and the server checks the session. Plain **Run** works without an account.
* **Feedback:** logged-in users can leave feedback, which is stored in SQLite.
* Dark (Dracula) theme.

## Quick start

You need Python 3.12 (the version CI uses), git, and Docker (only to run code).

```bash
git clone https://github.com/Aksh9203/Smart-Code-Editor.git
cd Smart-Code-Editor
python -m venv .venv
source .venv/bin/activate        # Git Bash: source .venv/Scripts/activate
                                 # PowerShell or cmd: .venv\Scripts\activate
pip install -r requirements.txt
```

Create a `.env` file in the repo root:

```text
GOOGLE_API_KEY=your-gemini-api-key
SECRET_KEY=any-long-random-string
```

Start the server and open http://127.0.0.1:5000:

```bash
python app.py
```

If you don't have a Gemini key, leave the `GOOGLE_API_KEY` line out (don't keep the placeholder). The server then prints `Something is wrong. API key is not found` at startup. That message is expected and harmless: the editor, login and feedback still work, and Ask AI replies that AI is not configured. **Run** needs a Piston server.

### Running code

Start Piston with Docker. This command comes from Piston's readme. Run it from an empty folder, because it mounts the current folder at `/piston`:

```bash
docker run --privileged -v $PWD:/piston -dit -p 2000:2000 --name piston_api ghcr.io/engineer-man/piston
```

On Windows in Git Bash, Git Bash rewrites `/piston` into a Windows path. Run this instead:

```bash
MSYS_NO_PATHCONV=1 docker run --privileged -v "$(pwd -W):/piston" -dit -p 2000:2000 --name piston_api ghcr.io/engineer-man/piston
```

To start Piston again later, run `docker start piston_api` instead. Running `docker run` again fails, because the name `piston_api` is already taken.

Piston starts with no languages installed. Install the exact versions that `app.py` asks for. The loop is bash (on Windows, use Git Bash), and each install can take a couple of minutes:

```bash
for pkg in python:3.10.0 node:18.15.0 java:15.0.2 gcc:10.2.0; do
  curl -s -X POST http://localhost:2000/api/v2/packages \
    -H "Content-Type: application/json" \
    -d "{\"language\": \"${pkg%%:*}\", \"version\": \"${pkg##*:}\"}"
  echo
done
```

Then add the URL to `.env` and restart the app:

```text
PISTON_API_URL=http://localhost:2000/api/v2/execute
```

If Piston can't be reached, the output panel shows the connection error. If Piston returns an error, the panel shows the HTTP status and Piston's message.

## Configuration

All settings come from environment variables. The app also reads them from `.env`.

| Variable | Default | Purpose |
|---|---|---|
| `GOOGLE_API_KEY` | none | Gemini API key. Without it, Ask AI is turned off. |
| `SECRET_KEY` | random on each start | Signs session cookies. Set it, or everyone is logged out on each restart and each worker uses a different key. |
| `PISTON_API_URL` | `https://emkc.org/api/v2/piston/execute` | Piston execute endpoint. The public default now needs an access key, and this app can't send one, so set this to your own Piston server. |
| `DATABASE_URL` | `sqlite:///info.db` (stored in `instance/info.db`) | SQLAlchemy database URI. The app creates its tables on startup. |
| `FLASK_DEBUG` | off | Set to `1` to turn on the Werkzeug debugger and auto-reload. Never set it on a public server. |

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

The tests are in `tests/test_smoke.py` and run offline. Gemini and Piston are mocked. Sockets are blocked in the test process, and the tests that start a subprocess make no network calls. Each test starts with an empty schema in a temporary database, and a check confirms `instance/info.db` is unchanged after the run. CI runs the same suite on every pull request to `main`.

`test.py` in the repo root is not part of the suite. It is a manual script that makes one live Gemini call to check your key.

## How it works

```mermaid
graph TD
    User[User] -->|Interacts| Client[Browser<br>HTML / JS / CodeMirror]

    subgraph "Application server"
        Client <-->|HTTP JSON| Flask[Flask backend<br>app.py]
        Flask <-->|SQLAlchemy| DB[(SQLite<br>instance/info.db)]
    end

    subgraph "External services"
        Flask <-->|Run code| Piston[Piston API<br>PISTON_API_URL]
        Flask <-->|Ask AI| Gemini[Google Gemini API]
    end
```

* **Sign-up and login:** the browser sends the credentials to Flask, which hashes the password with Werkzeug before storing it in SQLite. A successful login stores the username in Flask's signed session cookie.
* **Run:** `/run` sends the code and a fixed runtime version to Piston, which runs it in its sandbox and returns the output.
* **Ask AI:** `/ask_ai` builds a prompt from the code, the language and the question, and asks Gemini for JSON that matches a Pydantic schema. The browser renders the explanation and code as Markdown with `marked`, then sanitizes the HTML with DOMPurify before showing it.

The frontend uses HTML, CSS, JavaScript, CodeMirror 5, `marked` and DOMPurify (`marked` and DOMPurify are pinned with integrity hashes). The backend uses Python, Flask, Flask-SQLAlchemy, the Google GenAI SDK and `requests`.

## Known limits

* The browser forgets that you are logged in when you reload the page, even though the session cookie is still valid. There is no logout.
* There is no rate limiting on login, sign-up, Run or Ask AI.
* The layout is a fixed two-column split and is not built for phones.
* Test cases run one after another, and Piston recompiles C++ for every case. On the test machine (Docker Desktop on Windows 11), two C++ cases took about 13 s, against under 2 s for the other languages.

## Project structure

```text
Smart-Code-Editor/
├── app.py                 # Flask backend: routes, models, Piston and Gemini calls
├── templates/index.html   # Page markup
├── static/script.js       # Editor setup, file upload, fetch calls, modals
├── static/style.css       # Dracula-themed styles
├── tests/test_smoke.py    # Offline test suite
├── test.py                # Manual live Gemini key check (not run by CI)
├── instance/info.db       # SQLite database
├── requirements.txt       # Runtime dependencies
├── requirements-dev.txt   # Adds pytest
├── pytest.ini
├── .github/workflows/ci.yml
└── LICENSE
```

The repo also contains a committed `venv/`, a `__pycache__/` folder and a populated `instance/info.db`, all added by mistake. Ignore them, and make your own `.venv` as shown above.

## License

[MIT](LICENSE)
