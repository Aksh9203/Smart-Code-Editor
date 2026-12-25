"""Offline smoke tests for the Flask backend in ``app.py``.

These tests:
  * need no secrets (a dummy ``GOOGLE_API_KEY`` is injected before import),
  * make zero network calls (Piston and Gemini are mocked; sockets are blocked in
    this process, and the subprocess tests make no network calls),
  * never touch ``instance/info.db`` (one throwaway SQLite file per session, with
    the schema dropped and recreated for each test).
"""

import hashlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

# Must be set BEFORE importing app: app.py reads it at import time and builds
# the Gemini client from it. load_dotenv() does not override existing values.
os.environ["GOOGLE_API_KEY"] = "test-dummy-key-not-real"
# app.py creates its tables at import time; keep that away from instance/info.db.
os.environ["DATABASE_URL"] = "sqlite:///" + (Path(tempfile.mkdtemp()) / "import.db").as_posix()

import app as app_module  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_DB = REPO_ROOT / "instance" / "info.db"


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="session", autouse=True)
def real_db_untouched():
    """Guard: the committed instance/info.db must be byte-identical after tests."""
    before = _sha256(REAL_DB)
    yield
    assert _sha256(REAL_DB) == before, "instance/info.db was modified by the tests"


def _import_app_copy(tmp_path, **env_overrides):
    """Import a copy of app.py in a fresh interpreter; return (stdout, last line)."""
    import shutil
    import subprocess
    import sys

    shutil.copy(REPO_ROOT / "app.py", tmp_path / "app.py")
    env = {k: v for k, v in os.environ.items() if k not in ("SECRET_KEY", "DATABASE_URL")}
    env.update(PYTHONDONTWRITEBYTECODE="1", **env_overrides)
    out = subprocess.run(
        [sys.executable, "-c", "import app; print(app.app.secret_key)"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout, out.stdout.strip().splitlines()[-1]


def test_api_key_is_not_printed_on_startup(tmp_path):
    stdout, _ = _import_app_copy(tmp_path, GOOGLE_API_KEY="sentinel-key-123")

    assert "sentinel-key-123" not in stdout


def test_secret_key_comes_from_env(tmp_path):
    _, key = _import_app_copy(tmp_path, SECRET_KEY="from-env-abc")

    assert key == "from-env-abc"


def test_secret_key_is_not_the_public_hardcoded_value(tmp_path):
    _, key = _import_app_copy(tmp_path)

    # The old key sat in a public repo, so anyone could sign session cookies.
    assert key != "secretkey_project"
    assert len(key) >= 32


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    """Fail loudly if anything tries to open a network connection."""

    def _blocked(*args, **kwargs):
        raise RuntimeError("Network access attempted during offline tests")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


@pytest.fixture(scope="session")
def _app_on_temp_db(tmp_path_factory):
    """Re-bind the real Flask app to a throwaway SQLite file, once per session.

    Flask-SQLAlchemy 3.x creates its engine inside init_app(), which already ran
    at import time against the DATABASE_URL temp file set at the top of this
    module. Re-register the extension (before the app serves any request, as
    Flask requires) so this session gets its own test.db.
    """
    flask_app = app_module.app
    db = app_module.db
    db_path = tmp_path_factory.mktemp("db") / "test.db"

    flask_app.extensions.pop("sqlalchemy", None)
    flask_app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path.as_posix()}"
    flask_app.config["TESTING"] = True
    db.init_app(flask_app)

    with flask_app.app_context():
        assert Path(db.engine.url.database).resolve() == db_path.resolve()

    yield flask_app

    with flask_app.app_context():
        db.engine.dispose()


@pytest.fixture()
def flask_app(_app_on_temp_db):
    """Fresh, empty schema on the temp DB for every test."""
    db = app_module.db
    with _app_on_temp_db.app_context():
        db.drop_all()
        db.create_all()

    yield _app_on_temp_db

    with _app_on_temp_db.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def client(flask_app):
    return flask_app.test_client()


def test_fresh_checkout_has_tables_without_running_main(tmp_path):
    # `flask run` / gunicorn import app.py without running its __main__ block.
    shutil.copy(REPO_ROOT / "app.py", tmp_path / "app.py")
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    code = (
        "import app; print(app.app.test_client().post('/register', json={"
        "'username': 'u', 'firstname': 'f', 'lastname': 'l', "
        "'email': 'e@x.com', 'password': 'p'}).status_code)"
    )

    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )

    assert out.stdout.strip().splitlines()[-1] == "200", out.stderr
    assert (tmp_path / "instance" / "info.db").exists()


@pytest.mark.parametrize("flask_debug, expected", [(None, False), ("1", True)])
def test_python_app_py_enables_debugger_only_on_request(tmp_path, flask_debug, expected):
    # The Werkzeug debugger runs arbitrary Python for anyone who can reach it.
    shutil.copy(REPO_ROOT / "app.py", tmp_path / "app.py")
    env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "FLASK_DEBUG")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if flask_debug:
        env["FLASK_DEBUG"] = flask_debug
    code = (
        "import flask, runpy; "
        "flask.Flask.run = lambda self, **kw: print('DEBUG=%s' % kw.get('debug')); "
        "runpy.run_path('app.py', run_name='__main__')"
    )

    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )

    assert out.stdout.strip().splitlines()[-1] == f"DEBUG={expected}", out.stderr


def _register(client, username="alice", password="s3cret-pass", **overrides):
    payload = {
        "username": username,
        "firstname": "Alice",
        "lastname": "Tester",
        "email": f"{username}@example.com",
        "password": password,
    }
    payload.update(overrides)
    return client.post("/register", json=payload)


def _login(client, username="alice", password="s3cret-pass"):
    _register(client, username=username, password=password)
    resp = client.post("/login", json={"username": username, "password": password})
    assert resp.get_json()["success"] is True


# --------------------------------------------------------------------------- #
# GET /
# --------------------------------------------------------------------------- #


def test_home_serves_html_shell(client):
    resp = client.get("/")

    assert resp.status_code == 200
    assert resp.mimetype == "text/html"
    html = resp.get_data(as_text=True)
    assert "<title>Smart Code Editor</title>" in html
    assert 'id="code-editor"' in html
    assert 'id="language-select"' in html
    assert 'id="output"' in html
    assert 'id="ai-response"' in html


def test_login_box_does_not_promise_email_login(client):
    # /login looks users up by username only; emails are not unique.
    html = client.get("/").get_data(as_text=True)

    assert 'id="login-user" placeholder="Username"' in html
    assert "Username or Email" not in html


# --------------------------------------------------------------------------- #
# /register
# --------------------------------------------------------------------------- #


def test_register_success_creates_user_with_hashed_password(client, flask_app):
    resp = _register(client, username="alice", password="s3cret-pass")

    assert resp.status_code == 200
    assert resp.get_json() == {"success": True, "message": "Account created"}

    with flask_app.app_context():
        user = app_module.User.query.filter_by(username="alice").one()
        assert user.email == "alice@example.com"
        assert user.password != "s3cret-pass"  # stored as a hash, not plaintext
        assert user.check_password("s3cret-pass")


def test_user_password_column_fits_generated_hash(client, flask_app):
    # Werkzeug's default scrypt hash is 162 chars; SQLite ignores VARCHAR(N),
    # but Postgres/MySQL reject hashes longer than the declared column width.
    assert _register(client, username="alice", password="s3cret-pass").status_code == 200

    with flask_app.app_context():
        user = app_module.User.query.filter_by(username="alice").one()
        max_len = app_module.User.password.type.length
        assert max_len is None or len(user.password) <= max_len


def test_register_duplicate_username_is_rejected(client, flask_app):
    assert _register(client, username="bob").get_json()["success"] is True

    resp = _register(client, username="bob", email="other@example.com")

    assert resp.status_code == 200
    assert resp.get_json() == {"success": False, "message": "Username is taken, try something new."}
    with flask_app.app_context():
        assert app_module.User.query.filter_by(username="bob").count() == 1


@pytest.mark.parametrize(
    "field", ["username", "firstname", "lastname", "email", "password"]
)
def test_register_rejects_missing_field(client, flask_app, field):
    resp = _register(client, **{field: None})

    assert resp.status_code == 400
    assert resp.get_json()["success"] is False
    with flask_app.app_context():
        assert app_module.User.query.count() == 0


def test_register_rejects_blank_username_and_password(client, flask_app):
    resp = _register(client, username="   ", password="")

    assert resp.status_code == 400
    assert resp.get_json()["success"] is False
    with flask_app.app_context():
        assert app_module.User.query.count() == 0


# --------------------------------------------------------------------------- #
# /login
# --------------------------------------------------------------------------- #


def test_login_valid_credentials(client):
    _register(client, username="carol", password="correct-horse")

    resp = client.post(
        "/login", json={"username": "carol", "password": "correct-horse"}
    )

    assert resp.status_code == 200
    assert resp.get_json() == {"success": True, "username": "carol"}
    with client.session_transaction() as sess:
        assert sess.get("username") == "carol"


def test_login_wrong_password(client):
    _register(client, username="dave", password="right-password")

    resp = client.post("/login", json={"username": "dave", "password": "wrong"})

    assert resp.status_code == 200
    assert resp.get_json() == {"success": False}
    with client.session_transaction() as sess:
        assert "username" not in sess


def test_login_unknown_user(client):
    resp = client.post("/login", json={"username": "nobody", "password": "x"})

    assert resp.status_code == 200
    assert resp.get_json() == {"success": False}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"json": {"username": "alice"}},
        {"json": {"password": "x"}},
        {"data": "null", "content_type": "application/json"},
        {"data": "not json", "content_type": "text/plain"},
    ],
)
def test_login_rejects_missing_credentials(client, kwargs):
    _register(client, username="alice")

    resp = client.post("/login", **kwargs)

    assert resp.status_code == 400
    assert resp.get_json()["success"] is False


def test_login_with_blank_credentials_fails_even_for_a_blank_account(
    client, flask_app
):
    # Old /register accepted username="" and password="", so such rows can exist.
    with flask_app.app_context():
        user = app_module.User(username="", firstname="a", lastname="b", email="e")
        user.set_password("")
        app_module.db.session.add(user)
        app_module.db.session.commit()

    resp = client.post("/login", json={"username": "", "password": ""})

    assert resp.status_code == 400
    assert resp.get_json()["success"] is False
    with client.session_transaction() as sess:
        assert "username" not in sess


# --------------------------------------------------------------------------- #
# /feedback
# --------------------------------------------------------------------------- #


def test_feedback_is_saved(client, flask_app):
    _login(client, username="erin")

    resp = client.post(
        "/feedback", json={"feedback": "Great editor!", "username": "erin"}
    )

    assert resp.status_code == 200
    assert resp.get_json() == {"success": True}
    with flask_app.app_context():
        rows = app_module.FeedbackUser.query.all()
        assert [(r.username, r.feedback) for r in rows] == [("erin", "Great editor!")]


def test_feedback_requires_login(client, flask_app):
    resp = client.post("/feedback", json={"feedback": "Anon note"})

    assert resp.status_code == 401
    assert resp.get_json() == {"success": False, "message": "Login required"}
    with flask_app.app_context():
        assert app_module.FeedbackUser.query.count() == 0


def test_feedback_username_comes_from_session_not_body(client, flask_app):
    _login(client, username="erin")

    client.post("/feedback", json={"feedback": "spoofed", "username": "alice"})

    with flask_app.app_context():
        assert app_module.FeedbackUser.query.one().username == "erin"


# --------------------------------------------------------------------------- #
# /run  (Piston API mocked)
# --------------------------------------------------------------------------- #


class _FakePistonResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.ok = status_code < 400

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def test_run_forwards_code_to_piston_and_returns_result(client, monkeypatch):
    calls = []
    piston_payload = {
        "language": "python",
        "version": "3.10.0",
        "run": {"stdout": "hi\n", "stderr": "", "output": "hi\n", "code": 0},
    }

    def fake_post(url, json=None, **kwargs):
        calls.append({"url": url, "json": json})
        return _FakePistonResponse(piston_payload)

    monkeypatch.setattr(app_module.requests, "post", fake_post)
    # The README tells users to set PISTON_API_URL in .env; this test checks the default.
    monkeypatch.delenv("PISTON_API_URL", raising=False)

    resp = client.post("/run", json={"code": "print('hi')", "language": "python"})

    assert resp.status_code == 200
    assert resp.get_json() == piston_payload
    assert len(calls) == 1
    assert calls[0]["url"] == "https://emkc.org/api/v2/piston/execute"
    assert calls[0]["json"] == {
        "language": "python",
        "version": "3.10.0",
        "files": [{"content": "print('hi')"}],
    }


def test_run_reports_upstream_errors_as_output(client, monkeypatch):
    def failing_post(*args, **kwargs):
        raise ConnectionError("piston unreachable")

    monkeypatch.setattr(app_module.requests, "post", failing_post)

    resp = client.post("/run", json={"code": "print(1)", "language": "python"})

    assert resp.status_code == 502
    assert resp.get_json() == {"run": {"output": "Error: piston unreachable"}}


def test_run_surfaces_upstream_http_error(client, monkeypatch):
    # The public Piston API has answered 401 like this since it went
    # whitelist-only on 2026-02-15. The UI used to show only "Error running code."
    monkeypatch.setattr(
        app_module.requests,
        "post",
        lambda *a, **k: _FakePistonResponse(
            {"message": "Public Piston API is now whitelist only"}, status_code=401
        ),
    )

    resp = client.post("/run", json={"code": "print(1)", "language": "python"})

    assert resp.status_code == 502
    assert resp.get_json() == {
        "run": {
            "output": "Code execution service error (HTTP 401): "
            "Public Piston API is now whitelist only"
        }
    }


def test_run_surfaces_non_json_upstream_error(client, monkeypatch):
    monkeypatch.setattr(
        app_module.requests,
        "post",
        lambda *a, **k: _FakePistonResponse(
            ValueError("Expecting value"), status_code=502
        ),
    )

    resp = client.post("/run", json={"code": "print(1)", "language": "python"})

    assert resp.status_code == 502
    assert resp.get_json() == {
        "run": {"output": "Code execution service error (HTTP 502): no details"}
    }


def test_run_uses_timeout_and_piston_api_url(client, monkeypatch):
    calls = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        return _FakePistonResponse({"run": {"output": "1"}})

    monkeypatch.setattr(app_module.requests, "post", fake_post)
    monkeypatch.setenv("PISTON_API_URL", "http://localhost:2000/api/v2/execute")

    resp = client.post("/run", json={"code": "print(1)", "language": "python"})

    assert resp.status_code == 200
    assert calls[0][0] == "http://localhost:2000/api/v2/execute"
    assert calls[0][1]["timeout"] == 20


# --------------------------------------------------------------------------- #
# /ask_ai  (Gemini client mocked)
# --------------------------------------------------------------------------- #


class _FakeGeminiResponse:
    def __init__(self, parsed):
        self.parsed = parsed



def test_app_starts_without_gemini_key(tmp_path):
    import shutil
    import subprocess
    import sys

    shutil.copy(REPO_ROOT / "app.py", tmp_path / "app.py")
    shutil.copytree(REPO_ROOT / "templates", tmp_path / "templates")
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GEMINI_API_KEY", "DATABASE_URL")
    }
    # Empty, not absent, so a developer's local .env cannot fill it in.
    env.update(GOOGLE_API_KEY="", PYTHONDONTWRITEBYTECODE="1")

    out = subprocess.run(
        [sys.executable, "-c", "import app; print(app.app.test_client().get('/').status_code)"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120,
    )

    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().splitlines()[-1] == "200"


def test_ask_ai_without_gemini_key_says_so(client, monkeypatch):
    monkeypatch.setattr(app_module, "client", None)
    _register(client, username="frank", password="pw")
    client.post("/login", json={"username": "frank", "password": "pw"})

    resp = client.post(
        "/ask_ai", json={"language": "python", "code": "x = 1", "question": "?"}
    )

    assert resp.status_code == 503
    assert resp.get_json() == {
        "answer": "AI is not configured on this server: GOOGLE_API_KEY is not set.",
        "solution": "",
    }


def test_ask_ai_returns_structured_answer(client, monkeypatch):
    _login(client)
    calls = []

    def fake_generate_content(**kwargs):
        calls.append(kwargs)
        return _FakeGeminiResponse(
            app_module.AIResponse(
                solution_code="print('fixed')",
                explanation="Added the missing closing parenthesis.",
            )
        )

    monkeypatch.setattr(
        app_module.client.models, "generate_content", fake_generate_content
    )

    resp = client.post(
        "/ask_ai",
        json={
            "language": "python",
            "code": "print('fixed'",
            "question": "Why does this fail?",
        },
    )

    assert resp.status_code == 200
    assert resp.get_json() == {
        "answer": "Added the missing closing parenthesis.",
        "solution": "print('fixed')",
    }
    assert len(calls) == 1
    call = calls[0]
    assert call["model"] == "gemini-2.5-flash"
    assert call["config"]["response_mime_type"] == "application/json"
    assert call["config"]["response_schema"] is app_module.AIResponse
    assert "print('fixed'" in call["contents"]
    assert "Why does this fail?" in call["contents"]


def test_ask_ai_requires_login(client, monkeypatch):
    calls = []
    monkeypatch.setattr(
        app_module.client.models, "generate_content", lambda **kw: calls.append(kw)
    )

    resp = client.post(
        "/ask_ai", json={"language": "python", "code": "x = 1", "question": "?"}
    )

    assert resp.status_code == 401
    assert resp.get_json() == {"answer": "Please log in to use Ask AI.", "solution": ""}
    assert calls == []  # no Gemini quota spent on anonymous callers


def test_ask_ai_reports_model_errors(client, monkeypatch):
    _login(client)

    def failing_generate_content(**kwargs):
        raise RuntimeError("quota exceeded")

    monkeypatch.setattr(
        app_module.client.models, "generate_content", failing_generate_content
    )

    resp = client.post(
        "/ask_ai", json={"language": "python", "code": "x = 1", "question": "?"}
    )

    assert resp.status_code == 200
    assert resp.get_json() == {
        "answer": "Error generating response: quota exceeded",
        "solution": "",
    }


def test_ask_ai_handles_unparseable_model_output(client, monkeypatch):
    # The SDK sets .parsed to None when the reply does not match the schema.
    monkeypatch.setattr(
        app_module.client.models,
        "generate_content",
        lambda **kwargs: _FakeGeminiResponse(None),
    )
    _register(client, username="gina", password="pw")
    client.post("/login", json={"username": "gina", "password": "pw"})

    resp = client.post(
        "/ask_ai", json={"language": "python", "code": "x = 1", "question": "?"}
    )

    assert resp.status_code == 502
    assert resp.get_json() == {
        "answer": "The AI did not return a usable answer. Please try again.",
        "solution": "",
    }


# --------------------------------------------------------------------------- #
# /run_tests  (Piston API mocked)
# --------------------------------------------------------------------------- #


def _piston_program(behaviour):
    """Fake Piston: behaviour(stdin) -> the "run" (and optional "compile") payload."""
    calls = []

    def fake_post(url, json=None, **kwargs):
        calls.append(json)
        return _FakePistonResponse(behaviour(json.get("stdin", "")))

    return fake_post, calls


def _run_step(stdout="", stderr="", code=0, signal=None, message=None):
    return {"run": {"stdout": stdout, "stderr": stderr, "code": code, "signal": signal,
                    "message": message}}


def _run_tests(client, tests, language="python", code="print(int(input()) * 2)"):
    _login(client, username="tester")
    return client.post(
        "/run_tests", json={"code": code, "language": language, "tests": tests}
    )


def test_run_tests_reports_each_case_and_forwards_stdin(client, monkeypatch):
    fake_post, calls = _piston_program(lambda stdin: _run_step(f"{int(stdin) * 2}\n"))
    monkeypatch.setattr(app_module.requests, "post", fake_post)

    resp = _run_tests(
        client, [{"input": "2", "expected": "4"}, {"input": "3", "expected": "7"}]
    )

    assert resp.status_code == 200
    body = resp.get_json()
    assert (body["passed"], body["total"]) == (1, 2)
    assert [r["passed"] for r in body["results"]] == [True, False]
    assert body["results"][1]["actual"] == "6\n"
    assert body["results"][1]["expected"] == "7"
    assert [c["stdin"] for c in calls] == ["2", "3"]
    assert all(c["language"] == "python" and c["version"] == "3.10.0" for c in calls)


@pytest.mark.parametrize(
    "stdout, expected, passed",
    [
        ("a  \r\nb\r\n\r\n", "a\nb", True),  # CRLF, trailing spaces, trailing blank lines
        ("a\nb", "a\nb\n", True),
        (" a\n", "a", False),  # leading whitespace still counts
        ("a b\n", "a  b", False),  # inner whitespace still counts
    ],
)
def test_run_tests_output_comparison(client, monkeypatch, stdout, expected, passed):
    fake_post, _ = _piston_program(lambda stdin: _run_step(stdout))
    monkeypatch.setattr(app_module.requests, "post", fake_post)

    resp = _run_tests(client, [{"input": "", "expected": expected}])

    assert resp.get_json()["results"][0]["passed"] is passed


def test_run_tests_fails_a_case_that_crashes_or_times_out(client, monkeypatch):
    outcomes = {"crash": _run_step("4\n", stderr="Traceback...", code=1),
                "slow": _run_step("4\n", code=None, signal="SIGKILL",
                                  message="Time limit exceeded (wall clock)")}
    fake_post, _ = _piston_program(lambda stdin: outcomes[stdin])
    monkeypatch.setattr(app_module.requests, "post", fake_post)

    resp = _run_tests(
        client, [{"input": "crash", "expected": "4"}, {"input": "slow", "expected": "4"}]
    )

    crash, slow = resp.get_json()["results"]
    assert (crash["passed"], crash["exit_code"], crash["stderr"]) == (False, 1, "Traceback...")
    assert (slow["passed"], slow["signal"]) == (False, "SIGKILL")
    assert slow["message"] == "Time limit exceeded (wall clock)"


def test_run_tests_stops_at_a_compile_error(client, monkeypatch):
    # Shape recorded from a self-hosted Piston (gcc 10.2.0). Java 15 has no compile
    # stage in Piston; its compile errors arrive as a failed run with stderr.
    error = "file0.code.cpp:1:21: error: 'x' was not declared in this scope\n"
    fake_post, calls = _piston_program(
        lambda stdin: {
            "compile": {"stdout": "", "stderr": error, "output": error, "code": 1, "signal": None},
            "run": {"stdout": "", "stderr": error, "output": error, "code": 1, "signal": None},
        }
    )
    monkeypatch.setattr(app_module.requests, "post", fake_post)

    resp = _run_tests(
        client, [{"input": "1", "expected": "2"}, {"input": "2", "expected": "4"}],
        language="cpp",
    )

    assert resp.status_code == 200
    assert resp.get_json() == {
        "passed": 0, "total": 2, "compile_error": error, "results": []
    }
    assert len(calls) == 1  # every later case would fail the same way


def test_run_tests_surfaces_execution_service_errors(client, monkeypatch):
    monkeypatch.setattr(
        app_module.requests,
        "post",
        lambda *a, **k: _FakePistonResponse({"message": "whitelist only"}, status_code=401),
    )

    resp = _run_tests(client, [{"input": "1", "expected": "2"}])

    assert resp.status_code == 502
    assert resp.get_json() == {
        "error": "Code execution service error (HTTP 401): whitelist only"
    }


@pytest.mark.parametrize(
    "body",
    [
        None,
        {"code": "x", "language": "python"},
        {"code": "x", "language": "python", "tests": []},
        {"code": "x", "language": "python", "tests": [{"input": "", "expected": ""}] * 11},
        {"code": "x", "language": "python", "tests": [{"input": 1, "expected": "1"}]},
        {"code": "x", "language": "python", "tests": [{"input": "1"}]},
        {"code": "x", "language": "python", "tests": ["1"]},
        {"code": "x", "language": "ruby", "tests": [{"input": "", "expected": ""}]},
        {"code": None, "language": "python", "tests": [{"input": "", "expected": ""}]},
    ],
)
def test_run_tests_rejects_bad_requests_without_calling_piston(client, monkeypatch, body):
    calls = []
    monkeypatch.setattr(app_module.requests, "post", lambda *a, **k: calls.append(a))
    _login(client, username="tester")

    resp = client.post("/run_tests", json=body)

    assert resp.status_code == 400
    assert "error" in resp.get_json()
    assert calls == []


def test_page_has_test_case_panel(client):
    html = client.get("/").get_data(as_text=True)

    assert 'id="test-cases"' in html
    assert 'id="run-tests"' in html
    assert 'id="test-results"' in html


# --------------------------------------------------------------------------- #
# Claude-only review panel, round 1: findings reproduced by a run
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("path", ["/run", "/feedback", "/ask_ai", "/run_tests"])
@pytest.mark.parametrize("raw", ["null", "[1]"])
def test_non_object_json_body_is_a_400_not_a_500(client, monkeypatch, path, raw):
    calls = []
    monkeypatch.setattr(app_module.requests, "post", lambda *a, **k: calls.append(a))
    _login(client, username="panel")

    resp = client.post(path, data=raw, content_type="application/json")

    assert resp.status_code == 400
    assert calls == []


@pytest.mark.parametrize(
    "body",
    [{"language": "python"}, {"code": 1, "language": "python"}, {"code": "x", "language": "ruby"}],
)
def test_run_rejects_bad_input_without_calling_piston(client, monkeypatch, body):
    calls = []
    monkeypatch.setattr(app_module.requests, "post", lambda *a, **k: calls.append(a))

    resp = client.post("/run", json=body)

    assert resp.status_code == 400
    assert "Error" in resp.get_json()["run"]["output"]
    assert calls == []


@pytest.mark.parametrize("feedback", [None, "", "   ", {"a": 1}, "x" * 1001])
def test_feedback_rejects_missing_blank_or_oversized_text(client, flask_app, feedback):
    _login(client, username="erin")

    resp = client.post("/feedback", json={} if feedback is None else {"feedback": feedback})

    assert resp.status_code == 400
    assert resp.get_json()["success"] is False
    with flask_app.app_context():
        assert app_module.FeedbackUser.query.count() == 0


def test_feedback_accepts_exactly_1000_characters(client, flask_app):
    _login(client, username="erin")

    assert client.post("/feedback", json={"feedback": "x" * 1000}).status_code == 200


def test_usernames_ignore_surrounding_spaces(client, flask_app):
    assert _register(client, username=" bob ").get_json()["success"] is True

    login = client.post("/login", json={"username": "bob", "password": "s3cret-pass"})
    again = _register(client, username="bob")

    assert login.get_json() == {"success": True, "username": "bob"}
    assert again.get_json() == {"success": False, "message": "Username is taken, try something new."}
    with flask_app.app_context():
        assert [u.username for u in app_module.User.query.all()] == ["bob"]


def test_register_rejects_usernames_over_50_characters(client, flask_app):
    resp = _register(client, username="u" * 51)

    assert resp.status_code == 400
    with flask_app.app_context():
        assert app_module.User.query.count() == 0


def test_run_tests_requires_login(client, monkeypatch):
    calls = []
    monkeypatch.setattr(app_module.requests, "post", lambda *a, **k: calls.append(a))

    resp = client.post(
        "/run_tests",
        json={"code": "x", "language": "python", "tests": [{"input": "", "expected": ""}]},
    )

    assert resp.status_code == 401
    assert resp.get_json() == {"error": "Please log in to run tests."}
    assert calls == []


def test_ai_answer_is_sanitized_before_it_reaches_the_page(client):
    # No JS test runner here, so this pins the wiring: pinned libraries with SRI,
    # and the AI answer passes through DOMPurify before innerHTML.
    html = client.get("/").get_data(as_text=True)
    script = client.get("/static/script.js").get_data(as_text=True)

    assert "cdnjs.cloudflare.com/ajax/libs/marked/15.0.12/marked.min.js" in html
    assert "cdnjs.cloudflare.com/ajax/libs/dompurify/3.2.6/purify.min.js" in html
    assert "cdn.jsdelivr.net/npm/marked/" not in html  # the old unpinned "latest" URL
    # Hashes of the cdnjs files, computed with `openssl dgst -sha384 -binary | openssl base64 -A`.
    assert 'integrity="sha384-948ahk4ZmxYVYOc+rxN1H2gM1EJ2Duhp7uHtZ4WSLkV4Vtx5MUqnV+l7u9B+jFv+"' in html
    assert 'integrity="sha384-JEyTNhjM6R1ElGoJns4U2Ln4ofPcqzSsynQkmEc/KGy6336qAZl70tDLufbkla+3"' in html
    assert "aiBox.innerHTML = DOMPurify.sanitize(marked.parse(formattedResponse));" in script
    assert "aiBox.innerHTML = marked.parse(" not in script


@pytest.mark.parametrize("path", ["/run", "/run_tests", "/ask_ai"])
@pytest.mark.parametrize("language", [["python"], {"a": 1}])
def test_non_string_language_is_a_400_not_a_500(client, monkeypatch, path, language):
    # Found by the review panel, round 2: unhashable values crashed `language in VERSIONS`.
    calls = []
    monkeypatch.setattr(app_module.requests, "post", lambda *a, **k: calls.append(a))
    _login(client, username="panel")

    resp = client.post(path, json={
        "code": "print(1)", "language": language, "question": "?",
        "tests": [{"input": "", "expected": "1"}],
    })

    assert resp.status_code == 400
    assert calls == []
