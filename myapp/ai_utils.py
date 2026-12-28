"""
AI Utility Functions for Easy Interview.
Uses Google Gemini API for resume analysis, question generation, answer evaluation, and report generation.
"""
import json
import re
import time
from contextlib import nullcontext
from pathlib import Path
import requests
from django.conf import settings


GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
]

# Reuse TCP/TLS connections across Gemini calls for lower latency
_http_session = requests.Session()

# Curated local skill/technology keywords for fast offline/fallback matching
_LOCAL_SKILL_PATTERNS = [
    ("Python", r"\bpython\b"),
    ("Java", r"\bjava\b(?!script)"),
    ("JavaScript", r"\b(?:javascript|ecmascript|es6)\b"),
    ("TypeScript", r"\btypescript\b"),
    ("C++", r"(?:^|[\s,;/|(])c\+\+(?:$|[\s,;/|)])"),
    ("C#", r"(?:^|[\s,;/|(])c#(?:$|[\s,;/|)])"),
    ("C", r"(?:^|[\s,;/|(])c(?:\s+language)?(?:$|[\s,;/|)])"),
    ("SQL", r"\b(?:sql|mysql|postgresql|postgres|sqlite|oracle|tsql)\b"),
    ("React", r"\b(?:react|reactjs|react\.js)\b"),
    ("Django", r"\bdjango\b"),
    ("Node.js", r"\b(?:node\.js|nodejs|node js)\b"),
    ("HTML/CSS", r"\b(?:html5?|css3?|tailwind|bootstrap)\b"),
    ("Machine Learning", r"\b(?:machine learning|deep learning|scikit-learn|tensorflow|pytorch|nlp)\b"),
    ("Data Science", r"\b(?:data science|pandas|numpy|matplotlib|data analysis|power bi|tableau)\b"),
    ("Flask", r"\bflask\b"),
    ("FastAPI", r"\bfastapi\b"),
    ("Next.js", r"\b(?:next\.js|nextjs)\b"),
    ("Angular", r"\bangular\b"),
    ("Vue.js", r"\b(?:vue|vuejs|vue\.js)\b"),
    ("MongoDB", r"\bmongodb\b"),
    ("PostgreSQL", r"\b(?:postgresql|postgres)\b"),
    ("MySQL", r"\bmysql\b"),
    ("Redis", r"\bredis\b"),
    ("Docker", r"\bdocker\b"),
    ("Kubernetes", r"\bkubernetes\b"),
    ("AWS", r"\b(?:aws|amazon web services|ec2|s3|lambda)\b"),
    ("Git", r"\b(?:git|github|gitlab)\b"),
    ("REST API", r"\b(?:rest api|restful|graphql|apis?)\b"),
    ("Linux", r"\blinux\b"),
]

_SKILL_CHOICE_ALIASES = {
    "python": {"python", "py", "django", "flask", "fastapi"},
    "java": {"java", "spring", "spring boot"},
    "javascript": {"javascript", "js", "es6", "typescript"},
    "cpp": {"c++", "cpp"},
    "csharp": {"c#", "csharp", ".net", "dotnet"},
    "sql": {"sql", "mysql", "postgresql", "postgres", "sqlite", "oracle", "rdbms"},
    "react": {"react", "reactjs", "react.js", "next.js", "nextjs"},
    "django": {"django", "drf", "django rest framework"},
    "nodejs": {"node.js", "nodejs", "node", "express", "express.js"},
    "html_css": {"html", "html5", "css", "css3", "html/css", "tailwind", "bootstrap"},
    "machine_learning": {"machine learning", "ml", "deep learning", "tensorflow", "pytorch", "scikit-learn"},
    "data_science": {"data science", "data analysis", "pandas", "numpy", "power bi", "tableau"},
    "general": {"general", "communication", "problem solving", "teamwork"},
}


def _get_gemini_models():
    """Return ordered list of unique Gemini model IDs to try."""
    configured = (getattr(settings, "GEMINI_MODEL", "") or "").strip()
    models = []
    for model in [configured, *DEFAULT_GEMINI_MODELS]:
        if model and model not in models:
            models.append(model)
    return models


def _clean_json_text(raw_text):
    """Strip markdown code fences from model output."""
    cleaned = (raw_text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _call_gemini_with_meta(prompt, read_timeout=18, temperature=0.7, max_output_tokens=2048):
    """
    Call Gemini generateContent across supported free-tier models with bounded retries.
    Returns (text_or_none, status_code_str, user_friendly_error).
    """
    api_key = (getattr(settings, "GEMINI_API_KEY", "") or "").strip()
    if not api_key or api_key.startswith(("PASTE_", "your-", "YOUR_")):
        return None, "missing_key", "Gemini API key is not configured. Please add GEMINI_API_KEY in your environment settings."

    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": max_output_tokens,
        },
    }

    models = _get_gemini_models()
    last_status = "unavailable"
    last_message = "Gemini AI service is temporarily unavailable."

    for model in models:
        url = f"{GEMINI_API_BASE}/{model}:generateContent"
        for attempt in range(2):
            try:
                response = _http_session.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=(5, read_timeout),
                )

                if response.status_code == 200:
                    data = response.json()
                    candidates = data.get("candidates") or []
                    if candidates:
                        parts = (candidates[0].get("content") or {}).get("parts") or []
                        text = "".join(p.get("text", "") for p in parts).strip()
                        if text:
                            return text, "ok", ""
                    last_status = "empty_response"
                    last_message = "Gemini returned an empty response."
                    break

                if response.status_code in (400, 401, 403):
                    # Do not retry auth/key errors; fail fast so page loads stay quick
                    print(f"Gemini Auth/Request Error ({response.status_code}) on {model}")
                    return None, "auth_error", "Gemini API key is invalid, restricted, or needs replacement."

                if response.status_code == 404:
                    print(f"Gemini model not found (404): {model}, trying fallback model...")
                    last_status = "model_not_found"
                    break

                if response.status_code in (429, 500, 502, 503, 504):
                    print(f"Gemini temporary error ({response.status_code}) on {model} (attempt {attempt + 1}/2)")
                    last_status = "rate_limited" if response.status_code == 429 else "unavailable"
                    last_message = "Gemini AI service is temporarily busy. Please try again or configure manually."
                    if attempt == 0:
                        time.sleep(1.0)
                        continue
                    break

                print(f"Gemini unexpected status {response.status_code} on {model}")
                break

            except requests.exceptions.Timeout:
                print(f"Gemini timeout on {model} (attempt {attempt + 1}/2)")
                last_status = "timeout"
                last_message = "Gemini AI request timed out. You can configure your interview manually below."
                break
            except requests.exceptions.RequestException as exc:
                print(f"Gemini request failed on {model}: {exc}")
                last_status = "network_error"
                last_message = "Could not reach Gemini AI service right now. You can configure your interview manually below."
                break
            except Exception as exc:
                print(f"Gemini parse/unexpected error on {model}: {exc}")
                last_status = "unavailable"
                break

    return None, last_status, last_message


def call_gemini(prompt, read_timeout=20, temperature=0.85, max_output_tokens=4096):
    """Call Gemini API and return response text, or None if unavailable."""
    text, _, _ = _call_gemini_with_meta(
        prompt,
        read_timeout=read_timeout,
        temperature=temperature,
        max_output_tokens=max_output_tokens,
    )
    return text


def extract_resume_text(file_path):
    """Read a named binary stream or local path; callers own supplied streams."""
    is_stream = hasattr(file_path, 'read')
    extension = Path(getattr(file_path, 'name', '') if is_stream else file_path).suffix.lower()
    if extension not in ('.docx', '.pdf'):
        return ""

    text_parts = []
    try:
        with nullcontext(file_path) if is_stream else open(file_path, 'rb') as stream:
            if hasattr(stream, 'seek'):
                stream.seek(0)
            if extension == '.docx':
                import docx
                doc = docx.Document(stream)
                for para in doc.paragraphs:
                    if para.text and para.text.strip():
                        text_parts.append(para.text.strip())
                for table in doc.tables:
                    for row in table.rows:
                        row_vals = [c.text.strip() for c in row.cells if c.text and c.text.strip()]
                        if row_vals:
                            text_parts.append(" | ".join(row_vals))
            else:
                import PyPDF2
                reader = PyPDF2.PdfReader(stream)
                if getattr(reader, "is_encrypted", False):
                    try:
                        reader.decrypt("")
                    except Exception:
                        pass
                for page in reader.pages:
                    try:
                        page_text = page.extract_text()
                    except Exception:
                        page_text = ""
                    if page_text and page_text.strip():
                        text_parts.append(page_text.strip())
    except Exception as e:
        print(f"Error reading resume: {e}")
        return ""

    combined = "\n".join(text_parts)
    combined = re.sub(r"[ \t]+", " ", combined)
    combined = re.sub(r"\n{3,}", "\n\n", combined)
    return combined.strip()


def _dedupe_list(items, limit=25):
    """Deduplicate strings case-insensitively while preserving order."""
    seen = set()
    cleaned = []
    if not isinstance(items, list):
        return cleaned
    for item in items:
        if not isinstance(item, str):
            continue
        val = item.strip()
        if not val or len(val) > 120:
            continue
        key = val.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(val)
        if len(cleaned) >= limit:
            break
    return cleaned


def extract_local_resume_details(resume_text):
    """Fast local fallback extraction when Gemini API is unavailable."""
    if not resume_text:
        return {
            "skills": [],
            "technologies": [],
            "education": [],
            "experience": [],
            "summary": "",
        }

    skills = []
    for label, pattern in _LOCAL_SKILL_PATTERNS:
        if re.search(pattern, resume_text, re.IGNORECASE):
            skills.append(label)

    education = []
    edu_pattern = re.compile(
        r"([^\n]*(?:B\.?Tech|M\.?Tech|B\.?E\.?|M\.?E\.?|B\.?Sc|M\.?Sc|BCA|MCA|MBA|Ph\.?D|Bachelor|Master|Diploma|University|College|Institute)[^\n]*)",
        re.IGNORECASE,
    )
    for match in edu_pattern.findall(resume_text):
        line = match.strip(" -•|\t")
        if 4 <= len(line) <= 120 and line.lower() not in [e.lower() for e in education]:
            education.append(line)
        if len(education) >= 4:
            break

    experience = []
    exp_pattern = re.compile(
        r"([^\n]*(?:Intern(?:ship)?|Developer|Engineer|Analyst|Designer|Manager|Architect|Consultant|\d+\+?\s*years?)[^\n]*)",
        re.IGNORECASE,
    )
    for match in exp_pattern.findall(resume_text):
        line = match.strip(" -•|\t")
        if 4 <= len(line) <= 120 and line.lower() not in [e.lower() for e in experience]:
            experience.append(line)
        if len(experience) >= 5:
            break

    return {
        "skills": _dedupe_list(skills, limit=20),
        "technologies": _dedupe_list(skills, limit=20),
        "education": education,
        "experience": experience,
        "summary": "",
    }


def analyze_resume(resume_text):
    """
    Extract skills, technologies, education, experience, and summary from resume text.
    Falls back gracefully to local extraction if Gemini API is unavailable.
    """
    if not resume_text or len(resume_text.strip()) < 15:
        return {
            "skills": [],
            "technologies": [],
            "education": [],
            "experience": [],
            "summary": "",
            "ai_used": False,
            "status": "unreadable",
            "error_message": "Could not extract text from this PDF (it may be scanned/image-based). You can still select your skills manually below.",
        }

    prompt = f"""You are an expert Technical Recruiter and Resume Parser.
Analyze the following resume text and extract structured information.

RESUME TEXT:
{resume_text[:6000]}

RULES:
- "skills": Core programming languages, technical skills, and key soft skills (short keywords, max 15 items).
- "technologies": Frameworks, libraries, databases, cloud services, and tools (short keywords, max 15 items).
- "education": Degrees, majors, institutions, or graduation years found in the resume (concise strings, max 4 items).
- "experience": Roles, companies, internships, projects, or years of experience summarized concisely (max 5 items).
- "summary": A 1-2 sentence candidate profile summary.
- Return ONLY a valid JSON object with keys: "skills", "technologies", "education", "experience", "summary".
- Do not include markdown formatting or extra commentary."""

    raw, status, err_msg = _call_gemini_with_meta(
        prompt,
        read_timeout=15,
        temperature=0.3,
        max_output_tokens=1024,
    )

    if raw:
        cleaned = _clean_json_text(raw)
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError:
            match = re.search(r"\{.*\}", cleaned, re.DOTALL)
            data = None
            if match:
                try:
                    data = json.loads(match.group())
                except json.JSONDecodeError:
                    data = None

        if isinstance(data, dict):
            skills = _dedupe_list(data.get("skills", []), limit=20)
            technologies = _dedupe_list(data.get("technologies", []), limit=20)
            education = _dedupe_list(data.get("education", []), limit=5)
            experience = _dedupe_list(data.get("experience", []), limit=6)
            summary = data.get("summary", "")
            summary = summary.strip() if isinstance(summary, str) else ""

            if not skills and not technologies:
                local = extract_local_resume_details(resume_text)
                skills = local["skills"]
                technologies = local["technologies"]

            return {
                "skills": skills,
                "technologies": technologies,
                "education": education,
                "experience": experience,
                "summary": summary,
                "ai_used": True,
                "status": "ok",
                "error_message": "",
            }

        print(f"Resume analysis JSON parse failed; using local fallback. Raw: {raw[:200]}")

    local = extract_local_resume_details(resume_text)
    friendly_error = err_msg or "AI skill detection is temporarily unavailable. Please review or select your skills manually below."
    return {
        "skills": local["skills"],
        "technologies": local["technologies"],
        "education": local["education"],
        "experience": local["experience"],
        "summary": local["summary"],
        "ai_used": False,
        "status": status if status != "ok" else "parse_error",
        "error_message": friendly_error,
    }


def extract_skills_from_resume(resume_text):
    """Extract a combined list of skills and technologies from resume text."""
    analysis = analyze_resume(resume_text)
    return _dedupe_list(analysis.get("skills", []) + analysis.get("technologies", []), limit=25)


def match_skill_choices(detected_items, skill_choices):
    """
    Map detected skill/technology names (case-insensitive + aliases) to SKILL_CHOICES keys.
    Returns a set of matching SKILL_CHOICES values.
    """
    normalized_detected = set()
    for item in detected_items or []:
        if isinstance(item, str) and item.strip():
            normalized_detected.add(item.strip().lower())

    matched_values = set()
    for value, label in skill_choices:
        val_lower = value.lower()
        lbl_lower = label.lower()
        aliases = _SKILL_CHOICE_ALIASES.get(val_lower, set()) | {val_lower, lbl_lower}

        for det in normalized_detected:
            if det in aliases or val_lower in det or lbl_lower in det:
                matched_values.add(value)
                break

    return matched_values


def generate_questions(resume_text, interview_type, skills, difficulty_level='medium', count=10, seen_questions=None):
    """Generate X interview questions based on resume, type, skills, and difficulty using Gemini.
    Uses seen_questions to ensure uniqueness and avoid repeats."""
    if seen_questions is None:
        seen_questions = []

    skills_str = ', '.join(skills) if isinstance(skills, list) else skills
    if not skills_str or not skills_str.strip():
        skills_str = 'programming fundamentals' if interview_type == 'technical' else 'general'

    difficulty_instructions = {
        'easy': 'Generate EASY level questions focused on basic concepts, definitions, and fundamentals. Questions should be suitable for freshers or beginners.',
        'medium': 'Generate MEDIUM level questions that test understanding, application of concepts, and intermediate problem-solving. Mix of conceptual and practical questions.',
        'hard': 'Generate HARD level questions that test deep expertise, complex problem-solving, system design, and advanced concepts. Questions should challenge experienced professionals.',
    }

    diff_instruction = difficulty_instructions.get(difficulty_level, difficulty_instructions['medium'])

    if interview_type == 'technical':
        fallback_source = [
            {"question": f"Explain the core concepts of {skills_str}. What makes it unique?", "ideal_answer": "Explain key features and paradigms."},
            {"question": "Describe a challenging technical project you worked on. What was your approach?", "ideal_answer": "Structured problem-solving approach."},
            {"question": f"What are design patterns you commonly use in {skills_str}?", "ideal_answer": "Common patterns and when to use them."},
            {"question": "How do you handle debugging and troubleshooting in your code?", "ideal_answer": "Systematic debugging approach."},
            {"question": "Explain the concept of scalability. How would you design a scalable system?", "ideal_answer": "Horizontal/vertical scaling, caching, load balancing."},
            {"question": f"What are the best practices for writing clean, maintainable code in {skills_str}?", "ideal_answer": "Naming conventions, modularity, comments, testing."},
            {"question": "Explain how you would optimize a slow database query.", "ideal_answer": "Indexing, query optimization, caching, denormalization."},
            {"question": f"Describe the difference between various data structures and when to use them in {skills_str}.", "ideal_answer": "Arrays, linked lists, trees, hash maps with use cases."},
            {"question": "How do you ensure code quality and prevent bugs in your projects?", "ideal_answer": "Code reviews, unit testing, CI/CD, linting."},
            {"question": "Design a solution for a real-world problem using the skills on your resume.", "ideal_answer": "Structured approach with requirements, architecture, and tradeoffs."},
        ]
    else:
        fallback_source = [
            {"question": "Tell me about yourself and your professional journey.", "ideal_answer": "Concise professional summary."},
            {"question": "Describe a challenging situation at work and how you handled it.", "ideal_answer": "STAR method response."},
            {"question": "Where do you see yourself in 5 years?", "ideal_answer": "Growth-oriented career goals."},
            {"question": "Why should we hire you for this position?", "ideal_answer": "Unique value proposition."},
            {"question": "How do you handle pressure and tight deadlines?", "ideal_answer": "Time management and prioritization strategies."},
            {"question": "Tell me about a time you worked in a team and faced a conflict.", "ideal_answer": "Conflict resolution and collaboration."},
            {"question": "What is your greatest strength and how has it helped you professionally?", "ideal_answer": "Specific strength with real example."},
            {"question": "Describe a situation where you had to learn something new quickly.", "ideal_answer": "Adaptability and learning approach."},
            {"question": "How do you prioritize tasks when you have multiple deadlines?", "ideal_answer": "Organization and time management skills."},
            {"question": "What motivates you to do your best work?", "ideal_answer": "Intrinsic and extrinsic motivation factors."},
        ]

    if not skills:
        return fallback_source[:count]

    seen_context = ""
    if seen_questions:
        seen_context = "CRITICAL - PREVIOUSLY ASKED QUESTIONS (SHUN THESE TOPICS AND TEXTS):\n"
        for q in seen_questions[-30:]:
            seen_context += f"- {q}\n"

    prompt = f"""You are an elite, unpredictable interviewer known for never asking the same thing twice.
(Diversity Seed: {int(time.time())})

{seen_context}

RESUME CONTENT:
{(resume_text or '')[:4000]}

INTERVIEW TYPE: {interview_type}
SELECTED SKILLS: {skills_str}
DIFFICULTY LEVEL: {difficulty_level.upper()}

RULES FOR TOTAL UNIQUENESS:
- Generate exactly {count} questions.
- {diff_instruction}
- AT LEAST 5 questions MUST be grounded in specific details from the resume (projects, specific years, specific bullet points) when resume text is available.
- FORBIDDEN: Do not ask any question listed in the "PREVIOUSLY ASKED QUESTIONS" section.
- TOPIC ROTATION: Vary topics across architecture, debugging, testing, deployment, and practical scenarios.
- BE RANDOM: Change the framing of questions instead of repeating textbook definitions.

Return ONLY a valid JSON array of exactly {count} objects:
[
    {{"question": "Fresh, unique, scenario-based question...", "ideal_answer": "Expert response guide..."}}
]"""

    result = call_gemini(prompt, read_timeout=22, temperature=0.85, max_output_tokens=4096)

    if result:
        cleaned = _clean_json_text(result)
        try:
            questions = json.loads(cleaned)
            if isinstance(questions, list) and questions and isinstance(questions[0], dict):
                filtered_questions = [
                    q for q in questions
                    if isinstance(q, dict) and len(q.get('question', '')) >= 10
                ]
                valid_questions = filtered_questions[:count]
                if len(valid_questions) < count:
                    offset = len(valid_questions)
                    valid_questions.extend(fallback_source[:count - offset])
                return valid_questions
        except (json.JSONDecodeError, TypeError, AttributeError) as e:
            print(f"JSON parse error: {e}")
            match = re.search(r'\[\s*\{.*\}\s*\]', cleaned, re.DOTALL)
            if match:
                try:
                    questions = json.loads(match.group())
                    if isinstance(questions, list):
                        return questions[:count]
                except Exception:
                    pass
            print(f"Raw response: {result[:500]}")

    return fallback_source[:count]


def evaluate_answer(question_text, user_answer, ideal_answer, interview_type):
    """Evaluate a single answer and return score + feedback using Gemini."""
    clean_answer = user_answer.strip() if user_answer else ''
    if not clean_answer or clean_answer == '(No answer provided)' or len(clean_answer) < 3:
        return 0.0, "No answer was provided. Score: 0/10."

    prompt = f"""You are an expert interview evaluator. Score and provide feedback for this interview answer.

INTERVIEW TYPE: {interview_type}
QUESTION: {question_text}
IDEAL ANSWER OUTLINE: {ideal_answer}
CANDIDATE'S ANSWER: {user_answer}

SCORING CRITERIA (out of 10):
- Relevance to question: 3 points (if the answer is completely unrelated to the question, give 0 for this)
- Depth and completeness: 3 points
- Communication clarity: 2 points
- Technical accuracy (for technical) / Professionalism (for HR): 2 points

IMPORTANT RULES:
- If the answer is COMPLETELY IRRELEVANT to the question (talks about something totally different), give a score of 0 or 1.
- If the answer is very vague or generic with no substance, give a score of 1-2.
- If the answer is partially relevant but lacks depth, give 3-5.
- If the answer is good and relevant, give 6-8.
- If the answer is excellent and comprehensive, give 9-10.
- NEVER give more than 2 points to an answer that does not address the question at all.

Return ONLY a valid JSON object with this exact format (no markdown, no code blocks):
{{"score": 7, "feedback": "Brief constructive feedback here"}}"""

    result = call_gemini(prompt, read_timeout=15, temperature=0.3, max_output_tokens=512)

    if result:
        cleaned = _clean_json_text(result)
        try:
            try:
                data = json.loads(cleaned)
            except json.JSONDecodeError:
                match = re.search(r'\{.*\}', cleaned, re.DOTALL)
                if match:
                    data = json.loads(match.group())
                else:
                    raise

            score = min(10, max(0, float(data.get('score', 0))))
            feedback = data.get('feedback', 'Answer evaluated.')
            return score, feedback
        except (json.JSONDecodeError, ValueError, Exception) as e:
            print(f"Eval parse error: {e}")

    word_count = len(clean_answer.split())
    if word_count > 50:
        return 5.0, "Answer has reasonable length but could not be AI-evaluated."
    elif word_count > 15:
        return 3.0, "Short answer with limited detail."
    elif word_count > 5:
        return 1.0, "Very brief answer. Needs much more detail."
    else:
        return 0.0, "Answer too short to evaluate meaningfully."


def generate_report(interview):
    """Generate overall interview report using Gemini."""
    from .models import Answer

    answers = list(Answer.objects.filter(interview=interview).select_related('question'))

    qa_text = ""
    for ans in answers:
        qa_text += f"\nQ: {ans.question.question_text}\n"
        qa_text += f"A: {ans.user_answer}\n"
        qa_text += f"Score: {ans.marks_obtained}/10\n"
        qa_text += f"Feedback: {ans.feedback}\n"

    total = sum(a.marks_obtained for a in answers)
    max_total = sum(a.max_marks for a in answers)

    prompt = f"""You are an expert interview coach. Generate a comprehensive interview performance report.

INTERVIEW TYPE: {interview.interview_type}
SKILLS TESTED: {interview.skills}
TOTAL SCORE: {total}/{max_total}

QUESTIONS AND ANSWERS:
{qa_text}

Generate a detailed report with:
1. STRENGTHS: 3-5 bullet points of what the candidate did well
2. AREAS_OF_IMPROVEMENT: 3-5 bullet points of what needs improvement with specific suggestions
3. SUMMARY: A 3-4 sentence overall assessment and encouragement

Return ONLY a valid JSON object with this exact format (no markdown, no code blocks):
{{
    "strengths": "• Strength 1\\n• Strength 2\\n• Strength 3",
    "areas_of_improvement": "• Area 1\\n• Area 2\\n• Area 3",
    "summary": "Overall assessment summary here."
}}"""

    result = call_gemini(prompt, read_timeout=20, temperature=0.5, max_output_tokens=1024)

    if result:
        cleaned = _clean_json_text(result)
        try:
            try:
                data = json.loads(cleaned)
            except json.JSONDecodeError:
                match = re.search(r'\{.*\}', cleaned, re.DOTALL)
                if match:
                    data = json.loads(match.group())
                else:
                    raise

            interview.strengths = data.get('strengths', 'Strengths analyzed based on performance.')
            interview.areas_of_improvement = data.get('areas_of_improvement', 'Improvement points identified.')
            interview.ai_summary = data.get('summary', 'Performance summary generated.')
        except (json.JSONDecodeError, ValueError, Exception) as e:
            print(f"Report parse error: {e}")
            interview.strengths = "• Provided clear responses to technical queries\n• Demonstrated basic domain knowledge"
            interview.areas_of_improvement = "• Elaborate more on past project details\n• Focus on technical depth and problem-solving"
            interview.ai_summary = "Report generation had a minor error, but your performance shows potential. Focus on providing more detailed scenarios in your next attempt."
    else:
        interview.strengths = "• Completed the interview\n• Showed willingness to engage"
        interview.areas_of_improvement = "• Try to provide more detailed answers\n• Practice articulating thoughts clearly"
        interview.ai_summary = "Interview completed. Keep practicing to improve your performance."

    interview.total_score = total
    interview.max_score = max_total
    interview.overall_feedback = f"Score: {total}/{max_total}"
    interview.save()

    return interview
