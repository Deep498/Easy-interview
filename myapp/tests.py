import json
import os
import tempfile
from unittest.mock import MagicMock, patch

import requests
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from myapp.ai_utils import (
    analyze_resume,
    extract_resume_text,
    match_skill_choices,
)
from myapp.models import Interview, Question, Answer

User = get_user_model()


def _build_minimal_pdf_bytes(text_lines):
    """Build a valid single-page PDF containing extractable text for PyPDF2."""
    escaped = []
    for line in text_lines:
        safe = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        escaped.append(f"({safe}) Tj T*")
    stream_body = "BT /F1 12 Tf 50 750 Td 16 TL " + " ".join(escaped) + " ET"
    stream_bytes = stream_body.encode("latin-1")

    objects = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream_bytes)} >> stream\n".encode("latin-1") + stream_bytes + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]

    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(pdf))
        pdf.extend(obj)

    xref_pos = len(pdf)
    pdf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets[1:]:
        pdf.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    pdf.extend(
        f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin-1")
    )
    return bytes(pdf)


class AiUtilsTests(TestCase):
    def test_extract_resume_text_from_pdf(self):
        pdf_bytes = _build_minimal_pdf_bytes([
            "John Doe - Software Engineer",
            "Skills: Python, Django, React, PostgreSQL, Docker",
            "Education: B.Tech in Computer Science",
            "Experience: 3 years Backend Developer",
        ])
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(pdf_bytes)
            tmp_path = tmp.name
        try:
            text = extract_resume_text(tmp_path)
            self.assertIn("Python", text)
            self.assertIn("Django", text)
            self.assertIn("B.Tech", text)
        finally:
            os.remove(tmp_path)

    def test_match_skill_choices_case_insensitive_and_aliases(self):
        matched = match_skill_choices(
            ["python", "React.js", "HTML", "NodeJS", "PostgreSQL"],
            Interview.SKILL_CHOICES,
        )
        self.assertEqual(matched, {"python", "react", "html_css", "nodejs", "sql"})

    @override_settings(GEMINI_API_KEY="test-key", GEMINI_MODEL="gemini-3.5-flash-lite")
    @patch("myapp.ai_utils._http_session.post")
    def test_analyze_resume_fallback_on_404_and_structured_parse(self, mock_post):
        resp_404 = MagicMock(status_code=404)
        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {
            "candidates": [{
                "content": {
                    "parts": [{
                        "text": json.dumps({
                            "skills": ["Python", "Problem Solving"],
                            "technologies": ["Django", "PostgreSQL", "Docker"],
                            "education": ["B.Tech Computer Science"],
                            "experience": ["Backend Developer (2 years)"],
                            "summary": "Backend engineer experienced in Python and Django.",
                        })
                    }]
                }
            }]
        }
        mock_post.side_effect = [resp_404, resp_200]

        analysis = analyze_resume("Python Django PostgreSQL Docker B.Tech Computer Science Backend Developer")
        self.assertTrue(analysis["ai_used"])
        self.assertEqual(analysis["status"], "ok")
        self.assertIn("Python", analysis["skills"])
        self.assertIn("Django", analysis["technologies"])
        self.assertIn("B.Tech Computer Science", analysis["education"])
        self.assertIn("Backend Developer (2 years)", analysis["experience"])
        self.assertEqual(mock_post.call_count, 2)
        # Verify API key is sent in header, not URL query string
        for call in mock_post.call_args_list:
            self.assertNotIn("key=", call.args[0])
            self.assertEqual(call.kwargs["headers"]["x-goog-api-key"], "test-key")

    @override_settings(GEMINI_API_KEY="test-key", GEMINI_MODEL="gemini-3.5-flash-lite")
    @patch("myapp.ai_utils.time.sleep", return_value=None)
    @patch("myapp.ai_utils._http_session.post")
    def test_analyze_resume_graceful_fallback_on_timeout_and_503(self, mock_post, _mock_sleep):
        resp_503 = MagicMock(status_code=503)
        mock_post.side_effect = [
            resp_503,
            resp_503,
            requests.exceptions.ReadTimeout("timed out"),
            requests.exceptions.ReadTimeout("timed out"),
        ]
        analysis = analyze_resume(
            "Skills: Python, Django, React, SQL\nEducation: B.Tech Computer Science\nExperience: Software Engineer 2 years"
        )
        self.assertFalse(analysis["ai_used"])
        self.assertTrue(analysis["error_message"])
        self.assertIn("Python", analysis["skills"])
        self.assertIn("Django", analysis["skills"])
        self.assertTrue(analysis["education"])
        self.assertTrue(analysis["experience"])


class ResumeAndInterviewWorkflowTests(TestCase):
    def setUp(self):
        self.tmp_media = tempfile.TemporaryDirectory()
        self.override = override_settings(MEDIA_ROOT=self.tmp_media.name)
        self.override.enable()
        self.user = User.objects.create_user(
            username="candidate1",
            email="candidate1@example.com",
            password="Password@123",
        )
        self.client.force_login(self.user)

    def tearDown(self):
        self.override.disable()
        self.tmp_media.cleanup()

    @override_settings(GEMINI_API_KEY="")
    def test_updated_resume_replaces_old_across_views_refresh_and_relogin(self):
        pdf_v1 = _build_minimal_pdf_bytes([
            "Candidate Resume Version 1",
            "Skills: Java, SQL",
        ])
        pdf_v2 = _build_minimal_pdf_bytes([
            "Candidate Resume Version 2",
            "Skills: Python, Django, React, Docker",
            "Education: M.Tech AI",
            "Experience: Senior Python Developer",
        ])

        # 1. Upload v1 resume (using same filename 'resume.pdf')
        upload_v1 = SimpleUploadedFile("resume.pdf", pdf_v1, content_type="application/pdf")
        res1 = self.client.post(reverse("resume"), {"resume": upload_v1})
        self.assertEqual(res1.status_code, 302)

        # Configure interview using v1
        cfg_page1 = self.client.get(reverse("configure_interview"))
        self.assertEqual(cfg_page1.status_code, 200)
        self.assertIn("Java", cfg_page1.context["detected_skills"])
        self.assertTrue(cfg_page1.context["ai_error_message"])  # Friendly fallback notice

        token1 = cfg_page1.context["config_submit_token"]
        save1 = self.client.post(reverse("configure_interview"), {
            "config_submit_token": token1,
            "interview_type": "technical",
            "skills": ["java", "sql"],
            "difficulty_level": "medium",
        })
        self.assertEqual(save1.status_code, 302)
        self.assertEqual(Interview.objects.filter(user=self.user).count(), 1)

        # Duplicate POST with same token must NOT create duplicate Interview
        save1_dup = self.client.post(reverse("configure_interview"), {
            "config_submit_token": token1,
            "interview_type": "technical",
            "skills": ["java", "sql"],
            "difficulty_level": "medium",
        })
        self.assertEqual(save1_dup.status_code, 302)
        self.assertEqual(Interview.objects.filter(user=self.user).count(), 1)

        # Verify v1 is served on View Resume
        file_resp1 = self.client.get(reverse("serve_latest_resume"))
        self.assertEqual(file_resp1.status_code, 200)
        body1 = b"".join(file_resp1.streaming_content)
        file_resp1.close()
        self.assertEqual(body1, pdf_v1)

        # 2. Upload updated v2 resume WITH THE SAME FILENAME 'resume.pdf'
        upload_v2 = SimpleUploadedFile("resume.pdf", pdf_v2, content_type="application/pdf")
        res2 = self.client.post(reverse("resume"), {"resume": upload_v2})
        self.assertEqual(res2.status_code, 302)

        # View Resume must immediately serve v2 with no-cache headers
        view_page = self.client.get(reverse("view_resume"))
        self.assertEqual(view_page.status_code, 200)
        self.assertIn(reverse("serve_latest_resume"), view_page.context["resume_url"])

        file_resp2 = self.client.get(reverse("serve_latest_resume"))
        self.assertEqual(file_resp2.status_code, 200)
        self.assertIn("no-store", file_resp2["Cache-Control"])
        body2 = b"".join(file_resp2.streaming_content)
        file_resp2.close()
        self.assertEqual(body2, pdf_v2)

        # Configure Interview must detect skills from v2, NOT v1
        cfg_page2 = self.client.get(reverse("configure_interview"))
        self.assertEqual(cfg_page2.status_code, 200)
        self.assertIn("Python", cfg_page2.context["detected_skills"])
        self.assertIn("Django", cfg_page2.context["detected_skills"])
        self.assertNotIn("Java", cfg_page2.context["detected_skills"])

        # Logout and login again — v2 must STILL be accessible on View Resume
        self.client.logout()
        self.client.force_login(self.user)
        file_resp3 = self.client.get(reverse("serve_latest_resume"))
        self.assertEqual(file_resp3.status_code, 200)
        body3 = b"".join(file_resp3.streaming_content)
        file_resp3.close()
        self.assertEqual(body3, pdf_v2)

    @override_settings(GEMINI_API_KEY="test-key", GEMINI_MODEL="gemini-3.5-flash-lite")
    @patch("myapp.ai_utils._http_session.post")
    def test_configure_interview_caches_ai_calls_across_refreshes(self, mock_post):
        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {
            "candidates": [{
                "content": {
                    "parts": [{
                        "text": json.dumps({
                            "skills": ["Python", "SQL"],
                            "technologies": ["Django"],
                            "education": ["B.Tech"],
                            "experience": ["Intern"],
                            "summary": "Developer",
                        })
                    }]
                }
            }]
        }
        mock_post.return_value = resp_200

        pdf_bytes = _build_minimal_pdf_bytes(["Python Django SQL B.Tech Intern"])
        upload = SimpleUploadedFile("my_cv.pdf", pdf_bytes, content_type="application/pdf")
        self.client.post(reverse("resume"), {"resume": upload})

        # First GET calls Gemini once
        r1 = self.client.get(reverse("configure_interview"))
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(mock_post.call_count, 1)

        # Second GET (refresh) reuses cached analysis — 0 extra Gemini calls
        r2 = self.client.get(reverse("configure_interview"))
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(mock_post.call_count, 1)

    @override_settings(GEMINI_API_KEY="")
    def test_start_and_submit_interview_end_to_end_and_view_queries(self):
        pdf_bytes = _build_minimal_pdf_bytes(["Python Django SQL Developer"])
        upload = SimpleUploadedFile("cv.pdf", pdf_bytes, content_type="application/pdf")
        self.client.post(reverse("resume"), {"resume": upload})

        cfg = self.client.get(reverse("configure_interview"))
        self.client.post(reverse("configure_interview"), {
            "config_submit_token": cfg.context["config_submit_token"],
            "interview_type": "technical",
            "skills": ["python", "django"],
            "difficulty_level": "medium",
        })

        start_res = self.client.get(reverse("start_interview"))
        self.assertEqual(start_res.status_code, 302)
        iv = Interview.objects.filter(user=self.user).order_by("-id").first()
        questions = Question.objects.filter(interview=iv)
        self.assertEqual(questions.count(), 10)

        post_data = {f"answer_{q.id}": f"Detailed explanation for question {q.order} covering Python and Django." for q in questions}
        sub_res = self.client.post(reverse("submit_interview", args=[iv.id]), post_data)
        self.assertEqual(sub_res.status_code, 302)
        iv.refresh_from_db()
        self.assertTrue(iv.is_completed)
        self.assertEqual(Answer.objects.filter(interview=iv).count(), 10)

        # Verify pages render quickly with 200
        for url_name in ["home", "history", "profile", "settings", "resume", "view_resume"]:
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 200)
