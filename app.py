import os
import secrets
import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, request, render_template, session
from google import genai
from pydantic import BaseModel, Field
from werkzeug.security import generate_password_hash, check_password_hash
from flask_sqlalchemy import SQLAlchemy


# Load environment variables
load_dotenv()

app = Flask(__name__)
# shortcut: the random fallback logs everyone out on restart and differs per worker; set SECRET_KEY when deploying.
app.secret_key = os.getenv("SECRET_KEY") or secrets.token_hex(32)

# Access the API key
api_key = os.getenv('GOOGLE_API_KEY')
if not api_key:
    print(f"Something is wrong. API key is not found")

# We create the client once. Without a key the rest of the app still works; /ask_ai says AI is off.
client = genai.Client(api_key=api_key) if api_key else None

# Configure SQLAlchemy
app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv("DATABASE_URL", "sqlite:///info.db")
db = SQLAlchemy(app)

# # Database Model

class FeedbackUser(db.Model):
    id = db.Column(db.Integer,primary_key=True)
    feedback = db.Column(db.String(1000))
    username = db.Column(db.String(50),nullable=False)

class User(db.Model):
    id = db.Column(db.Integer,primary_key=True)
    firstname = db.Column(db.String(50),nullable=False)
    lastname = db.Column(db.String(50),nullable=False)
    username = db.Column(db.String(50),unique=True,nullable=False)
    email = db.Column(db.String(50),nullable=False)
    password = db.Column(db.String(150),nullable=False)

    def set_password(self,password):
        self.password = generate_password_hash(password)

    def check_password(self,password):
        return check_password_hash(self.password, password)

# Runs on import, so `flask run` and WSGI servers get the tables too, not only `python app.py`.
with app.app_context():
    db.create_all()


def json_body():
    """The request's JSON object, or {} for a missing, non-JSON or non-object body."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def required_fields(*names):
    """Values of the named JSON body fields, or None if any is missing or blank."""
    data = json_body()
    values = [data.get(name) for name in names]
    return values if all(isinstance(v, str) and v.strip() for v in values) else None


@app.route('/login', methods=['POST'])
def login():
    fields = required_fields('username', 'password')
    if fields is None:
        return jsonify({"success": False, "message": "Username and password are required"}), 400
    username, password = fields
    username = username.strip()  # " bob" and "bob" are the same account

    user = User.query.filter_by(username=username).first()

    if user and user.check_password(password):
        session['username'] = username
        return jsonify({"success": True, "username": username})
    else:
        return jsonify({"success": False})
    
@app.route('/register', methods=['POST'])
def register():
    fields = required_fields('username', 'firstname', 'lastname', 'email', 'password')
    if fields is None:
        return jsonify({"success": False, "message": "All fields are required"}), 400
    username, firstname, lastname, email, password = fields
    username = username.strip()
    if len(username) > 50:  # User.username is String(50)
        return jsonify({"success": False, "message": "Username must be at most 50 characters"}), 400

    user = User.query.filter_by(username=username).first()

    if user:
        return jsonify({"success": False, "message": "Username is taken, try something new."})
    else:
        new_user = User(username=username, firstname=firstname, lastname=lastname, email=email)
        new_user.set_password(password)
        
        db.session.add(new_user)
        db.session.commit()
        return jsonify({"success": True, "message": "Account created"})


@app.route('/feedback', methods=['POST'])
def feedback():
    username = session.get('username')  # set by /login; never trust a username sent by the client
    if not username:
        return jsonify({"success": False, "message": "Login required"}), 401

    fields = required_fields('feedback')
    if fields is None or len(fields[0]) > 1000:  # FeedbackUser.feedback is String(1000)
        return jsonify({"success": False, "message": "Feedback must be 1-1000 characters"}), 400
    user_msg = fields[0]

    new_feedback = FeedbackUser(feedback=user_msg, username=username)

    db.session.add(new_feedback)
    db.session.commit()

    return jsonify({"success":True})
  

# Structure for the AI Response 
class AIResponse(BaseModel):
    """Structure for the AI's coding assistance response."""
    solution_code: str = Field(
        description="The corrected or requested Python/Java/C++/JS code snippet. It should be complete and runnable."
    )
    explanation: str = Field(
        description="A clear, concise explanation of what changed, why the error occurred, or how the logic works."
    )

@app.route('/')
def home():
    return render_template('index.html')

# Piston runtime version for each language the editor offers.
VERSIONS = {
    "python": "3.10.0",
    "javascript": "18.15.0",
    "java": "15.0.2",
    "cpp": "10.2.0"
}
MAX_TEST_CASES = 10  # each case is a separate Piston run


def supported_language(language):
    # isinstance first: a JSON list or object is unhashable and would crash the `in` check.
    return isinstance(language, str) and language in VERSIONS


def execute(code, language, stdin=None):
    """Run code on Piston. Returns (result, None) on success or (None, error message)."""
    payload = {
        "language": language,
        "version": VERSIONS.get(language),
        "files": [{"content": code}]
    }
    if stdin is not None:
        payload["stdin"] = stdin
    try:
        # Public emkc.org Piston is whitelist-only since 2026-02-15; point this at a self-hosted Piston.
        response = requests.post(os.getenv("PISTON_API_URL", "https://emkc.org/api/v2/piston/execute"),
                                 json=payload, timeout=20)  # Piston's own limits are ~10s compile + 3s run
    except Exception as e:
        return None, f"Error: {str(e)}"

    try:
        result = response.json()
    except ValueError:
        result = {}
    if not response.ok or "run" not in result:
        detail = result.get("message") or "no details"
        return None, f"Code execution service error (HTTP {response.status_code}): {detail}"
    return result, None


@app.route('/run', methods=['POST'])
def run():
    data = json_body()
    code, language = data.get('code'), data.get('language', 'python')
    if not isinstance(code, str) or not supported_language(language):
        return jsonify({"run": {"output": "Error: send 'code' as a string and 'language' as one of "
                                          + ", ".join(VERSIONS) + "."}}), 400
    result, error = execute(code, language)
    if error:
        return jsonify({"run": {"output": error}}), 502
    return jsonify(result)


def normalize_output(text):
    """Ignore CRLF, trailing whitespace and trailing blank lines; keep everything else."""
    return "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").rstrip().split("\n"))


@app.route('/run_tests', methods=['POST'])
def run_tests():
    # Up to 10 Piston runs per request, so graded runs need an account (plain /run stays open).
    if not session.get('username'):
        return jsonify({"error": "Please log in to run tests."}), 401

    data = json_body()
    code, language, tests = data.get('code'), data.get('language'), data.get('tests')
    valid = (
        isinstance(code, str) and supported_language(language)
        and isinstance(tests, list) and 1 <= len(tests) <= MAX_TEST_CASES
        and all(isinstance(t, dict) and isinstance(t.get('input'), str) and isinstance(t.get('expected'), str)
                for t in tests)
    )
    if not valid:
        return jsonify({"error": f"Send code, a supported language and 1-{MAX_TEST_CASES} tests, "
                                 "each with string 'input' and 'expected'."}), 400

    results = []
    for case in tests:
        result, error = execute(code, language, case['input'])
        if error:
            return jsonify({"error": error}), 502
        compile_step = result.get('compile') or {}
        if compile_step.get('code'):  # every later case would fail to compile the same way
            return jsonify({"passed": 0, "total": len(tests),
                            "compile_error": compile_step.get('output', ''), "results": []})
        run_step = result['run']
        actual = run_step.get('stdout') or ''
        results.append({
            "passed": run_step.get('code') == 0 and run_step.get('signal') is None
                      and normalize_output(actual) == normalize_output(case['expected']),
            "input": case['input'],
            "expected": case['expected'],
            "actual": actual,
            "stderr": run_step.get('stderr') or '',
            "exit_code": run_step.get('code'),
            "signal": run_step.get('signal'),
            "message": run_step.get('message'),  # Piston's reason, e.g. "Time limit exceeded (wall clock)"
        })
    return jsonify({"passed": sum(r['passed'] for r in results), "total": len(results), "results": results})

@app.route('/ask_ai', methods=['POST'])
def ask_ai():
    if not session.get('username'):
        return jsonify({"answer": "Please log in to use Ask AI.", "solution": ""}), 401

    data = json_body()
    language = data.get('language')
    code = data.get('code')
    question = data.get('question')
    if not (isinstance(code, str) and isinstance(question, str) and supported_language(language)):
        return jsonify({"answer": "Send 'code' and 'question' as strings and a supported 'language'.",
                        "solution": ""}), 400

    # Prompt
    prompt = f"""
    You are an expert Coding Tutor.
    The user has written the following code in {language} language, Suggest soutions for {language} language only:
    ---
    {code}
    ---
    
    The User asked: "{question}"
    
    Provide the corrected code (or the code they asked for) and a clear explanation.
    """

    if client is None:
        return jsonify({"answer": "AI is not configured on this server: GOOGLE_API_KEY is not set.", "solution": ""}), 503

    try:
        # Call Gemini with Strict JSON Schema
        response = client.models.generate_content(
            model='gemini-2.5-flash',
            contents=prompt,
            config={
                "response_mime_type": "application/json",
                "response_schema": AIResponse,
            }
        )

        # Parse the JSON response securely using Pydantic
        # This guarantees you get exactly the fields you asked for.
        ai_data = response.parsed # The SDK automatically parses it into the AIResponse object
        if ai_data is None:  # reply did not match the schema (e.g. blocked or truncated)
            return jsonify({"answer": "The AI did not return a usable answer. Please try again.", "solution": ""}), 502
        
        # Return structured data to Frontend
        # We send back 'answer' (explanation) and 'solution' (code) separately
        return jsonify({
            "answer": ai_data.explanation,
            "solution": ai_data.solution_code
        })

    except Exception as e:
        print(f"AI Error: {e}")
        return jsonify({"answer": f"Error generating response: {str(e)}", "solution": ""})

if __name__ == '__main__':
    app.run(debug=os.getenv("FLASK_DEBUG") == "1")