import streamlit as st
import os
import json
import random
import string
import time
import re
import base64
import pandas as pd
import matplotlib.pyplot as plt
import sqlite3
import shutil
from PIL import Image
from groq import Groq
from datetime import datetime
from fpdf import FPDF
import io

# ------------------ CONFIG ------------------
DATA_DIR = "data"
TEST_DIR = os.path.join(DATA_DIR, "tests")
DB_PATH = os.path.join(DATA_DIR, "test_system.db")
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(TEST_DIR, exist_ok=True)

# ------------------ DATABASE SETUP ------------------
def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS users
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  username TEXT UNIQUE,
                  password TEXT,
                  role TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS attempts
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  student_name TEXT,
                  test_code TEXT,
                  start_time REAL,
                  end_time REAL,
                  score INTEGER,
                  total_marks INTEGER,
                  timestamp TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS attempt_answers
                 (id INTEGER PRIMARY KEY AUTOINCREMENT,
                  attempt_id INTEGER,
                  question_index INTEGER,
                  student_answer TEXT,
                  is_correct INTEGER,
                  time_taken REAL,
                  is_skipped INTEGER,
                  mistake_reason TEXT,
                  FOREIGN KEY (attempt_id) REFERENCES attempts (id))''')
    c.execute("SELECT * FROM users WHERE username=?", ("admin",))
    if not c.fetchone():
        c.execute("INSERT INTO users (username, password, role) VALUES (?, ?, ?)",
                  ("admin", "1234", "admin"))
    conn.commit()
    conn.close()

init_db()

def authenticate_admin(username, password):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT * FROM users WHERE username=? AND password=? AND role='admin'",
              (username, password))
    user = c.fetchone()
    conn.close()
    return user is not None

def save_attempt(student_name, test_code, answers, time_per_q, score, total, skipped, mistake_reasons):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    now = datetime.now().isoformat()
    start_time = st.session_state.get("test_start_timestamp", time.time())
    end_time = time.time()
    c.execute("INSERT INTO attempts (student_name, test_code, start_time, end_time, score, total_marks, timestamp) VALUES (?,?,?,?,?,?,?)",
              (student_name, test_code, start_time, end_time, score, total, now))
    attempt_id = c.lastrowid
    for idx in range(len(answers)):
        q_idx = idx
        ans = answers.get(idx)
        # Determine correctness
        qdata = st.session_state.questions[idx]
        if qdata.get('multiple_correct', False):
            correct_set = set(str(x) for x in qdata['correct_answers'])
            student_set = set(str(x) for x in ans) if isinstance(ans, list) else set()
            is_correct = (student_set == correct_set)
        else:
            correct_ans = qdata.get('correct_answer')
            is_correct = (ans == correct_ans)
        time_taken = time_per_q.get(idx, 0)
        is_skipped = 1 if idx in skipped else 0
        reason = mistake_reasons.get(idx, "")
        # Convert answer to string for storage
        if isinstance(ans, list):
            ans_str = ', '.join(str(x) for x in ans)
        else:
            ans_str = ans if ans is not None else ""
        c.execute("INSERT INTO attempt_answers (attempt_id, question_index, student_answer, is_correct, time_taken, is_skipped, mistake_reason) VALUES (?,?,?,?,?,?,?)",
                  (attempt_id, q_idx, ans_str, 1 if is_correct else 0, time_taken, is_skipped, reason))
    conn.commit()
    conn.close()
    return attempt_id

def get_attempts_for_student(student_name):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT id, test_code, score, total_marks, timestamp FROM attempts WHERE student_name=? ORDER BY id DESC", (student_name,))
    rows = c.fetchall()
    conn.close()
    return rows

def get_attempt_details(attempt_id):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,))
    attempt = c.fetchone()
    c.execute("SELECT * FROM attempt_answers WHERE attempt_id=?", (attempt_id,))
    answers = c.fetchall()
    conn.close()
    return attempt, answers

def get_incorrect_questions_for_attempt(attempt_id):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT question_index FROM attempt_answers WHERE attempt_id=? AND is_correct=0", (attempt_id,))
    indices = [row[0] for row in c.fetchall()]
    conn.close()
    return indices

# ------------------ GROQ SETUP ------------------
os.environ["GROQ_API_KEY"] = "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"

def get_groq_client():
    api_key = os.environ.get("GROQ_API_KEY")
    if not api_key:
        st.error("❌ GROQ_API_KEY not set.")
        return None
    return Groq(api_key=api_key)

def extract_question_info(question_image_bytes, solution_image_bytes):
    client = get_groq_client()
    if not client:
        return {"type": "multiple_choice", "options": ["A)", "B)", "C)", "D)"], "correct_answer": "A)", "multiple_correct": False, "correct_answers": ["A)"]}

    q_base64 = base64.b64encode(question_image_bytes).decode('utf-8')
    s_base64 = base64.b64encode(solution_image_bytes).decode('utf-8')

    messages = [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "You are an exam assistant. The first image is a multiple‑choice question, the second image is its solution.\n"
                        "Analyze both images and return a **JSON object** with exactly these keys:\n"
                        "- 'type': the question type (must be 'multiple_choice' or 'numeric')\n"
                        "- 'options': a list of exactly 4 strings for multiple choice; for numeric, set to empty list.\n"
                        "- 'correct_answer': the correct answer as a string (for numeric, the numeric value as string). If multiple answers are correct, set 'multiple_correct': true and provide the list of correct answers under 'correct_answers'.\n"
                        "- 'multiple_correct': boolean, true if more than one option is correct, false otherwise.\n"
                        "- 'correct_answers': list of correct option strings (only if multiple_correct is true).\n"
                        "If the options are images/diagrams, represent them as text labels A), B), C), D) in the options list, and set the correct_answer accordingly (e.g., 'A)').\n"
                        "Return ONLY the JSON object, no extra text.\n\n"
                        "Example for single correct:\n"
                        "{\"type\": \"multiple_choice\", \"options\": [\"A) Paris\", \"B) London\", \"C) Berlin\", \"D) Madrid\"], \"correct_answer\": \"A) Paris\", \"multiple_correct\": false}\n\n"
                        "Example for multiple correct:\n"
                        "{\"type\": \"multiple_choice\", \"options\": [\"A) Python\", \"B) Java\", \"C) C++\", \"D) Ruby\"], \"correct_answer\": \"A) Python, C) C++\", \"multiple_correct\": true, \"correct_answers\": [\"A) Python\", \"C) C++\"]}"
                    )
                },
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{q_base64}"}
                },
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{s_base64}"}
                }
            ]
        }
    ]

    try:
        chat_completion = client.chat.completions.create(
            model="meta-llama/llama-4-scout-17b-16e-instruct",
            messages=messages,
            temperature=0.2,
            max_tokens=300
        )
        response_text = chat_completion.choices[0].message.content
        json_match = re.search(r'\{.*\}', response_text, re.DOTALL)
        if json_match:
            result = json.loads(json_match.group())
        else:
            result = json.loads(response_text)
        # Ensure type is valid
        if result.get('type') not in ['multiple_choice', 'numeric']:
            result['type'] = 'multiple_choice'
        if result['type'] == 'multiple_choice':
            if not isinstance(result.get('options'), list) or len(result['options']) != 4:
                result['options'] = ["A)", "B)", "C)", "D)"]
            # Handle multiple correct
            if result.get('multiple_correct'):
                if 'correct_answers' not in result:
                    result['correct_answers'] = [result.get('correct_answer', result['options'][0])]
                else:
                    if isinstance(result['correct_answers'], str):
                        result['correct_answers'] = [result['correct_answers']]
                # Ensure correct_answers items are strings
                result['correct_answers'] = [str(x) for x in result['correct_answers']]
            else:
                # Single correct
                if result.get('correct_answer') not in result['options']:
                    result['correct_answer'] = result['options'][0]
                result['correct_answers'] = [result['correct_answer']]
                result['multiple_correct'] = False
        else:
            # numeric
            result['options'] = []
            result['correct_answers'] = [str(result.get('correct_answer', '0'))]
            result['multiple_correct'] = False
        return result
    except Exception as e:
        st.error(f"Groq API error: {e}")
        return {"type": "multiple_choice", "options": ["A)", "B)", "C)", "D)"], "correct_answer": "A)", "correct_answers": ["A)"], "multiple_correct": False}

# ------------------ UTILITIES ------------------
def generate_test_code():
    while True:
        code = ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))
        test_path = os.path.join(TEST_DIR, code)
        if not os.path.exists(test_path):
            return code

def load_tests():
    tests = {}
    for item in os.listdir(TEST_DIR):
        meta_path = os.path.join(TEST_DIR, item, "metadata.json")
        if os.path.exists(meta_path):
            with open(meta_path, "r") as f:
                tests[item] = json.load(f)
    return tests

def save_test_metadata(test_code, title, questions_count):
    meta = {
        "title": title,
        "questions": questions_count,
        "created": datetime.now().isoformat()
    }
    with open(os.path.join(TEST_DIR, test_code, "metadata.json"), "w") as f:
        json.dump(meta, f)

def save_test_data(test_code, questions_data):
    test_path = os.path.join(TEST_DIR, test_code)
    q_path = os.path.join(test_path, "questions")
    os.makedirs(q_path, exist_ok=True)
    for i, q in enumerate(questions_data):
        img_bytes = q["image_bytes"]
        img_filename = f"{i+1:02d}.png"
        with open(os.path.join(q_path, img_filename), "wb") as f:
            f.write(img_bytes)
        q["image_file"] = img_filename
        del q["image_bytes"]

    with open(os.path.join(test_path, "questions.json"), "w") as f:
        json.dump(questions_data, f, indent=2)

def load_question_data(test_code):
    test_path = os.path.join(TEST_DIR, test_code)
    with open(os.path.join(test_path, "questions.json"), "r") as f:
        questions = json.load(f)
    for q in questions:
        q["image_path"] = os.path.join(test_path, "questions", q["image_file"])
        # Ensure correct_answers is a list of strings
        if 'correct_answers' not in q:
            q['correct_answers'] = [q.get('correct_answer', '')]
        q['correct_answers'] = [str(x) for x in q['correct_answers']]
    return questions

def delete_test(test_code):
    test_path = os.path.join(TEST_DIR, test_code)
    if os.path.exists(test_path):
        shutil.rmtree(test_path)

# ------------------ SESSION STATE INIT ------------------
if "admin_logged_in" not in st.session_state:
    st.session_state.admin_logged_in = False
if "test_started" not in st.session_state:
    st.session_state.test_started = False
if "test_completed" not in st.session_state:
    st.session_state.test_completed = False
if "student_name" not in st.session_state:
    st.session_state.student_name = ""
if "test_code" not in st.session_state:
    st.session_state.test_code = ""
if "current_q" not in st.session_state:
    st.session_state.current_q = 0
if "answers" not in st.session_state:
    st.session_state.answers = {}
if "time_per_q" not in st.session_state:
    st.session_state.time_per_q = {}
if "q_start_time" not in st.session_state:
    st.session_state.q_start_time = None
if "questions" not in st.session_state:
    st.session_state.questions = []
if "score" not in st.session_state:
    st.session_state.score = 0
if "total" not in st.session_state:
    st.session_state.total = 0
if "result_details" not in st.session_state:
    st.session_state.result_details = None
if "skipped" not in st.session_state:
    st.session_state.skipped = set()
if "marked_for_review" not in st.session_state:
    st.session_state.marked_for_review = set()
if "test_start_timestamp" not in st.session_state:
    st.session_state.test_start_timestamp = None
if "remaining_seconds" not in st.session_state:
    st.session_state.remaining_seconds = None
if "mistake_reasons" not in st.session_state:
    st.session_state.mistake_reasons = {}
if "show_mistake_analysis" not in st.session_state:
    st.session_state.show_mistake_analysis = False
if "reattempt_mode" not in st.session_state:
    st.session_state.reattempt_mode = False
if "reattempt_questions" not in st.session_state:
    st.session_state.reattempt_questions = []
if "history_attempt_id" not in st.session_state:
    st.session_state.history_attempt_id = None
if "selected_mistake" not in st.session_state:
    st.session_state.selected_mistake = None
if "show_full_table" not in st.session_state:
    st.session_state.show_full_table = False
if "show_full_graph" not in st.session_state:
    st.session_state.show_full_graph = False

def reset_student():
    st.session_state.test_started = False
    st.session_state.test_completed = False
    st.session_state.student_name = ""
    st.session_state.test_code = ""
    st.session_state.current_q = 0
    st.session_state.answers = {}
    st.session_state.time_per_q = {}
    st.session_state.q_start_time = None
    st.session_state.questions = []
    st.session_state.score = 0
    st.session_state.total = 0
    st.session_state.result_details = None
    st.session_state.skipped = set()
    st.session_state.marked_for_review = set()
    st.session_state.test_start_timestamp = None
    st.session_state.remaining_seconds = None
    st.session_state.mistake_reasons = {}
    st.session_state.show_mistake_analysis = False
    st.session_state.reattempt_mode = False
    st.session_state.reattempt_questions = []
    st.session_state.selected_mistake = None
    st.session_state.show_full_table = False
    st.session_state.show_full_graph = False

def complete_test():
    correct_count = 0
    details = []
    for i, qdata in enumerate(st.session_state.questions):
        student_ans = st.session_state.answers.get(i)
        is_skipped = i in st.session_state.skipped
        
        # Treat unattempted as skipped (if no answer and not explicitly skipped)
        if student_ans is None and not is_skipped:
            is_skipped = True
            st.session_state.skipped.add(i)
        
        # Determine if answer is correct
        if qdata.get('multiple_correct', False):
            correct_set = set(str(x) for x in qdata['correct_answers'])
            student_set = set(str(x) for x in student_ans) if isinstance(student_ans, list) else set()
            is_correct = (student_set == correct_set)
            mark = 4 if is_correct else 0
            answer_display = ', '.join(str(x) for x in student_ans) if student_ans else "(no answer)"
        else:
            correct_ans = qdata.get('correct_answer')
            is_correct = (student_ans == correct_ans)
            mark = 4 if is_correct else -1
            answer_display = student_ans if student_ans else "(no answer)"
        
        if is_skipped:
            mark = 0
        elif is_correct:
            correct_count += 1

        details.append({
            "question_no": i+1,
            "student_answer": answer_display,
            "correct_answer": qdata.get('correct_answer', ''),
            "is_correct": is_correct,
            "is_skipped": is_skipped,
            "mark": mark
        })
    total_marks = sum(d['mark'] for d in details)
    total_possible = len(st.session_state.questions) * 4
    score = total_marks

    attempt_id = save_attempt(
        st.session_state.student_name,
        st.session_state.test_code,
        st.session_state.answers,
        st.session_state.time_per_q,
        score,
        total_possible,
        list(st.session_state.skipped),
        st.session_state.mistake_reasons
    )

    st.session_state.score = score
    st.session_state.total = total_possible
    st.session_state.result_details = details
    st.session_state.test_completed = True
    st.session_state.test_started = False
    st.session_state.history_attempt_id = attempt_id

def check_timer():
    if st.session_state.test_start_timestamp and st.session_state.remaining_seconds is not None:
        elapsed = time.time() - st.session_state.test_start_timestamp
        remaining = st.session_state.remaining_seconds - elapsed
        if remaining <= 0 and not st.session_state.test_completed:
            complete_test()
            st.rerun()
        return remaining
    return None

# ------------------ HELPER: SIDEBAR NAVIGATOR (5x5 grid) ------------------
def question_navigator():
    total_q = len(st.session_state.questions)
    st.sidebar.markdown("### Question Navigator")
    # Use a 5-column grid
    cols = st.sidebar.columns(5)
    for i in range(total_q):
        col = cols[i % 5]
        if i in st.session_state.skipped:
            icon = "⏭️"
        elif i in st.session_state.marked_for_review:
            icon = "🔖"
        elif st.session_state.answers.get(i) is not None:
            icon = "✅"
        else:
            icon = "❓"
        if col.button(f"{icon} {i+1}", key=f"nav_{i}", use_container_width=True):
            elapsed = time.time() - st.session_state.q_start_time
            st.session_state.time_per_q[st.session_state.current_q] = st.session_state.time_per_q.get(st.session_state.current_q, 0) + elapsed
            st.session_state.current_q = i
            st.session_state.q_start_time = time.time()
            st.rerun()

# ------------------ CALCULATOR ------------------
def calc_click(btn):
    """Callback for calculator buttons (runs before rerender)."""
    display = st.session_state.get("calc_display", "0")
    expr = st.session_state.get("calc_expression", "")
    result_shown = st.session_state.get("calc_result_shown", False)

    if btn == "C":
        st.session_state.calc_display = "0"
        st.session_state.calc_expression = ""
        st.session_state.calc_result_shown = False

    elif btn == "⌫":
        if result_shown:
            st.session_state.calc_display = "0"
            st.session_state.calc_expression = ""
            st.session_state.calc_result_shown = False
        elif len(display) > 1:
            st.session_state.calc_display = display[:-1]
            st.session_state.calc_expression = expr[:-1]
        else:
            st.session_state.calc_display = "0"
            st.session_state.calc_expression = ""

    elif btn == "=":
        try:
            calc_expr = expr.replace("÷", "/").replace("×", "*").replace("−", "-")
            if calc_expr == "":
                return
            result = eval(calc_expr)
            if isinstance(result, float):
                if result == int(result):
                    result = int(result)
                else:
                    result = round(result, 8)
            st.session_state.calc_display = str(result)
            st.session_state.calc_expression = str(result)
            st.session_state.calc_result_shown = True
        except Exception:
            st.session_state.calc_display = "Error"
            st.session_state.calc_expression = ""
            st.session_state.calc_result_shown = True

    elif btn == "±":
        try:
            if display.startswith("-"):
                new_val = display[1:]
            else:
                new_val = "-" + display
            st.session_state.calc_display = new_val
            st.session_state.calc_expression = new_val
        except:
            pass

    elif btn == "%":
        try:
            val = float(
                expr.replace("÷", "/")
                    .replace("×", "*")
                    .replace("−", "-")
                    .split("+")[-1]
                    .split("-")[-1]
                    .split("*")[-1]
                    .split("/")[-1]
            )
            percent = val / 100
            new_expr = expr[:-len(str(val))] + str(percent)
            st.session_state.calc_display = new_expr
            st.session_state.calc_expression = new_expr
        except:
            pass

    elif btn in ["÷", "×", "−", "+"]:
        if result_shown:
            st.session_state.calc_expression = expr + btn
            st.session_state.calc_display = expr + btn
            st.session_state.calc_result_shown = False
        else:
            st.session_state.calc_expression = expr + btn
            st.session_state.calc_display = display + btn
            st.session_state.calc_result_shown = False

    elif btn == ".":
        parts = expr.replace("÷", "+").replace("×", "+").replace("−", "+").split("+")
        last_num = parts[-1] if parts else ""
        if "." not in last_num:
            if result_shown:
                st.session_state.calc_expression = "0."
                st.session_state.calc_display = "0."
                st.session_state.calc_result_shown = False
            else:
                st.session_state.calc_expression = expr + "."
                st.session_state.calc_display = display + "."

    else:
        # Number buttons
        if display == "0" and btn != ".":
            st.session_state.calc_display = btn
            st.session_state.calc_expression = btn
            st.session_state.calc_result_shown = False
        elif result_shown:
            st.session_state.calc_display = btn
            st.session_state.calc_expression = btn
            st.session_state.calc_result_shown = False
        else:
            st.session_state.calc_display = display + btn
            st.session_state.calc_expression = expr + btn

def calculator():
    """Display calculator widget (to be placed in a column)."""
    # Initialize calculator state
    if "calc_display" not in st.session_state:
        st.session_state.calc_display = "0"
    if "calc_expression" not in st.session_state:
        st.session_state.calc_expression = ""
    if "calc_result_shown" not in st.session_state:
        st.session_state.calc_result_shown = False

    st.markdown("### 🔢 Calculator")

    # Display screen
    st.markdown(
        f"""
        <div style="
            background-color: #1e1e1e;
            color: #00ff00;
            font-size: 22px;
            font-family: monospace;
            padding: 10px;
            border-radius: 8px;
            text-align: right;
            min-height: 45px;
            margin-bottom: 8px;
            border: 2px solid #444;
            word-break: break-all;
        ">
            {st.session_state.calc_display}
        </div>
        """,
        unsafe_allow_html=True
    )

    # Button layout
    buttons = [
        ["C",  "⌫", "%", "÷"],
        ["7",  "8", "9", "×"],
        ["4",  "5", "6", "−"],
        ["1",  "2", "3", "+"],
        ["±",  "0", ".", "="],
    ]

    # Render buttons with on_click callback
    for row in buttons:
        cols = st.columns(4)
        for j, btn in enumerate(row):
            cols[j].button(
                btn,
                key=f"calc_btn_{btn}_{row[0]}",
                on_click=calc_click,
                args=(btn,),
                use_container_width=True
            )

# ------------------ HTML EXPORT FUNCTION ------------------
def generate_mistake_analysis_html(mistakes, test_code, student_name, mistake_reasons):
    """Generate an HTML string containing all mistakes with question images."""
    questions = load_question_data(test_code)
    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="UTF-8">
        <title>Mistake Analysis - {student_name}</title>
        <style>
            body {{ font-family: Arial, sans-serif; margin: 20px; background-color: #f9f9f9; }}
            h1 {{ color: #333; }}
            .mistake {{ margin-bottom: 30px; border: 1px solid #ccc; padding: 20px; border-radius: 8px; background: white; }}
            .question-image {{ max-width: 100%; height: auto; margin: 10px 0; border: 1px solid #ddd; border-radius: 4px; }}
            .details {{ margin-top: 15px; }}
            .label {{ font-weight: bold; color: #2c3e50; }}
            hr {{ margin: 20px 0; }}
        </style>
    </head>
    <body>
        <h1>📝 Mistake Analysis - {student_name}</h1>
    """
    for m in mistakes:
        q_no = m['question_no']
        q_idx = q_no - 1
        if q_idx >= len(questions):
            continue  # safety
        qdata = questions[q_idx]
        image_path = qdata['image_path']
        try:
            with open(image_path, 'rb') as f:
                img_bytes = f.read()
                img_base64 = base64.b64encode(img_bytes).decode()
                img_src = f"data:image/png;base64,{img_base64}"
        except Exception as e:
            img_src = ""  # fallback
        student_ans = m['student_answer']
        correct_ans = m['correct_answer']
        reason = mistake_reasons.get(q_idx, "")
        html += f"""
        <div class="mistake">
            <h2>Question {q_no}</h2>
            <img class="question-image" src="{img_src}" alt="Question {q_no}">
            <div class="details">
                <p><span class="label">Your Answer:</span> {student_ans}</p>
                <p><span class="label">Correct Answer:</span> {correct_ans}</p>
                <p><span class="label">Reason:</span> {reason}</p>
            </div>
        </div>
        """
    html += "</body></html>"
    return html

# ------------------ PAGE SETUP ------------------
st.set_page_config(page_title="Online Test System", layout="wide")
st.title("📝 Online Test System")

# Custom CSS for better UI
st.markdown("""
<style>
    .stButton button {
        border-radius: 8px;
        font-weight: 500;
        font-size: 14px;
        padding: 5px 10px;
    }
    .stRadio div[role="radiogroup"] label {
        padding: 5px;
        margin: 2px;
    }
    .stCheckbox label {
        padding: 5px;
        margin: 2px;
    }
    .dataframe th, .dataframe td {
        white-space: normal !important;
        word-wrap: break-word !important;
    }
    .stDataFrame {
        overflow-x: auto;
    }
</style>
""", unsafe_allow_html=True)

# ---------- TEST IN PROGRESS ----------
if st.session_state.test_started and not st.session_state.test_completed:
    remaining = check_timer()
    if remaining is not None and remaining <= 0:
        pass
    else:
        # SIDEBAR: timer, navigator, mark/skip buttons
        with st.sidebar:
            st.markdown("## ⏱️ Time Remaining")
            if remaining is not None:
                mins = int(remaining // 60)
                secs = int(remaining % 60)

                # Color changes based on time left
                if remaining > 300:        # More than 5 mins → green
                    color = "#00cc00"
                elif remaining > 60:       # 1-5 mins → orange
                    color = "#ff8800"
                else:                      # Under 1 min → red blinking
                    color = "#ff0000"

                st.markdown(
                    f"""
                    <div style="
                        text-align: center;
                        font-size: 48px;
                        font-weight: bold;
                        color: {color};
                        font-family: monospace;
                        padding: 10px;
                        border-radius: 10px;
                        border: 3px solid {color};
                        margin-bottom: 10px;
                    ">
                        ⏱️ {mins:02d}:{secs:02d}
                    </div>
                    """,
                    unsafe_allow_html=True
                )

                # Progress bar showing time remaining
                total_time = st.session_state.remaining_seconds
                progress = max(0.0, remaining / total_time)
                st.progress(progress)

                # Warning messages
                if remaining <= 60:
                    st.error("⚠️ Less than 1 minute left!")
                elif remaining <= 300:
                    st.warning("⏳ Less than 5 minutes left!")

            else:
                st.write("Loading...")

            st.divider()
            question_navigator()
            st.divider()

            # Mark for Review and Skip buttons
            col1, col2 = st.columns(2)
            with col1:
                if st.button("🔖 Mark", use_container_width=True):
                    idx = st.session_state.current_q
                    if idx in st.session_state.marked_for_review:
                        st.session_state.marked_for_review.discard(idx)
                    else:
                        st.session_state.marked_for_review.add(idx)
                    st.rerun()
            with col2:
                if st.button("⏭️ Skip", use_container_width=True):
                    st.session_state.skipped.add(st.session_state.current_q)
                    elapsed = time.time() - st.session_state.q_start_time
                    st.session_state.time_per_q[st.session_state.current_q] = \
                        st.session_state.time_per_q.get(st.session_state.current_q, 0) + elapsed
                    if st.session_state.current_q + 1 < len(st.session_state.questions):
                        st.session_state.current_q += 1
                        st.session_state.q_start_time = time.time()
                    else:
                        complete_test()
                    st.rerun()

        # MAIN AREA: Left (question + answer) and Right (calculator)
        col_left, col_right = st.columns([2, 1])

        with col_left:
            questions = st.session_state.questions
            total_q = len(questions)
            idx = st.session_state.current_q
            q = questions[idx]

            st.header(f"Question {idx+1} of {total_q}")
            st.markdown("---")

            # Display question image
            try:
                img = Image.open(q["image_path"])
                st.image(img, width=500, use_container_width=False)
                with open(q["image_path"], "rb") as f:
                    img_data = base64.b64encode(f.read()).decode()
                img_src = f"data:image/png;base64,{img_data}"
                st.markdown(
                    f'<a href="{img_src}" target="_blank">🔍 View Full Screen</a>',
                    unsafe_allow_html=True
                )
            except Exception as e:
                st.error(f"Could not load image: {e}")

            # ------------------ ANSWER INPUT ------------------
            st.markdown("#### Your Answer")
            q_type = q.get('type', 'multiple_choice')
            if q_type == 'numeric':
                st.write("**Enter your answer (numeric):**")
                current_ans = st.session_state.answers.get(idx, "")
                try:
                    current_ans_num = float(current_ans) if current_ans else 0.0
                except:
                    current_ans_num = 0.0
                answer = st.number_input(
                    "Value",
                    value=current_ans_num,
                    step=0.1,
                    format="%f",
                    key=f"num_{idx}"
                )
                if answer != current_ans_num:
                    st.session_state.answers[idx] = str(answer)
                    if idx in st.session_state.skipped:
                        st.session_state.skipped.discard(idx)
            else:
                options = q.get('options', [])
                if options and len(options) == 4:
                    multiple_correct = q.get('multiple_correct', False)
                    if multiple_correct:
                        st.write("**Select all that apply:**")
                        current_selected = st.session_state.answers.get(idx, [])
                        if not isinstance(current_selected, list):
                            current_selected = []
                        selected = []
                        for opt in options:
                            if st.checkbox(opt, key=f"chk_{idx}_{opt}", value=opt in current_selected):
                                selected.append(opt)
                        new_ans = selected if selected else None
                        if new_ans != st.session_state.answers.get(idx):
                            st.session_state.answers[idx] = new_ans
                            if idx in st.session_state.skipped:
                                st.session_state.skipped.discard(idx)
                    else:
                        st.write("**Select one answer:**")
                        selected = st.radio(
                            "Options",
                            options,
                            index=None,
                            key=f"radio_{idx}",
                            label_visibility="collapsed"
                        )
                        if selected:
                            st.session_state.answers[idx] = selected
                            if idx in st.session_state.skipped:
                                st.session_state.skipped.discard(idx)
                else:
                    st.write("**Enter your answer:**")
                    answer = st.text_area("", value=st.session_state.answers.get(idx, ""), key=f"ans_{idx}", height=100)
                    if answer:
                        st.session_state.answers[idx] = answer
                        if idx in st.session_state.skipped:
                            st.session_state.skipped.discard(idx)

            # Navigation buttons
            col1, col2, col3 = st.columns([1, 1, 1])
            with col1:
                if st.button("◀ Previous", disabled=(idx == 0)):
                    elapsed = time.time() - st.session_state.q_start_time
                    st.session_state.time_per_q[idx] = \
                        st.session_state.time_per_q.get(idx, 0) + elapsed
                    st.session_state.current_q -= 1
                    st.session_state.q_start_time = time.time()
                    st.rerun()
            with col2:
                if st.button("Submit Test", type="primary"):
                    complete_test()
                    st.rerun()
            with col3:
                if st.button("Next ▶", disabled=(idx == total_q - 1)):
                    elapsed = time.time() - st.session_state.q_start_time
                    st.session_state.time_per_q[idx] = \
                        st.session_state.time_per_q.get(idx, 0) + elapsed
                    st.session_state.current_q += 1
                    st.session_state.q_start_time = time.time()
                    st.rerun()

        with col_right:
            calculator()

        # Auto-refresh every second to update timer
        time.sleep(1)
        st.rerun()

# ---------- RESULTS VIEW ----------
elif st.session_state.test_completed:
    st.header("📊 Test Results")
    st.write(f"**Student:** {st.session_state.student_name}")
    st.write(f"**Test Code:** {st.session_state.test_code}")
    st.write(f"**Score:** {st.session_state.score}/{st.session_state.total} ({(st.session_state.score/st.session_state.total)*100:.1f}%)")

    df = pd.DataFrame(st.session_state.result_details)

    # Bar graph with three categories: Correct, Wrong, Skipped
    fig, ax = plt.subplots(1, 2, figsize=(12, 4))
    correct_count = sum(df['is_correct'] == True)
    wrong_count = sum((df['is_correct'] == False) & (df['is_skipped'] == False))
    skipped_count = sum(df['is_skipped'] == True)
    ax[0].bar(['Correct', 'Wrong', 'Skipped'], [correct_count, wrong_count, skipped_count], color=['green', 'red', 'blue'])
    ax[0].set_title('Question Status')
    ax[0].set_ylabel('Number of Questions')
    ax[0].set_ylim(0, max(correct_count, wrong_count, skipped_count) + 1)

    # Time per question graph (accurate)
    times = [st.session_state.time_per_q.get(i, 0) for i in range(len(st.session_state.questions))]
    if times:
        ax[1].bar(range(1, len(times)+1), times, color='skyblue')
        ax[1].set_title('Time per Question (seconds)')
        ax[1].set_xlabel('Question Number')
        ax[1].set_ylabel('Seconds')
        ax[1].set_ylim(bottom=0, top=max(times)+5 if times else 10)
        # Add value labels on bars
        for i, v in enumerate(times):
            if v > 0:
                ax[1].text(i+1, v + 0.5, f'{v:.1f}', ha='center', va='bottom', fontsize=8)
    else:
        ax[1].text(0.5, 0.5, "No time data", ha='center', va='center')
    st.pyplot(fig)

    # Option to expand time graph
    if st.button("📈 Expand Time Graph", key="expand_graph"):
        st.session_state.show_full_graph = not st.session_state.show_full_graph
    if st.session_state.show_full_graph:
        fig_full, ax_full = plt.subplots(figsize=(10, 6))
        ax_full.bar(range(1, len(times)+1), times, color='skyblue')
        ax_full.set_title('Time per Question (seconds) - Detailed View')
        ax_full.set_xlabel('Question Number')
        ax_full.set_ylabel('Seconds')
        ax_full.set_ylim(bottom=0, top=max(times)+5 if times else 10)
        for i, v in enumerate(times):
            if v > 0:
                ax_full.text(i+1, v + 0.5, f'{v:.1f}', ha='center', va='bottom')
        st.pyplot(fig_full)
        if st.button("Close Graph", key="close_graph"):
            st.session_state.show_full_graph = False
            st.rerun()

    # Detailed Answers with horizontal scrollable row
    st.subheader("Detailed Answers")
    
    # Create the horizontal row of question buttons
    st.markdown('<div style="overflow-x: auto; white-space: nowrap; margin-bottom: 20px;">', unsafe_allow_html=True)
    cols = st.columns(len(st.session_state.result_details))
    for i, d in enumerate(st.session_state.result_details):
        q_no = d['question_no']
        with cols[i]:
            if st.button(f"Q{q_no}", key=f"detail_q_{q_no}"):
                st.session_state.selected_question_detail = q_no
    st.markdown('</div>', unsafe_allow_html=True)
    
    # Show selected question detail
    if 'selected_question_detail' in st.session_state:
        q_no = st.session_state.selected_question_detail
        q_detail = next((d for d in st.session_state.result_details if d['question_no'] == q_no), None)
        if q_detail:
            st.write(f"**Your Answer:** {q_detail['student_answer']}")
            st.write(f"**Correct Answer:** {q_detail['correct_answer']}")
            st.write(f"**Marks:** {q_detail['mark']}")
            st.write(f"**Status:** {'Correct' if q_detail['is_correct'] else 'Incorrect' if not q_detail['is_skipped'] else 'Skipped'}")
    else:
        st.info("Click a question number to see details.")
    
    # Toggle full table
    if st.button("View All Answers Table", key="view_table"):
        st.session_state.show_full_table = not st.session_state.show_full_table
    if st.session_state.show_full_table:
        display_df = df[['question_no', 'student_answer', 'correct_answer', 'mark']].copy()
        display_df.columns = ['Q#', 'Your Answer', 'Correct Answer', 'Marks']
        st.dataframe(display_df, use_container_width=True, column_config={
            "Your Answer": st.column_config.TextColumn(width="large"),
            "Correct Answer": st.column_config.TextColumn(width="large")
        })
        csv = display_df.to_csv(index=False).encode('utf-8')
        st.download_button("Download as CSV", data=csv, file_name="detailed_answers.csv", mime="text/csv")
        if st.button("Close Table", key="close_table"):
            st.session_state.show_full_table = False
            st.rerun()

    avg_time = sum(times)/len(times) if times else 0
    st.metric("Average Time per Question", f"{avg_time:.2f} sec")
    st.metric("Total Time", f"{sum(times):.2f} sec")

    if st.button("📝 Mistake Analysis", key="mistake_btn"):
        st.session_state.show_mistake_analysis = True

    if st.session_state.show_mistake_analysis:
        st.subheader("Mistake Analysis")
        # Only show wrong or skipped questions
        mistakes = [d for d in st.session_state.result_details if not d['is_correct'] or d['is_skipped']]
        if not mistakes:
            st.success("No mistakes! Great job!")
        else:
            # Horizontal row of mistake question numbers
            st.markdown('<div style="overflow-x: auto; white-space: nowrap; margin-bottom: 20px;">', unsafe_allow_html=True)
            cols = st.columns(len(mistakes))
            for i, m in enumerate(mistakes):
                with cols[i]:
                    if st.button(f"Q{m['question_no']}", key=f"mistake_{m['question_no']}"):
                        st.session_state.selected_mistake = m['question_no']
            st.markdown('</div>', unsafe_allow_html=True)
            
            # Show selected mistake detail
            if st.session_state.selected_mistake:
                selected_m = next((m for m in mistakes if m['question_no'] == st.session_state.selected_mistake), None)
                if selected_m:
                    q_no = selected_m['question_no']
                    orig_questions = load_question_data(st.session_state.test_code)
                    q_idx = q_no - 1
                    qdata = orig_questions[q_idx]
                    img = Image.open(qdata["image_path"])
                    st.image(img, width=400, caption="Question")
                    st.write(f"**Your answer:** {selected_m['student_answer']}")
                    st.write(f"**Correct answer:** {selected_m['correct_answer']}")
                    
                    # Reason options
                    reason_options = [
                        "Silly Mistake", "Time Crunch", "Concept Not Clear",
                        "Calculation Error", "Misread Question", "Lack of Time",
                        "Careless Error"
                    ]
                    reason_cols = st.columns(4)
                    current_reason = st.session_state.mistake_reasons.get(q_idx, "")
                    for i, opt in enumerate(reason_options):
                        with reason_cols[i % 4]:
                            if opt in current_reason:
                                btn_type = "primary"
                            else:
                                btn_type = "secondary"
                            if st.button(opt, key=f"reason_{q_no}_{opt}", type=btn_type):
                                if current_reason:
                                    st.session_state.mistake_reasons[q_idx] = current_reason + f", {opt}"
                                else:
                                    st.session_state.mistake_reasons[q_idx] = opt
                                st.rerun()
                    reason_text = st.text_area(
                        "Your own reason (optional)",
                        key=f"reason_text_{q_no}",
                        value=current_reason
                    )
                    if reason_text != current_reason:
                        st.session_state.mistake_reasons[q_idx] = reason_text
                        st.rerun()
            
            if st.button("Save Mistake Reasons", key="save_reasons"):
                conn = sqlite3.connect(DB_PATH)
                c = conn.cursor()
                for idx, reason in st.session_state.mistake_reasons.items():
                    c.execute("UPDATE attempt_answers SET mistake_reason=? WHERE attempt_id=? AND question_index=?",
                              (reason, st.session_state.history_attempt_id, idx))
                conn.commit()
                conn.close()
                st.success("Reasons saved!")

            # HTML EXPORT BUTTON (replaces PDF)
            if st.button("Export Mistake Analysis as HTML", key="export_html"):
                html_content = generate_mistake_analysis_html(
                    mistakes,
                    st.session_state.test_code,
                    st.session_state.student_name,
                    st.session_state.mistake_reasons
                )
                st.download_button(
                    "Download HTML",
                    data=html_content,
                    file_name="mistake_analysis.html",
                    mime="text/html"
                )
                st.info("HTML file generated. Click the download button above.")

    if st.button("Close and Return to Main", key="close_main"):
        reset_student()
        st.rerun()

# ---------- HISTORY & REATTEMPT ----------
elif not st.session_state.test_started and not st.session_state.test_completed:
    tab1, tab2, tab3 = st.tabs(["👨‍🎓 Exam", "👨‍💼 Admin", "📜 History"])

    with tab1:
        st.header("Start a Test")
        name = st.text_input("Your Name")
        code = st.text_input("Test Code")
        if st.button("Start Test", key="start_test"):
            tests = load_tests()
            if code not in tests:
                available = ', '.join(tests.keys()) if tests else 'none'
                st.error(f"Invalid test code. Available codes: {available}")
            elif not name.strip():
                st.error("Please enter your name")
            else:
                try:
                    questions = load_question_data(code)
                    if not questions:
                        st.error("Test has no questions. Contact admin.")
                    else:
                        st.session_state.test_started = True
                        st.session_state.student_name = name
                        st.session_state.test_code = code
                        st.session_state.questions = questions
                        st.session_state.current_q = 0
                        st.session_state.answers = {}
                        st.session_state.time_per_q = {}
                        st.session_state.skipped = set()
                        st.session_state.marked_for_review = set()
                        st.session_state.q_start_time = time.time()
                        st.session_state.test_start_timestamp = time.time()
                        st.session_state.remaining_seconds = len(questions) * 180
                        st.rerun()
                except FileNotFoundError:
                    st.error("Test data corrupted. Contact admin.")

    with tab2:
        st.header("Admin Panel")
        if not st.session_state.admin_logged_in:
            with st.form("admin_login"):
                username = st.text_input("Username")
                password = st.text_input("Password", type="password")
                submitted = st.form_submit_button("Login")
                if submitted:
                    if authenticate_admin(username, password):
                        st.session_state.admin_logged_in = True
                        st.success("Logged in!")
                        st.rerun()
                    else:
                        st.error("Invalid credentials")
        else:
            st.success("✅ Logged in as admin")
            if st.button("Logout", key="admin_logout"):
                st.session_state.admin_logged_in = False
                st.rerun()

            st.subheader("Upload Test Materials")
            q_files = st.file_uploader(
                "Upload Question Images (e.g., 01.png, 02.png ...)",
                accept_multiple_files=True,
                type=['png', 'jpg', 'jpeg', 'gif']
            )
            s_files = st.file_uploader(
                "Upload Solution Images (same names as questions)",
                accept_multiple_files=True,
                type=['png', 'jpg', 'jpeg', 'gif']
            )

            if st.button("Process with Groq", key="process_groq"):
                if not q_files or not s_files:
                    st.error("Please upload both question and solution images.")
                else:
                    def extract_number(name):
                        match = re.search(r'(\d+)', name)
                        return int(match.group(1)) if match else float('inf')

                    q_dict = {os.path.splitext(f.name)[0]: f for f in q_files}
                    s_dict = {os.path.splitext(f.name)[0]: f for f in s_files}
                    common_keys = set(q_dict.keys()) & set(s_dict.keys())
                    if not common_keys:
                        st.error("No matching filenames between question and solution sets.")
                    else:
                        sorted_keys = sorted(common_keys, key=extract_number)
                        st.info(f"Processing {len(sorted_keys)} question‑solution pairs...")
                        questions_data = []
                        progress_bar = st.progress(0)
                        for i, key in enumerate(sorted_keys):
                            q_bytes = q_dict[key].getvalue()
                            s_bytes = s_dict[key].getvalue()
                            with st.spinner(f"Processing {key}..."):
                                info = extract_question_info(q_bytes, s_bytes)
                            questions_data.append({
                                "id": key,
                                "type": info.get("type", "multiple_choice"),
                                "options": info.get("options", []),
                                "correct_answer": info.get("correct_answer", "unknown"),
                                "correct_answers": info.get("correct_answers", []),
                                "multiple_correct": info.get("multiple_correct", False),
                                "image_bytes": q_bytes
                            })
                            progress_bar.progress((i+1)/len(sorted_keys))
                        st.session_state.processed_questions = questions_data
                        st.success("Processing complete!")

            if "processed_questions" in st.session_state and st.session_state.processed_questions:
                st.subheader("Extracted Data (JSON)")
                display_data = []
                for q in st.session_state.processed_questions:
                    display_data.append({
                        "id": q["id"],
                        "type": q["type"],
                        "options": q["options"],
                        "correct_answer": q["correct_answer"],
                        "correct_answers": q["correct_answers"],
                        "multiple_correct": q["multiple_correct"]
                    })
                st.json(display_data)

                st.subheader("Create Test")
                test_title = st.text_input("Test Title (optional)", placeholder="e.g., Math Quiz 1")
                if st.button("Generate Test Code", key="generate_test"):
                    questions_data = st.session_state.processed_questions
                    test_code = generate_test_code()
                    save_test_data(test_code, questions_data)
                    save_test_metadata(test_code, test_title if test_title else test_code, len(questions_data))
                    st.success(f"✅ Test created with code: **{test_code}**")
                    st.balloons()
                    del st.session_state.processed_questions
                    st.rerun()

            st.subheader("Existing Tests")
            tests = load_tests()
            if tests:
                for code, meta in tests.items():
                    with st.expander(f"{code} – {meta['title']} ({meta['questions']} questions)"):
                        st.write(f"**Created:** {meta['created']}")
                        if st.button(f"Delete {code}", key=f"del_{code}"):
                            delete_test(code)
                            st.success(f"Test {code} deleted.")
                            st.rerun()
            else:
                st.info("No tests created yet.")

    with tab3:
        st.header("History")
        hist_name = st.text_input("Enter your name to see past attempts", key="hist_name")
        if hist_name:
            attempts = get_attempts_for_student(hist_name)
            if not attempts:
                st.info("No past attempts found.")
            else:
                for attempt in attempts:
                    attempt_id, test_code, score, total, timestamp = attempt
                    with st.expander(f"Attempt on {timestamp} - Test: {test_code} - Score: {score}/{total}"):
                        if st.button(f"View Details", key=f"view_{attempt_id}"):
                            attempt_data, answers = get_attempt_details(attempt_id)
                            st.write("**Detailed Answers:**")
                            df_hist = pd.DataFrame(answers, columns=['id','attempt_id','q_idx','student_answer','is_correct','time_taken','is_skipped','reason'])
                            st.dataframe(df_hist[['q_idx','student_answer','is_correct','time_taken','is_skipped','reason']])
                        if st.button(f"Reattempt Incorrect", key=f"reattempt_{attempt_id}"):
                            incorrect_indices = get_incorrect_questions_for_attempt(attempt_id)
                            if not incorrect_indices:
                                st.info("No incorrect questions to reattempt.")
                            else:
                                orig_questions = load_question_data(test_code)
                                reattempt_qs = [orig_questions[i] for i in incorrect_indices if i < len(orig_questions)]
                                st.session_state.reattempt_mode = True
                                st.session_state.reattempt_questions = reattempt_qs
                                st.session_state.test_started = True
                                st.session_state.student_name = hist_name
                                st.session_state.test_code = test_code + "_reattempt"
                                st.session_state.questions = reattempt_qs
                                st.session_state.current_q = 0
                                st.session_state.answers = {}
                                st.session_state.time_per_q = {}
                                st.session_state.skipped = set()
                                st.session_state.marked_for_review = set()
                                st.session_state.q_start_time = time.time()
                                st.session_state.test_start_timestamp = time.time()
                                st.session_state.remaining_seconds = len(reattempt_qs) * 180
                                st.rerun()