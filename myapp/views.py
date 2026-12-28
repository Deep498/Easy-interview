import hashlib
import json
import time
import re
import uuid
import os
from concurrent.futures import ThreadPoolExecutor
from django.core.files.storage import default_storage
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, JsonResponse
from django.views.decorators.cache import never_cache
from django.utils import timezone
from django.db.models import Avg, Count, Q, F
from django.urls import path, reverse
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.serializers.json import DjangoJSONEncoder

from .models import Interview, Question, Answer, SystemSettings, ExpertQuestion, LiveRoom
from django.db.models.functions import Length, TruncDate
from .ai_utils import (
    extract_resume_text,
    generate_questions,
    evaluate_answer,
    generate_report,
    extract_skills_from_resume,
    analyze_resume,
    match_skill_choices,
)
from .email_utils import send_email_api

def cleanup_bad_data():
    """One-time cleanup to remove garbage questions (shorter than 10 characters)."""
    try:
        ExpertQuestion.objects.annotate(text_len=Length('question_text')).filter(text_len__lt=10).delete()
        Question.objects.annotate(text_len=Length('question_text')).filter(text_len__lt=10).delete()
    except Exception as e:
        print(f"Cleanup Error: {e}")

User = get_user_model()



def validate_password_strength(password):
    """Check password has at least 1 uppercase, 1 digit, and 1 special character."""
    errors = []
    if not re.search(r'[A-Z]', password):
        errors.append('at least one uppercase letter')
    if not re.search(r'[0-9]', password):
        errors.append('at least one digit')
    if not re.search(r'[!@#$%^&*()_+\-=\[\]{};\':"\\|,.<>\/?~`]', password):
        errors.append('at least one special character (!@#$%^&* etc.)')
    return errors


# ============================================
# AUTH VIEWS
# ============================================

def landing_page(request):
    return render(request, "myapp/landing.html")

def register_view(request):
    if request.user.is_authenticated:
        return redirect("home")
    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        email = request.POST.get("email", "").strip()
        password = request.POST.get("password")
        confirm = request.POST.get("confirm")

        if not username or not email or not password:
            messages.error(request, "All fields are required")
            return redirect("register")

        if password != confirm:
            messages.error(request, "Passwords do not match")
            return redirect("register")

        pwd_errors = validate_password_strength(password)
        if pwd_errors:
            messages.error(request, "Password must contain: " + ", ".join(pwd_errors))
            return redirect("register")

        if User.objects.filter(username=username).exists():
            messages.error(request, "This username is already taken")
            return redirect("register")

        if User.objects.filter(email=email).exists():
            messages.error(request, "This email is already registered")
            return redirect("register")

        # FIRST USER IS ADMIN: If this is the first user ever, make them admin/expert
        is_first_user = User.objects.count() == 0
        user = User.objects.create_user(username=username, email=email, password=password)
        
        if is_first_user:
            user.is_staff = True
            user.is_superuser = True
            user.save()
            messages.success(request, "Registration successful! You are the first user, so you have been granted Admin access.")
        else:
            messages.success(request, "Registration successful! Please login.")
            
        return redirect("login")

    return render(request, "myapp/register.html")


def login_view(request):
    if request.user.is_authenticated:
        # AUTO-UPGRADE: If already logged in as admin@gmail.com, ensure staff status
        if request.user.email and request.user.email.lower() == 'admin@gmail.com':
            if not request.user.is_staff:
                request.user.is_staff = True
                request.user.is_superuser = True
                request.user.save()
        
        if request.user.is_staff:
            return redirect("admin_dashboard")
        if request.user.is_expert:
            return redirect("expert_dashboard")
        return redirect("home")

    if request.method == "POST":
        email = request.POST.get("email", "").strip().lower()
        password = request.POST.get("password")

        user = User.objects.filter(email=email).first()
        if not user:
            messages.error(request, "Email not found. Please create an account.")
            return redirect("login")

        user_auth = authenticate(request, username=user.username, password=password)
        if user_auth is not None:
            # AUTO-UPGRADE ADMIN USER: Ensuring admin@gmail.com always has admin rights
            if email.lower() == 'admin@gmail.com':
                user_auth.is_staff = True
                user_auth.is_superuser = True
                user_auth.save()

            login(request, user_auth)
            messages.success(request, "Login successful!")
            
            # Check for 'next' parameter in URL
            next_url = request.GET.get('next')
            if next_url:
                return redirect(next_url)
            
            # Smart Redirection based on priority
            if user_auth.is_staff:
                return redirect("admin_dashboard")
            if user_auth.is_expert:
                return redirect("expert_dashboard")
            return redirect("home")
        else:
            messages.error(request, "Incorrect password. Please try again.")
            return redirect("login")

    return render(request, "myapp/login.html")


def logout_view(request):
    logout(request)
    messages.success(request, "Logged out successfully")
    return redirect("login")


import random
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.core.exceptions import ValidationError

# ============================================
# PASSWORD RESET (OTP FLOW)
# ============================================

import threading

def _send_otp_email(subject, message, from_email, recipient_list):
    """Send OTP email via SendGrid API to avoid Render port blocking."""
    for recipient in recipient_list:
        send_email_api(subject, message, recipient)

def forgot_password(request):
    if request.user.is_authenticated:
        return redirect("home")
        
    if request.method == "POST":
        email = request.POST.get("email", "").strip()
        
        # 1. Validate email format
        try:
            validate_email(email)
        except ValidationError:
            messages.error(request, "Please enter a valid email address.")
            return redirect("forgot_password")
            
        # 2. Check if user exists
        user = User.objects.filter(email=email).first()
        if not user:
            messages.error(request, "No account found with this email address.")
            return redirect("forgot_password")
            
        # 3. Generate 6-digit OTP
        otp = str(random.randint(100000, 999999))
        
        # 4. Store in session with expiry timestamp (1 minute)
        request.session['reset_otp'] = otp
        request.session['reset_email'] = email
        request.session['otp_verified'] = False
        request.session['otp_created_at'] = time.time()
        
        # 5. Send OTP email in background thread (non-blocking)
        subject = "Your Password Reset Code - Easy Interview"
        message = f"Hello {user.username},\n\nYour password reset code is: {otp}\n\nThis code will expire in 1 minute.\n\nEnter this code on the website to reset your password.\n\nThanks,\nThe Easy Interview Team"
        
        email_thread = threading.Thread(
            target=_send_otp_email,
            args=(subject, message, settings.DEFAULT_FROM_EMAIL, [email]),
            daemon=True,
        )
        email_thread.start()
        
        # Redirect immediately — don't wait for email to finish sending
        messages.success(request, f"Verification code sent to {email}")
        return redirect("verify_otp")
            
    return render(request, "myapp/forgot_password_otp.html")

def verify_otp(request):
    if request.user.is_authenticated:
        return redirect("home")
        
    email = request.session.get('reset_email')
    if not email:
        return redirect("forgot_password")

    # Calculate remaining seconds for countdown timer (1-minute = 60s window)
    otp_created_at = request.session.get('otp_created_at', 0)
    elapsed = time.time() - otp_created_at
    remaining_seconds = max(0, int(60 - elapsed))

    if request.method == "POST":
        user_otp = request.POST.get("otp", "").strip()
        stored_otp = request.session.get('reset_otp')

        # Check expiry first
        if remaining_seconds <= 0:
            # Clear expired OTP
            for key in ['reset_otp', 'reset_email', 'otp_verified', 'otp_created_at']:
                request.session.pop(key, None)
            messages.error(request, "Verification code has expired. Please request a new one.")
            return redirect("forgot_password")
        
        if user_otp == stored_otp:
            request.session['otp_verified'] = True
            messages.success(request, "Code verified! Please set your new password.")
            return redirect("reset_password_otp")
        else:
            messages.error(request, "Invalid verification code. Please try again.")
            return redirect("verify_otp")
            
    return render(request, "myapp/verify_otp.html", {
        'email': email,
        'remaining_seconds': remaining_seconds,
    })

def resend_otp(request):
    if request.user.is_authenticated:
        return redirect("home")
        
    email = request.session.get('reset_email')
    if not email:
        messages.error(request, "Please request a password reset first.")
        return redirect("forgot_password")
        
    user = User.objects.filter(email=email).first()
    if not user:
        messages.error(request, "No account found with this email address.")
        return redirect("forgot_password")
        
    # Generate new 6-digit OTP
    otp = str(random.randint(100000, 999999))
    
    # Store in session with new expiry (1 minute)
    request.session['reset_otp'] = otp
    request.session['otp_verified'] = False
    request.session['otp_created_at'] = time.time()
    
    # Send OTP email
    subject = "Your New Password Reset Code - Easy Interview"
    message = f"Hello {user.username},\n\nYour new password reset code is: {otp}\n\nThis code will expire in 1 minute.\n\nEnter this code on the website to reset your password.\n\nThanks,\nThe Easy Interview Team"
    
    email_thread = threading.Thread(
        target=_send_otp_email,
        args=(subject, message, settings.DEFAULT_FROM_EMAIL, [email]),
        daemon=True,
    )
    email_thread.start()
    
    messages.success(request, f"A new code has been sent to {email}")
    return redirect("verify_otp")

def reset_password_otp(request):
    if request.user.is_authenticated:
        return redirect("home")
        
    if not request.session.get('otp_verified'):
        messages.error(request, "Please verify your email first.")
        return redirect("forgot_password")
        
    email = request.session.get('reset_email')
    
    if request.method == "POST":
        password = request.POST.get("password")
        confirm = request.POST.get("confirm")
        
        if password != confirm:
            messages.error(request, "Passwords do not match")
            return redirect("reset_password_otp")
            
        pwd_errors = validate_password_strength(password)
        if pwd_errors:
            messages.error(request, "Password must contain: " + ", ".join(pwd_errors))
            return redirect("reset_password_otp")
            
        user = User.objects.filter(email=email).first()
        if user:
            user.set_password(password)
            user.save()
        
        # Clear session
        del request.session['reset_otp']
        del request.session['reset_email']
        del request.session['otp_verified']
        
        messages.success(request, "Password reset successfully! You can now log in.")
        return redirect("login")
        
    return render(request, "myapp/reset_password_otp.html", {'email': email})


# ============================================
# MAIN APP VIEWS
# ============================================

def _get_resumes_dir():
    resumes_dir = os.path.join(settings.MEDIA_ROOT, 'resumes')
    os.makedirs(resumes_dir, exist_ok=True)
    return resumes_dir


def _get_resume_pointer_path(user_id):
    return os.path.join(_get_resumes_dir(), f"_latest_user_{user_id}.json")


def _save_latest_resume_pointer(user_id, filename, uploaded_at=None, sha256_hash=""):
    """Persist per-user latest resume metadata so it survives logout/login and restarts."""
    try:
        data = {
            "filename": filename,
            "uploaded_at": float(uploaded_at or time.time()),
            "sha256": sha256_hash or "",
        }
        with open(_get_resume_pointer_path(user_id), "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception as exc:
        print(f"Resume pointer save warning: {exc}")


def _load_latest_resume_pointer(user_id):
    pointer_path = _get_resume_pointer_path(user_id)
    if not os.path.exists(pointer_path):
        return None
    try:
        with open(pointer_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("filename"):
            return data
    except Exception:
        return None
    return None


def _clean_display_resume_name(filename):
    """Strip internal user_<id>_<ts>_ prefix for user-friendly display."""
    base = os.path.basename(filename or "")
    return re.sub(r"^user_\d+_\d+_", "", base)


def _get_latest_resume_info(user, session=None):
    """
    Resolve the user's absolute latest existing resume file across:
    1. Active session upload
    2. Per-user persistent resume pointer file
    3. Latest Interview record in DB
    Returns dict {filename, display_name, rel_path, full_path, uploaded_at, sha256, latest_db_interview} or None.
    """
    resumes_dir = _get_resumes_dir()
    latest_db = Interview.objects.filter(
        user=user, resume__isnull=False
    ).exclude(resume='').order_by('-created_at', '-id').first()

    candidates = []

    if session:
        sess_fn = session.get('temp_resume_filename')
        if sess_fn:
            rel_path = f"resumes/{os.path.basename(sess_fn)}"
            if default_storage.exists(rel_path):
                candidates.append({
                    'filename': os.path.basename(sess_fn),
                    'rel_path': rel_path,
                    'uploaded_at': float(session.get('temp_resume_uploaded_at') or time.time()),
                    'sha256': session.get('last_resume_sha256', ''),
                    'source': 'session',
                })

    pointer = _load_latest_resume_pointer(user.id)
    if pointer:
        ptr_fn = os.path.basename(pointer['filename'])
        rel_path = f"resumes/{ptr_fn}"
        if default_storage.exists(rel_path):
            candidates.append({
                'filename': ptr_fn,
                'rel_path': rel_path,
                'uploaded_at': float(pointer.get('uploaded_at') or time.time()),
                'sha256': pointer.get('sha256', ''),
                'source': 'pointer',
            })

    if latest_db and latest_db.resume:
        db_rel = str(latest_db.resume)
        if default_storage.exists(db_rel):
            candidates.append({
                'filename': os.path.basename(db_rel),
                'rel_path': db_rel,
                'uploaded_at': float(latest_db.created_at.timestamp()) if latest_db.created_at else time.time(),
                'sha256': '',
                'source': 'db',
            })

    if not candidates:
        return None

    best = max(candidates, key=lambda c: c['uploaded_at'])
    best['display_name'] = _clean_display_resume_name(best['filename'])
    best['latest_db_interview'] = latest_db
    return best


@login_required
def home(request):
    interviews = list(
        Interview.objects.filter(user=request.user)
        .only('id', 'is_completed', 'total_score', 'max_score', 'completed_at', 'created_at', 'interview_type', 'skills', 'resume')
        .order_by('-completed_at', '-created_at')
    )
    total_interviews = len(interviews)
    completed_list = [iv for iv in interviews if iv.is_completed]
    completed_interviews = len(completed_list)

    scores = [
        (iv.total_score / iv.max_score) * 100
        for iv in completed_list
        if iv.max_score > 0
    ]
    avg_score = round(sum(scores) / len(scores), 1) if scores else 0

    latest_interview = completed_list[0] if completed_list else None
    has_resume = any(bool(iv.resume) for iv in interviews) or bool(_get_latest_resume_info(request.user, request.session))

    # Upcoming Live Interviews
    upcoming_interviews = LiveRoom.objects.filter(
        Q(participant=request.user) | Q(created_by=request.user),
        is_active=True,
        status__in=['scheduled', 'live']
    ).select_related('created_by').order_by('scheduled_at').distinct()

    context = {
        'total_interviews': total_interviews,
        'completed_interviews': completed_interviews,
        'avg_score': avg_score,
        'latest_interview': latest_interview,
        'has_resume': has_resume,
        'upcoming_interviews': upcoming_interviews,
    }
    return render(request, "myapp/home.html", context)


def _read_resume(name):
    """Read an object key without requiring a local filesystem path."""
    if not name:
        return ""
    try:
        with default_storage.open(name, "rb") as stream:
            return extract_resume_text(stream)
    except FileNotFoundError:
        return ""


@login_required
def resume_view(request):
    """Upload resume (Step 1)."""
    if request.method == "POST":
        resume_file = request.FILES.get("resume")
        if not resume_file:
            if _get_latest_resume_info(request.user, request.session):
                return redirect("configure_interview")

            messages.error(request, "Please upload your resume")
            return redirect("resume")

        # Validation: PDF and 3MB
        if not resume_file.name.lower().endswith('.pdf'):
            messages.error(request, "Resume must be in PDF format.")
            return redirect("resume")

        if resume_file.size > 3 * 1024 * 1024:
            messages.error(request, "Resume must be under 3 MB in size.")
            return redirect("resume")

        # Compute file SHA-256 to prevent duplicate saves on rapid/double clicks
        hasher = hashlib.sha256()
        for chunk in resume_file.chunks():
            hasher.update(chunk)
        file_hash = hasher.hexdigest()
        resume_file.seek(0)

        now_ts = time.time()
        existing_info = _get_latest_resume_info(request.user, request.session)
        if existing_info and existing_info.get('sha256') == file_hash and default_storage.exists(existing_info['rel_path']):
            filename = existing_info['filename']
        else:
            safe_base = re.sub(r'[^A-Za-z0-9._-]', '_', os.path.basename(resume_file.name))
            unique_name = f"user_{request.user.id}_{int(now_ts * 1000)}_{safe_base}"
            saved_path = default_storage.save(f"resumes/{unique_name}", resume_file)
            filename = os.path.basename(saved_path)

        # Persist in session AND per-user disk pointer AND any unstarted pending interview
        request.session['temp_resume_filename'] = filename
        request.session['temp_resume_uploaded_at'] = now_ts
        request.session['last_resume_sha256'] = file_hash
        request.session.pop('resume_analysis_cache', None)
        _save_latest_resume_pointer(request.user.id, filename, uploaded_at=now_ts, sha256_hash=file_hash)

        pending_unstarted = (
            Interview.objects.filter(user=request.user, is_completed=False)
            .annotate(q_count=Count('questions'), a_count=Count('answers'))
            .filter(q_count=0, a_count=0)
            .order_by('-created_at', '-id')
            .first()
        )
        if pending_unstarted:
            pending_unstarted.resume.name = f"resumes/{filename}"
            pending_unstarted.created_at = timezone.now()
            pending_unstarted.save(update_fields=['resume', 'created_at'])

        return redirect("configure_interview")

    latest_info = _get_latest_resume_info(request.user, request.session)

    return render(request, "myapp/resume.html", {
        'latest_resume': latest_info['latest_db_interview'] if latest_info else None,
        'temp_resume_filename': latest_info['display_name'] if latest_info else None,
        'active_resume_name': latest_info['display_name'] if latest_info else None,
    })


@login_required
def configure_interview(request):
    """Configure interview settings (Step 2)."""
    latest_info = _get_latest_resume_info(request.user, request.session)
    if not latest_info:
        messages.error(request, "Please upload a resume first.")
        return redirect("resume")


    if request.method == "POST":
        # Prevent duplicate Interview creation on double-click/double-POST
        submitted_token = request.POST.get("config_submit_token", "").strip()
        session_token = request.session.get("config_submit_token")
        if submitted_token and submitted_token != session_token:
            messages.info(request, "Your configuration was already saved.")
            return redirect("home")

        interview_type = request.POST.get("interview_type")
        skills = request.POST.getlist("skills")
        difficulty_level = request.POST.get("difficulty_level", "medium")

        if not interview_type:
            messages.error(request, "Please select an interview type.")
            return redirect("configure_interview")

        if interview_type == 'technical' and not skills:
            messages.error(request, "Please select at least one skill for a Technical Interview.")
            return redirect("configure_interview")

        if not skills:
            skills = ['general']

        # Consume submit token after validation succeeds
        request.session.pop("config_submit_token", None)

        interview = Interview.objects.create(
            user=request.user,
            resume=latest_info['rel_path'],
            interview_type=interview_type,
            skills=','.join(skills),
            difficulty_level=difficulty_level,
        )
        interview.resume.name = latest_info['rel_path']
        interview.save(update_fields=['resume'])

        request.session.pop('temp_resume_filename', None)
        request.session.pop('temp_resume_uploaded_at', None)
        _save_latest_resume_pointer(
            request.user.id,
            latest_info['filename'],
            uploaded_at=time.time(),
            sha256_hash=latest_info.get('sha256', ''),
        )

        messages.success(request, "Configuration saved successfully! Click 'Start Interview' to begin.")
        return redirect("home")

    # Generate one-time token for form submission deduplication
    submit_token = uuid.uuid4().hex
    request.session["config_submit_token"] = submit_token

    # Analyze resume once per file fingerprint (prevents repeated Gemini API calls on refresh)
    rel_path = latest_info['rel_path']
    has_api_key = bool((getattr(settings, 'GEMINI_API_KEY', '') or '').strip())
    cache_key = f"{rel_path}:{int(latest_info['uploaded_at'])}:{int(has_api_key)}"
    cached = request.session.get('resume_analysis_cache')

    if isinstance(cached, dict) and cached.get('cache_key') == cache_key and isinstance(cached.get('analysis'), dict):
        analysis = cached['analysis']
    else:
        with default_storage.open(rel_path, 'rb') as f:
            resume_text = extract_resume_text(f)
        analysis = analyze_resume(resume_text)
        request.session['resume_analysis_cache'] = {
            'cache_key': cache_key,
            'analysis': analysis,
        }

    detected_skills = analysis.get('skills', [])
    detected_technologies = analysis.get('technologies', [])
    detected_education = analysis.get('education', [])
    detected_experience = analysis.get('experience', [])
    resume_summary = analysis.get('summary', '')
    combined_for_matching = detected_skills + detected_technologies
    matched_skill_values = match_skill_choices(combined_for_matching, Interview.SKILL_CHOICES)

    return render(request, "myapp/configure_interview.html", {
        'skill_choices': Interview.SKILL_CHOICES,
        'has_new_upload': bool(request.session.get('temp_resume_filename')),
        'latest_resume': latest_info.get('latest_db_interview'),
        'active_resume_name': latest_info['display_name'],
        'detected_skills': detected_skills,
        'detected_technologies': detected_technologies,
        'detected_education': detected_education,
        'detected_experience': detected_experience,
        'resume_summary': resume_summary,
        'matched_skill_values': matched_skill_values,
        'ai_available': analysis.get('ai_used', False),
        'ai_error_message': analysis.get('error_message', ''),
        'config_submit_token': submit_token,
    })


@login_required
@never_cache
def view_resume(request):
    """View the latest uploaded resume."""
    latest_info = _get_latest_resume_info(request.user, request.session)
    if not latest_info:
        messages.error(request, "No resume found. Please upload one first.")
        return redirect("resume")

    cache_bust = int(latest_info['uploaded_at'] * 1000)
    resume_url = f"{reverse('serve_latest_resume')}?v={cache_bust}"

    return render(request, "myapp/view_resume.html", {
        'resume_url': resume_url,
        'resume_filename': latest_info['display_name'],
    })


@login_required
def serve_latest_resume(request):
    """Stream the user's latest uploaded resume inline with strict no-cache headers."""
    latest_info = _get_latest_resume_info(request.user, request.session)
    if not latest_info or not default_storage.exists(latest_info['rel_path']):
        messages.error(request, "No resume found. Please upload one first.")
        return redirect("resume")

    response = FileResponse(
        default_storage.open(latest_info['rel_path'], 'rb'),
        content_type='application/pdf',
    )
    safe_name = latest_info['display_name'].replace('"', '')
    response['Content-Disposition'] = f'inline; filename="{safe_name}"'
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response['Pragma'] = 'no-cache'
    response['Expires'] = '0'
    return response


@login_required
def start_interview(request):
    """Start a new interview using the latest uploaded resume."""
    latest_iv = Interview.objects.filter(
        user=request.user, is_completed=False
    ).order_by('-created_at', '-id').first()

    latest_info = _get_latest_resume_info(request.user, request.session)

    # Check if user uploaded a newer resume than the existing in-progress interview
    has_newer_resume = False
    if latest_iv and latest_info:
        iv_ts = latest_iv.created_at.timestamp() if latest_iv.created_at else 0
        if str(latest_iv.resume) != latest_info['rel_path'] and latest_info['uploaded_at'] > iv_ts:
            has_newer_resume = True

    if latest_iv and not has_newer_resume and latest_iv.questions.exists():
        return redirect("interview", interview_id=latest_iv.id)

    if not latest_iv and not latest_info:
        messages.warning(request, "Please upload your resume first before starting an interview.")
        return redirect("resume")

    if latest_iv and not has_newer_resume and not latest_iv.questions.exists():
        interview = latest_iv
        if latest_info and str(interview.resume) != latest_info['rel_path']:
            interview.resume.name = latest_info['rel_path']
            interview.save(update_fields=['resume'])
    else:
        source_iv = latest_iv or (latest_info.get('latest_db_interview') if latest_info else None)
        interview = Interview.objects.create(
            user=request.user,
            resume=latest_info['rel_path'] if latest_info else source_iv.resume,
            interview_type=source_iv.interview_type if source_iv else 'technical',
            skills=source_iv.skills if source_iv else 'general',
            difficulty_level=source_iv.difficulty_level if source_iv else 'medium',
        )
        request.session.pop('temp_resume_filename', None)
        request.session.pop('temp_resume_uploaded_at', None)

    with default_storage.open(str(interview.resume), 'rb') as f:
        resume_text = extract_resume_text(f)
    skills_list = interview.skills_list

    seen_qs_raw = list(Question.objects.filter(
        interview__user=request.user
    ).values_list('question_text', flat=True))
    seen_questions = [q.strip().lower() for q in seen_qs_raw if q]

    import random as _random
    all_expert_qs = list(ExpertQuestion.objects.filter(
        skill__in=skills_list,
        difficulty=interview.difficulty_level,
    ).annotate(text_len=Length('question_text')).filter(text_len__gte=10))

    available_expert_qs = [
        eq for eq in all_expert_qs
        if eq.question_text.strip().lower() not in seen_questions
    ]
    _random.shuffle(available_expert_qs)
    picked_expert_qs = available_expert_qs[:5]

    questions_to_create = []
    for idx, eq in enumerate(picked_expert_qs):
        questions_to_create.append(Question(
            interview=interview,
            question_text=eq.question_text,
            ideal_answer=eq.ideal_answer or '',
            order=idx + 1,
        ))

    needed_ai_count = 10 - len(picked_expert_qs)
    if needed_ai_count > 0:
        questions_data = generate_questions(
            resume_text,
            interview.interview_type,
            skills_list,
            interview.difficulty_level,
            count=needed_ai_count,
            seen_questions=seen_questions,
        )

        current_order = len(picked_expert_qs)
        for q_data in questions_data:
            current_order += 1
            questions_to_create.append(Question(
                interview=interview,
                question_text=q_data.get('question', f'Question {current_order}'),
                ideal_answer=q_data.get('ideal_answer', ''),
                order=current_order,
            ))

    if questions_to_create:
        Question.objects.bulk_create(questions_to_create)

    return redirect("interview", interview_id=interview.id)


@login_required
def take_interview(request, interview_id):
    """Interview page – shows one question at a time."""
    interview = get_object_or_404(Interview, id=interview_id, user=request.user)

    if interview.is_completed:
        return redirect("result", interview_id=interview.id)

    questions = list(Question.objects.filter(interview=interview).order_by('order'))

    if not questions:
        messages.error(request, "No questions were generated. Please try starting a new interview.")
        return redirect("home")

    # Serialize questions as proper JSON for JavaScript
    questions_list = [
        {
            'id': q.id,
            'question_text': q.question_text,
            'order': q.order,
        }
        for q in questions
    ]

    questions_json = json.dumps(questions_list, cls=DjangoJSONEncoder)

    # Fetch system settings and override timer based on difficulty
    system_settings = SystemSettings.objects.first()
    difficulty_timers = {
        'easy': 30,
        'medium': 20,
        'hard': 10
    }

    timer_minutes = difficulty_timers.get(interview.difficulty_level, 25)

    # === TIMER PERSISTENCE: compute remaining seconds ===
    total_seconds = timer_minutes * 60
    now = timezone.now()

    if not interview.started_at:
        interview.started_at = now
        interview.save(update_fields=['started_at'])
        remaining_seconds = total_seconds
    else:
        elapsed = (now - interview.started_at).total_seconds()
        remaining_seconds = max(0, int(total_seconds - elapsed))

    # If time expired while away, auto-submit
    if remaining_seconds <= 0:
        if not interview.is_completed:
            interview.is_completed = True
            interview.completed_at = now
            interview.save()
            existing_q_ids = set(
                Answer.objects.filter(interview=interview).values_list('question_id', flat=True)
            )
            missing_answers = [
                Answer(
                    interview=interview,
                    question=question,
                    user_answer='(No answer provided - time expired)',
                    marks_obtained=0,
                    max_marks=10,
                    feedback='Time expired before this question was answered.',
                )
                for question in questions
                if question.id not in existing_q_ids
            ]
            if missing_answers:
                Answer.objects.bulk_create(missing_answers)
            generate_report(interview)
            messages.warning(request, '⏰ Your interview time expired. Here are your results.')
        return redirect("result", interview_id=interview.id)
    # === END TIMER PERSISTENCE ===

    return render(request, "myapp/interview.html", {
        "interview": interview,
        "questions_json": questions_json,
        "total_questions": len(questions),
        "system_settings": system_settings,
        "remaining_seconds": remaining_seconds,
    })


@login_required
def submit_interview(request, interview_id):
    """Submit all answers and generate AI report."""
    if request.method != "POST":
        return redirect("interview", interview_id=interview_id)

    interview = get_object_or_404(Interview, id=interview_id, user=request.user)

    if interview.is_completed:
        return redirect("result", interview_id=interview.id)

    questions = list(Question.objects.filter(interview=interview).order_by('order'))
    submitted_texts = [
        request.POST.get(f"answer_{q.id}", "").strip() or "(No answer provided)"
        for q in questions
    ]

    # Evaluate answers concurrently to avoid serial API wait
    def _eval_one(item):
        q, ans_text = item
        return evaluate_answer(
            q.question_text,
            ans_text,
            q.ideal_answer or "",
            interview.interview_type,
        )

    with ThreadPoolExecutor(max_workers=5) as pool:
        eval_results = list(pool.map(_eval_one, zip(questions, submitted_texts)))

    answer_objs = [
        Answer(
            interview=interview,
            question=q,
            user_answer=ans_text,
            marks_obtained=score,
            max_marks=10,
            feedback=feedback,
        )
        for q, ans_text, (score, feedback) in zip(questions, submitted_texts, eval_results)
    ]
    if answer_objs:
        Answer.objects.bulk_create(answer_objs)

    interview.is_completed = True
    interview.completed_at = timezone.now()
    interview.save()

    generate_report(interview)

    messages.success(request, "Interview completed! Here's your AI-generated report.")
    return redirect("result", interview_id=interview.id)


@login_required
def result(request, interview_id):
    """Show AI-generated interview report."""
    # Staff/admin can view any report, regular users only their own
    if request.user.is_staff:
        interview = get_object_or_404(Interview, id=interview_id)
    else:
        interview = get_object_or_404(Interview, id=interview_id, user=request.user)
    answers = Answer.objects.filter(interview=interview).select_related('question').order_by('question__order')

    return render(request, "myapp/result.html", {
        "interview": interview,
        "answers": answers,
    })


@login_required
def retry_interview(request, interview_id=None):
    """Retry interview – uses same resume, generates new questions."""
    latest_info = _get_latest_resume_info(request.user, request.session)
    if interview_id:
        old_interview = get_object_or_404(Interview, id=interview_id, user=request.user)
        source = old_interview
        resume_ref = latest_info['rel_path'] if latest_info else source.resume
    else:
        source = latest_info.get('latest_db_interview') if latest_info else None
        resume_ref = latest_info['rel_path'] if latest_info else (source.resume if source else None)

    if not resume_ref and not source:
        messages.warning(request, "Please upload your resume first.")
        return redirect("resume")

    # Create new interview using latest resume
    interview = Interview.objects.create(
        user=request.user,
        resume=resume_ref,
        interview_type=source.interview_type if source else 'technical',
        skills=source.skills if source else 'general',
        difficulty_level=source.difficulty_level if source else 'medium',
    )

    seen_qs_raw = list(Question.objects.filter(
        interview__user=request.user
    ).values_list('question_text', flat=True))

    with default_storage.open(str(interview.resume), 'rb') as f:
        resume_text = extract_resume_text(f)
    questions_data = generate_questions(
        resume_text,
        interview.interview_type,
        interview.skills_list,
        interview.difficulty_level,
        seen_questions=seen_qs_raw,
    )

    Question.objects.bulk_create([
        Question(
            interview=interview,
            question_text=q_data.get('question', f'Question {idx + 1}'),
            ideal_answer=q_data.get('ideal_answer', ''),
            order=idx + 1,
        )
        for idx, q_data in enumerate(questions_data)
    ])

    return redirect("interview", interview_id=interview.id)


@login_required
def history_view(request):
    """Interview history."""
    interviews = list(Interview.objects.filter(user=request.user).order_by("-created_at"))

    total_all = len(interviews)
    completed = [iv for iv in interviews if iv.is_completed]
    completed_count = len(completed)
    technical_count = sum(1 for iv in interviews if iv.interview_type == 'technical')
    hr_count = sum(1 for iv in interviews if iv.interview_type == 'hr')

    scores = [
        (iv.total_score / iv.max_score) * 100
        for iv in completed
        if iv.max_score > 0
    ]
    avg_score = round(sum(scores) / len(scores), 1) if scores else 0
    best_score = round(max(scores), 0) if scores else 0

    return render(request, "myapp/history.html", {
        "interviews": interviews,
        "total_all": total_all,
        "completed_count": completed_count,
        "avg_score": avg_score,
        "best_score": best_score,
        "technical_count": technical_count,
        "hr_count": hr_count,
    })


@login_required
def profile_view(request):
    all_interviews = list(Interview.objects.filter(user=request.user).order_by('-completed_at', '-created_at'))
    completed = [iv for iv in all_interviews if iv.is_completed]
    total_interviews = len(completed)

    scores = [
        (iv.total_score / iv.max_score) * 100
        for iv in completed
        if iv.max_score > 0
    ]
    avg_score = round(sum(scores) / len(scores), 1) if scores else 0

    recent_interviews = completed[:5]
    best_interview = max(completed, key=lambda iv: iv.score_percentage, default=None)
    best_pct = best_interview.score_percentage if best_interview else 0

    technical_count = sum(1 for iv in completed if iv.interview_type == 'technical')
    hr_count = sum(1 for iv in completed if iv.interview_type == 'hr')

    return render(request, "myapp/profile.html", {
        "user": request.user,
        "total_interviews": total_interviews,
        "average_score": avg_score,
        "recent_interviews": recent_interviews,
        "best_interview": best_interview,
        "best_score": best_pct,
        "technical_count": technical_count,
        "hr_count": hr_count,
        "total_all": len(all_interviews),
    })


@login_required
def settings_view(request):
    return render(request, "myapp/settings.html")


@login_required
def change_password(request):
    if request.method == "POST":
        current_password = request.POST.get("current_password")
        new_password = request.POST.get("new_password")
        confirm_password = request.POST.get("confirm_password")

        if not request.user.check_password(current_password):
            messages.error(request, "Current password is incorrect")
            return redirect("settings")

        if new_password != confirm_password:
            messages.error(request, "Passwords do not match")
            return redirect("settings")

        pwd_errors = validate_password_strength(new_password)
        if pwd_errors:
            messages.error(request, "Password must contain: " + ", ".join(pwd_errors))
            return redirect("settings")

        request.user.set_password(new_password)
        request.user.save()
        update_session_auth_hash(request, request.user)
        messages.success(request, "Password changed successfully")
        return redirect("settings")

    return redirect("settings")


@login_required
def delete_account(request):
    if request.method == "POST":
        request.user.delete()
        return redirect("login")
    return redirect("settings")


@login_required
def update_profile(request):
    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        email = request.POST.get("email", "").strip()

        if username:
            request.user.username = username
        if email:
            request.user.email = email

        # Handle profile photo upload
        profile_photo = request.FILES.get("profile_photo")
        if profile_photo:
            request.user.profile_photo = profile_photo

        # Handle password change
        current_password = request.POST.get("current_password", "").strip()
        new_password = request.POST.get("new_password", "").strip()
        confirm_password = request.POST.get("confirm_password", "").strip()

        if current_password and new_password:
            if not request.user.check_password(current_password):
                messages.error(request, "Current password is incorrect")
                return redirect("profile")

            if new_password != confirm_password:
                messages.error(request, "New passwords do not match")
                return redirect("profile")

            pwd_errors = validate_password_strength(new_password)
            if pwd_errors:
                messages.error(request, "Password must contain: " + ", ".join(pwd_errors))
                return redirect("profile")

            request.user.set_password(new_password)
            request.user.save()
            update_session_auth_hash(request, request.user)
            messages.success(request, "Profile and password updated successfully")
            return redirect("profile")

        request.user.save()
        messages.success(request, "Profile updated successfully")
        return redirect("profile")

    return render(request, "myapp/update_profile.html")


# ============================================
# ADMIN VIEWS
# ============================================

def admin_dashboard(request):
    if not request.user.is_staff:
        return redirect("home")

    # Handle demo data generation if requested
    if request.GET.get('generate_demo') == 'true':
        cleanup_bad_data()
        import random
        from datetime import timedelta
        try:
            # 1. Clear old demo data to make room for new users
            Interview.objects.filter(skills="Demo Data").delete()

            # 2. Ensure demo users exist
            demo_names = ['devarsh', 'het', 'jeel']
            demo_users = []
            for name in demo_names:
                d_user, created = User.objects.get_or_create(
                    username=name, 
                    defaults={'email': f'{name}@example.com'}
                )
                if created:
                    d_user.set_password('Demo@123')
                    d_user.save()
                demo_users.append(d_user)

            # 3. Create a few test interviews with diverse scores
            # Low (20%), Mid (55%), High (85%)
            score_targets = [0.2, 0.2, 0.55, 0.55, 0.55, 0.85] 
            for target_pct in score_targets:
                max_score = 100
                total_score = int(max_score * (target_pct + random.uniform(-0.05, 0.05)))
                Interview.objects.create(
                    user=random.choice(demo_users),
                    interview_type=random.choice(['technical', 'hr']),
                    is_completed=True,
                    total_score=total_score,
                    max_score=max_score,
                    completed_at=timezone.now() - timedelta(days=random.randint(0, 5)),
                    skills="Demo Data",
                    strengths="• Good effort in demo\n• Clear communication",
                    areas_of_improvement="• Improve depth\n• Practice timing",
                    ai_summary="This is an automatically generated demo interview."
                )
            messages.success(request, "🎉 Dashboard cleared and refreshed with new data for devarsh, het, and jeel!")
        except Exception as e:
            messages.error(request, f"Error generating demo data: {e}")
        return redirect("admin_dashboard")

    from datetime import timedelta

    today = timezone.now().date()
    seven_days_ago = timezone.now() - timedelta(days=7)

    user_stats = User.objects.filter(is_staff=False).aggregate(
        total_users=Count('id'),
        active_users=Count('id', filter=Q(is_active=True)),
        blocked_users=Count('id', filter=Q(is_active=False)),
        today_signups=Count('id', filter=Q(date_joined__date=today)),
    )
    total_users = user_stats['total_users']
    active_users = user_stats['active_users']
    blocked_users = user_stats['blocked_users']
    today_signups = user_stats['today_signups']

    iv_stats = Interview.objects.aggregate(
        total_interviews=Count('id'),
        completed_interviews=Count('id', filter=Q(is_completed=True)),
        in_progress_interviews=Count('id', filter=Q(is_completed=False)),
        interviews_today=Count('id', filter=Q(created_at__date=today)),
        interviews_this_week=Count('id', filter=Q(created_at__gte=seven_days_ago)),
        technical_count=Count('id', filter=Q(interview_type='technical')),
        hr_count=Count('id', filter=Q(interview_type='hr')),
        avg_score_raw=Avg('total_score', filter=Q(is_completed=True)),
        avg_max_raw=Avg('max_score', filter=Q(is_completed=True)),
        low_scores=Count('id', filter=Q(is_completed=True, total_score__lt=F('max_score') * 0.4)),
        mid_scores=Count('id', filter=Q(is_completed=True, total_score__gte=F('max_score') * 0.4, total_score__lt=F('max_score') * 0.7)),
        high_scores=Count('id', filter=Q(is_completed=True, total_score__gte=F('max_score') * 0.7)),
    )
    total_interviews = iv_stats['total_interviews']
    completed_interviews = iv_stats['completed_interviews']
    in_progress_interviews = iv_stats['in_progress_interviews']
    interviews_today = iv_stats['interviews_today']
    interviews_this_week = iv_stats['interviews_this_week']
    technical_count = iv_stats['technical_count']
    hr_count = iv_stats['hr_count']

    avg_score_raw = iv_stats['avg_score_raw'] or 0
    avg_max_raw = iv_stats['avg_max_raw'] or 1
    avg_percentage = round((avg_score_raw / avg_max_raw) * 100, 1) if avg_max_raw > 0 else 0
    completion_rate = round((completed_interviews / total_interviews) * 100, 1) if total_interviews > 0 else 0

    # Chart 1: Daily Trends (Last 7 days) in 1 grouped query
    daily_rows = (
        Interview.objects.filter(created_at__date__gte=today - timedelta(days=6))
        .annotate(day=TruncDate('created_at'))
        .values('day')
        .annotate(cnt=Count('id'))
    )
    daily_map = {row['day']: row['cnt'] for row in daily_rows}
    trends_labels = []
    trends_data = []
    for i in range(6, -1, -1):
        day = today - timedelta(days=i)
        trends_labels.append(day.strftime("%b %d"))
        trends_data.append(daily_map.get(day, 0))

    # Chart 2: Score Distribution (Completed interviews)
    score_labels = ['Low (0-40%)', 'Mid (40-70%)', 'High (70-100%)']
    score_data = [iv_stats['low_scores'], iv_stats['mid_scores'], iv_stats['high_scores']]

    # Recent activity
    recent_interviews = Interview.objects.select_related('user').order_by('-created_at')[:8]

    # Top performers
    completed_qs = Interview.objects.filter(is_completed=True)
    top_performers = []
    for iv in completed_qs.select_related('user').order_by('-total_score')[:5]:
        pct = round((iv.total_score / iv.max_score) * 100, 1) if iv.max_score > 0 else 0
        top_performers.append({'user': iv.user, 'score': pct, 'type': iv.get_interview_type_display(), 'date': iv.created_at})

    # Recent users
    recent_users = User.objects.filter(is_staff=False).order_by('-date_joined')[:5]

    context = {
        "total_users": total_users,
        "active_users": active_users,
        "blocked_users": blocked_users,
        "today_signups": today_signups,
        "total_interviews": total_interviews,
        "completed_interviews": completed_interviews,
        "in_progress_interviews": in_progress_interviews,
        "interviews_today": interviews_today,
        "interviews_this_week": interviews_this_week,
        "avg_percentage": avg_percentage,
        "completion_rate": completion_rate,
        "technical_count": technical_count,
        "hr_count": hr_count,
        "trends_labels": trends_labels,
        "trends_data": trends_data,
        "score_labels": score_labels,
        "score_data": score_data,
        "recent_interviews": recent_interviews,
        "top_performers": top_performers,
        "recent_users": recent_users,
    }
    return render(request, "admin/admin_dashboard.html", context)


def manage_users(request):
    if not request.user.is_staff:
        return redirect("home")
    from django.core.paginator import Paginator
    search = request.GET.get("q", "").strip()
    status_filter = request.GET.get("status", "all")

    users = User.objects.filter(is_staff=False).order_by("-date_joined")

    if search:
        users = users.filter(username__icontains=search) | users.filter(email__icontains=search)

    if status_filter == "active":
        users = users.filter(is_active=True)
    elif status_filter == "blocked":
        users = users.filter(is_active=False)

    paginator = Paginator(users, 10)
    page = request.GET.get("page")
    users = paginator.get_page(page)

    return render(request, "admin/manage_users.html", {
        "users": users,
        "search": search,
        "status_filter": status_filter,
    })


def view_user(request, id):
    if not request.user.is_staff:
        return redirect("home")
    user = get_object_or_404(User, id=id)
    interviews = Interview.objects.filter(user=user).order_by('-created_at')
    completed = interviews.filter(is_completed=True)

    total_interviews = interviews.count()
    completed_count = completed.count()
    technical_count = interviews.filter(interview_type='technical').count()
    hr_count = interviews.filter(interview_type='hr').count()

    avg_score = 0
    if completed_count > 0:
        scores = []
        for iv in completed:
            if iv.max_score > 0:
                scores.append(round((iv.total_score / iv.max_score) * 100, 1))
        avg_score = round(sum(scores) / len(scores), 1) if scores else 0

    return render(request, "admin/view_user.html", {
        "user_obj": user,
        "interviews": interviews,
        "total_interviews": total_interviews,
        "completed_count": completed_count,
        "technical_count": technical_count,
        "hr_count": hr_count,
        "avg_score": avg_score,
    })


def block_user(request, id):
    if not request.user.is_staff:
        return redirect("home")
    user = get_object_or_404(User, id=id)
    user.is_active = not user.is_active
    user.save()
    return redirect("manage_users")


def delete_user(request, id):
    if not request.user.is_staff:
        return redirect("home")
    user = get_object_or_404(User, id=id)
    user.delete()
    return redirect("manage_users")


def admin_reports(request):
    if not request.user.is_staff:
        return redirect("home")
    from django.core.paginator import Paginator

    type_filter = request.GET.get("type", "all")
    status_filter = request.GET.get("status", "all")

    reports = Interview.objects.select_related("user").all().order_by("-created_at")

    if type_filter == "technical":
        reports = reports.filter(interview_type="technical")
    elif type_filter == "hr":
        reports = reports.filter(interview_type="hr")

    if status_filter == "completed":
        reports = reports.filter(is_completed=True)
    elif status_filter == "in_progress":
        reports = reports.filter(is_completed=False)

    paginator = Paginator(reports, 15)
    page = request.GET.get("page")
    reports = paginator.get_page(page)

    return render(request, "admin/reports.html", {
        "reports": reports,
        "type_filter": type_filter,
        "status_filter": status_filter,
    })


def admin_settings(request):
    if not request.user.is_staff:
        return redirect("home")
    settings_obj, created = SystemSettings.objects.get_or_create(id=1)
    if request.method == "POST":
        settings_obj.allow_registration = 'allow_registration' in request.POST
        settings_obj.interview_timer = request.POST.get("interview_timer", 30)
        settings_obj.maintenance_mode = 'maintenance_mode' in request.POST
        settings_obj.site_base_url = request.POST.get("site_base_url", "http://127.0.0.1:8000").strip()
        settings_obj.save()
        messages.success(request, "Settings saved successfully!")
    return render(request, "admin/admin_settings.html", {"settings": settings_obj})


def admin_logout(request):
    logout(request)
    return redirect("login")


@login_required
@never_cache
def admin_view_resume(request, interview_id):
    """Allow admin to view/download a user's resume."""
    if not request.user.is_staff:
        return redirect("home")
    interview = get_object_or_404(Interview, id=interview_id)
    if not interview.resume:
        messages.error(request, "No resume file found for this interview.")
        return redirect("admin_reports")

    try:
        return FileResponse(interview.resume.open('rb'), as_attachment=False)
    except FileNotFoundError:
        messages.error(request, "Resume file not found in storage.")
        return redirect("admin_reports")


# === EXPERT FEATURE ===
# ============================================
# EXPERT QUESTION BANK VIEWS
# ============================================

@login_required
def expert_questions(request):
    """Expert question bank — list, add, edit, delete."""
    if not request.user.is_expert and not request.user.is_staff:
        messages.error(request, "You don't have expert access.")
        return redirect("home")

    # Handle add / edit / delete via POST
    if request.method == "POST":
        action = request.POST.get("action")

        if action == "add":
            question_text = request.POST.get("question_text", "").strip()
            ideal_answer = request.POST.get("ideal_answer", "").strip()
            skill = request.POST.get("skill", "general")
            difficulty = request.POST.get("difficulty", "medium")

            if not question_text or len(question_text) < 10:
                messages.error(request, "Question text is too short. Please provide a professional, complete question (min 10 characters).")
            else:
                ExpertQuestion.objects.create(
                    question_text=question_text,
                    ideal_answer=ideal_answer,
                    skill=skill,
                    difficulty=difficulty,
                    created_by=request.user,
                )
                messages.success(request, "Question added successfully!")
            return redirect("expert_questions")

        elif action == "edit":
            eq_id = request.POST.get("eq_id")
            eq = get_object_or_404(ExpertQuestion, id=eq_id)
            # Only creator or admin can edit
            if eq.created_by != request.user and not request.user.is_staff:
                messages.error(request, "You can only edit your own questions.")
                return redirect("expert_questions")

            eq.question_text = request.POST.get("question_text", eq.question_text).strip()
            eq.ideal_answer = request.POST.get("ideal_answer", "").strip()
            eq.skill = request.POST.get("skill", eq.skill)
            eq.difficulty = request.POST.get("difficulty", eq.difficulty)
            eq.save()
            messages.success(request, "Question updated!")
            return redirect("expert_questions")

        elif action == "delete":
            eq_id = request.POST.get("eq_id")
            eq = get_object_or_404(ExpertQuestion, id=eq_id)
            if eq.created_by != request.user and not request.user.is_staff:
                messages.error(request, "You can only delete your own questions.")
                return redirect("expert_questions")
            eq.delete()
            messages.success(request, "Question deleted!")
            return redirect("expert_questions")

    # List questions — experts see their own, admins see all
    if request.user.is_staff:
        questions = ExpertQuestion.objects.all()
    else:
        questions = ExpertQuestion.objects.filter(created_by=request.user)

    return render(request, "myapp/expert_questions.html", {
        "questions": questions,
        "skill_choices": Interview.SKILL_CHOICES,
        "difficulty_choices": Interview.DIFFICULTY_CHOICES,
    })


def toggle_expert(request, id):
    """Admin toggles expert status on a user."""
    if not request.user.is_staff:
        return redirect("home")
    user = get_object_or_404(User, id=id)
    user.is_expert = not user.is_expert
    user.save()
    status = "Expert" if user.is_expert else "Regular User"
    messages.success(request, f"{user.username} is now: {status}")
    return redirect("view_user", id=user.id)

# === END EXPERT FEATURE ===


# === LIVE INTERVIEW FEATURE ===
# ============================================
# LIVE VIDEO INTERVIEW ROOMS (JITSI MEET)
# ============================================

@login_required
def live_rooms(request):
    """List live rooms and create new ones."""
    if request.method == "POST":
        # Only experts and staff can create rooms
        if not request.user.is_expert and not request.user.is_staff:
            messages.error(request, "Only experts can create live rooms.")
            return redirect("live_rooms")

        title = request.POST.get("title", "Live Interview").strip()
        participant_id = request.POST.get("participant_id", "").strip()
        room_name = f"easy-interview-{uuid.uuid4().hex[:12]}"

        room = LiveRoom.objects.create(
            room_name=room_name,
            title=title or "Live Interview",
            created_by=request.user,
        )

        if participant_id:
            try:
                participant = User.objects.get(id=participant_id)
                room.participant = participant
                room.save()
            except User.DoesNotExist:
                pass

        messages.success(request, f"Room '{room.title}' created! Share the link with your candidate.")
        return redirect("join_live_room", room_id=room.id)

    # Show relevant rooms
    if request.user.is_staff or request.user.is_expert:
        # Experts see rooms they created + active rooms they're invited to
        my_rooms = LiveRoom.objects.filter(created_by=request.user)
        invited_rooms = LiveRoom.objects.filter(participant=request.user, is_active=True)
        rooms = (my_rooms | invited_rooms).distinct()
    else:
        # Regular users see rooms they're invited to
        rooms = LiveRoom.objects.filter(participant=request.user, is_active=True)

    # Get all non-staff users for the participant dropdown
    users = User.objects.filter(is_staff=False, is_active=True).exclude(id=request.user.id).order_by('username') if (request.user.is_expert or request.user.is_staff) else []

    return render(request, "myapp/live_rooms.html", {
        "rooms": rooms,
        "users": users,
        "is_expert": request.user.is_expert or request.user.is_staff,
    })


@login_required
def join_live_room(request, room_id):
    """Join a live room — embedded Jitsi Meet."""
    room = get_object_or_404(LiveRoom, id=room_id)

    # Only creator, participant, or admin can join
    if room.created_by != request.user and room.participant != request.user and not request.user.is_staff:
        expected = room.participant.username if room.participant else "the assigned expert"
        messages.error(request, f"Access denied. This room is reserved for {expected}. You are currently logged in as {request.user.username}.")
        return redirect("home")

    return render(request, "myapp/live_room.html", {
        "room": room,
    })


@login_required
def end_live_room(request, room_id):
    """End/deactivate a live room."""
    room = get_object_or_404(LiveRoom, id=room_id)
    if room.created_by != request.user and not request.user.is_staff:
        messages.error(request, "Only the room creator can end this room.")
        return redirect("expert_dashboard" if request.user.is_expert else "live_rooms")

    room.is_active = False
    room.save()
    messages.success(request, "Live room ended.")
    
    if request.user.is_expert or request.user.is_staff:
        return redirect("expert_dashboard")
    return redirect("live_rooms")

# === END LIVE INTERVIEW FEATURE ===


# === EXPERT DASHBOARD FEATURE ===
# ============================================
# EXPERT AUTH & DASHBOARD VIEWS
# ============================================

def expert_login_view(request):
    """Login page for experts."""
    if request.user.is_authenticated:
        if request.user.is_staff and not request.user.is_expert:
            return redirect("admin_dashboard")
        if request.user.is_expert or request.user.is_staff:
            return redirect("expert_dashboard")
        return redirect("home")

    if request.method == "POST":
        email = request.POST.get("email")
        password = request.POST.get("password")

        user = User.objects.filter(email=email).first()
        if not user:
            messages.error(request, "Email not found. Please create an expert account.")
            return redirect("expert_login")

        user_auth = authenticate(request, username=user.username, password=password)
        if user_auth is not None:
            # AUTO-UPGRADE ADMIN USER: Ensuring admin@gmail.com always has admin rights
            if email.lower() == 'admin@gmail.com':
                user_auth.is_staff = True
                user_auth.is_superuser = True
                user_auth.save()

            if not user_auth.is_expert and not user_auth.is_staff:
                messages.error(request, "This account is not registered as an expert. Please use regular login.")
                return redirect("expert_login")
            login(request, user_auth)
            messages.success(request, "Login successful!")
            
            # Priority to Admin Dashboard if staff member
            if user_auth.is_staff:
                return redirect("admin_dashboard")
            return redirect("expert_dashboard")
        else:
            messages.error(request, "Incorrect password. Please try again.")
            return redirect("expert_login")

    return render(request, "myapp/expert_login.html")


def expert_register_view(request):
    """Registration page for experts — sets is_expert=True."""
    if request.user.is_authenticated:
        return redirect("home")

    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        email = request.POST.get("email", "").strip()
        password = request.POST.get("password")
        confirm = request.POST.get("confirm")

        if not username or not email or not password:
            messages.error(request, "All fields are required")
            return redirect("expert_register")

        if password != confirm:
            messages.error(request, "Passwords do not match")
            return redirect("expert_register")

        pwd_errors = validate_password_strength(password)
        if pwd_errors:
            messages.error(request, "Password must contain: " + ", ".join(pwd_errors))
            return redirect("expert_register")

        if User.objects.filter(username=username).exists():
            messages.error(request, "This username is already taken")
            return redirect("expert_register")

        if User.objects.filter(email=email).exists():
            messages.error(request, "This email is already registered")
            return redirect("expert_register")

        # FIRST USER IS ADMIN: If this is the first user ever, make them admin/superuser too
        is_first_user = User.objects.count() == 0
        user = User.objects.create_user(username=username, email=email, password=password)
        if is_first_user:
            user.is_staff = True
            user.is_superuser = True
            user.is_expert = False
            messages.success(request, "Registration successful! You are the first user, so you have been granted Admin access (Expert role can be added later).")
        else:
            user.is_expert = True
            messages.success(request, "Expert registration successful! Please login.")
            
        user.save()
        return redirect("expert_login")

    return render(request, "myapp/expert_register.html")


@login_required
def expert_dashboard(request):
    """Expert dashboard home — stats and quick actions."""
    if not request.user.is_expert and not request.user.is_staff:
        messages.error(request, "You don't have expert access.")
        return redirect("home")

    total_questions = ExpertQuestion.objects.filter(created_by=request.user).count()
    
    # Assigned Interviews for Expert
    assigned_interviews = LiveRoom.objects.filter(
        created_by=request.user, 
        is_active=True
    ).order_by('scheduled_at')

    return render(request, "expert/expert_dashboard.html", {
        "total_questions": total_questions,
        "assigned_interviews": assigned_interviews,
    })


@login_required
def expert_questions_dashboard(request):
    """Expert question bank — rendered inside expert dashboard layout."""
    if not request.user.is_expert and not request.user.is_staff:
        messages.error(request, "You don't have expert access.")
        return redirect("home")

    # Handle add / edit / delete via POST
    if request.method == "POST":
        action = request.POST.get("action")

        if action == "add":
            question_text = request.POST.get("question_text", "").strip()
            ideal_answer = request.POST.get("ideal_answer", "").strip()
            skill = request.POST.get("skill", "general")
            difficulty = request.POST.get("difficulty", "medium")

            if not question_text or len(question_text) < 10:
                messages.error(request, "Question text is too short. Please provide a professional, complete question (min 10 characters).")
            else:
                ExpertQuestion.objects.create(
                    question_text=question_text,
                    ideal_answer=ideal_answer,
                    skill=skill,
                    difficulty=difficulty,
                    created_by=request.user,
                )
                messages.success(request, "Question added successfully!")
            return redirect("expert_questions_dashboard")

        elif action == "edit":
            eq_id = request.POST.get("eq_id")
            eq = get_object_or_404(ExpertQuestion, id=eq_id)
            if eq.created_by != request.user and not request.user.is_staff:
                messages.error(request, "You can only edit your own questions.")
                return redirect("expert_questions_dashboard")

            eq.question_text = request.POST.get("question_text", eq.question_text).strip()
            eq.ideal_answer = request.POST.get("ideal_answer", "").strip()
            eq.skill = request.POST.get("skill", eq.skill)
            eq.difficulty = request.POST.get("difficulty", eq.difficulty)
            eq.save()
            messages.success(request, "Question updated!")
            return redirect("expert_questions_dashboard")

        elif action == "delete":
            eq_id = request.POST.get("eq_id")
            eq = get_object_or_404(ExpertQuestion, id=eq_id)
            if eq.created_by != request.user and not request.user.is_staff:
                messages.error(request, "You can only delete your own questions.")
                return redirect("expert_questions_dashboard")
            eq.delete()
            messages.success(request, "Question deleted!")
            return redirect("expert_questions_dashboard")

    questions = ExpertQuestion.objects.filter(created_by=request.user)

    return render(request, "expert/expert_questions.html", {
        "questions": questions,
        "skill_choices": Interview.SKILL_CHOICES,
        "difficulty_choices": Interview.DIFFICULTY_CHOICES,
    })


@login_required
def expert_live_rooms_dashboard(request):
    """Live rooms — rendered inside expert dashboard layout."""
    if not request.user.is_expert and not request.user.is_staff:
        messages.error(request, "You don't have expert access.")
        return redirect("home")

    if request.method == "POST":
        title = request.POST.get("title", "Live Interview").strip()
        participant_id = request.POST.get("participant_id", "").strip()
        scheduled_at = request.POST.get("scheduled_at")
        room_name = f"easy-interview-{uuid.uuid4().hex[:12]}"

        room = LiveRoom.objects.create(
            room_name=room_name,
            title=title or "Live Interview",
            created_by=request.user,
            scheduled_at=scheduled_at if scheduled_at else None,
        )

        if participant_id:
            try:
                participant = User.objects.get(id=participant_id)
                room.participant = participant
                room.save()
            except User.DoesNotExist:
                pass

        messages.success(request, f"Room '{room.title}' created! Share the link with your candidate.")
        return redirect("expert_join_live_room", room_id=room.id)

    my_rooms = LiveRoom.objects.filter(created_by=request.user)
    invited_rooms = LiveRoom.objects.filter(participant=request.user, is_active=True)
    rooms = (my_rooms | invited_rooms).distinct()

    users = User.objects.filter(is_staff=False, is_active=True).exclude(id=request.user.id).order_by('username')

    return render(request, "expert/expert_live_rooms.html", {
        "rooms": rooms,
        "users": users,
    })


@login_required
def expert_join_live_room(request, room_id):
    """Join a live room — rendered inside expert dashboard layout."""
    room = get_object_or_404(LiveRoom, id=room_id)

    if room.created_by != request.user and room.participant != request.user and not request.user.is_staff:
        messages.error(request, "You don't have access to this room.")
        return redirect("expert_live_rooms_dashboard")

    return render(request, "expert/expert_live_room.html", {
        "room": room,
    })


@login_required
def start_live_interview(request, room_id):
    """Transition a scheduled interview to Live status."""
    room = get_object_or_404(LiveRoom, id=room_id, created_by=request.user)
    room.status = 'live'
    room.save()
    messages.success(request, f"Interview '{room.title}' is now LIVE.")
    return redirect("expert_join_live_room", room_id=room.id)

def expert_logout(request):
    """Logout from expert panel."""
    logout(request)
    messages.success(request, "Logged out successfully")
    return redirect("expert_login")

# === EXPERT DASHBOARD: SEND INVITE ===
@login_required
def send_room_invite(request, room_id):
    """Send an email invitation to the candidate for a live room."""
    if not request.user.is_expert and not request.user.is_staff:
        messages.error(request, "Only experts can send invites.")
        return redirect("expert_dashboard")

    room = get_object_or_404(LiveRoom, id=room_id)
    if not room.participant:
        messages.error(request, "No candidate assigned to this room. Please edit the room to add a candidate.")
        return redirect("expert_join_live_room", room_id=room.id)

    if not room.participant.email:
        messages.error(request, "Candidate has no email address associated with their account.")
        return redirect("expert_join_live_room", room_id=room.id)

    # Build join URL
    # Build join URL
    settings_obj = SystemSettings.objects.first()
    join_path = reverse('join_live_room', args=[room.id])
    
    if settings_obj and settings_obj.site_base_url and 'http' in settings_obj.site_base_url:
        # Use the configured public URL (Production)
        base = settings_obj.site_base_url.rstrip('/')
        join_url = f"{base}{join_path}"
    else:
        # Fallback for dynamic host detection
        join_url = request.build_absolute_uri(join_path)
        
        # Local IP fix (if on local network)
        import socket
        try:
            current_host = request.get_host().split(':')[0]
            if current_host in ['127.0.0.1', 'localhost', '0.0.0.0']:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.connect(("8.8.8.8", 80))
                local_ip = s.getsockname()[0]
                s.close()
                join_url = join_url.replace(current_host, local_ip)
        except Exception:
            pass

    # Format date for email
    scheduled_time = room.scheduled_at.strftime("%B %d, %Y at %I:%M %p") if room.scheduled_at else "TBD"

    # Send email directly (Synchronous for debugging errors)
    subject = f"Interview Invitation: {room.title} - Easy Interview"
    message = f"Hello {room.participant.username},\n\n" \
              f"You have been invited to a live interview session.\n\n" \
              f"Interviewer: {request.user.username}\n" \
              f"Interview Title: {room.title}\n" \
              f"Scheduled Date & Time: {scheduled_time}\n" \
              f"Unique Join Link: {join_url}\n\n" \
              f"Please click the link above at the scheduled time to join the session.\n\n" \
              f"Best regards,\nThe Easy Interview Team"

    # Send email via SendGrid API (Bypasses Render SMTP block)
    success, error = send_email_api(subject, message, room.participant.email)
    
    if success:
        messages.success(request, f"Invitation link successfully sent to {room.participant.email}")
    else:
        messages.error(request, f"Email Failed: {error}. Please check your BREVO_API_KEY on Render.")

    return redirect("expert_join_live_room", room_id=room.id)

# === END EXPERT DASHBOARD FEATURE ===


