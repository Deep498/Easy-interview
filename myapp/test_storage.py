"""Run with manage.py test myapp.test_storage --settings=myproject.test_settings."""
from io import BytesIO
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from botocore.exceptions import ClientError
from botocore.response import StreamingBody
from django.core.files.storage import default_storage, storages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from docx import Document
from PyPDF2 import PdfWriter
from PyPDF2.generic import DecodedStreamObject, DictionaryObject, NameObject
from whitenoise.storage import CompressedStaticFilesStorage

from myproject import settings as project
from .ai_utils import extract_resume_text
from .models import Interview, User


def sample_pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=300)
    page = writer.pages[0]
    font = DictionaryObject({
        NameObject('/Type'): NameObject('/Font'),
        NameObject('/Subtype'): NameObject('/Type1'),
        NameObject('/BaseFont'): NameObject('/Helvetica'),
    })
    page[NameObject('/Resources')] = DictionaryObject({
        NameObject('/Font'): DictionaryObject({NameObject('/F1'): font}),
    })
    contents = DecodedStreamObject()
    contents.set_data(b'BT /F1 12 Tf 30 200 Td (Python developer) Tj ET')
    page[NameObject('/Contents')] = writer._add_object(contents)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


class MediaTests(TestCase):
    def setUp(self):
        # Run the real Django S3 backend and signer, but never send AWS requests.
        config = project.STORAGES['default']
        options = dict(config['OPTIONS'], access_key='fake', secret_key='fake',
                       endpoint_url='https://objects.invalid', region_name='us-east-1',
                       bucket_name='test-media', security_token=None, session_profile=None)
        self.enterContext(self.settings(STORAGES={
            'default': {**config, 'OPTIONS': options},
            'staticfiles': project.STORAGES['staticfiles'],
        }))
        self.objects = {}
        self.enterContext(patch('botocore.client.BaseClient._make_api_call',
                                side_effect=self.storage_call))
        self.user = User.objects.create_user(username='candidate')
        self.client.force_login(self.user)

    def storage_call(self, operation, params):
        self.assertEqual(params['Bucket'], 'test-media')
        key = params['Key']
        if operation == 'PutObject':
            self.assertNotIn('ACL', params)
            self.assertNotIn(key, self.objects)
            self.objects[key] = params['Body'].read()
            return {}
        if operation not in ('HeadObject', 'GetObject'):
            self.fail(f'Unexpected S3 operation: {operation}')
        if key not in self.objects:
            raise ClientError({'Error': {'Code': '404'},
                               'ResponseMetadata': {'HTTPStatusCode': 404}}, operation)
        data = self.objects[key]
        response = {'ContentLength': len(data)}
        if operation == 'GetObject':
            response['Body'] = StreamingBody(BytesIO(data), len(data))
        return response

    def test_signed_media_and_local_static(self):
        self.assertIsInstance(storages['staticfiles'], CompressedStaticFilesStorage)
        self.assertEqual(storages['staticfiles'].url('css/style.css'), '/static/css/style.css')
        self.assertFalse(default_storage.file_overwrite)
        self.assertIsNone(default_storage.default_acl)
        with self.assertRaises(NotImplementedError):
            default_storage.path('resumes/old.pdf')
        url = urlsplit(default_storage.url('profile_photos/old photo.jpg'))
        self.assertEqual(url.netloc, 'objects.invalid')
        self.assertEqual(url.path, '/test-media/profile_photos/old%20photo.jpg')
        query = parse_qs(url.query)
        self.assertEqual(query['X-Amz-Algorithm'], ['AWS4-HMAC-SHA256'])
        self.assertEqual(query['X-Amz-Expires'], ['300'])
        self.assertIn('X-Amz-Signature', query)

    @patch('myapp.views.extract_skills_from_resume', return_value=['python'])
    @patch('myapp.views.generate_questions', return_value=[{'question': 'Explain Python.'}])
    def test_upload_configure_start_and_retry(self, generate, skills):
        self.objects['resumes/cv.PDF'] = b'original'
        pdf = sample_pdf()
        response = self.client.post(reverse('resume'), {
            'resume': SimpleUploadedFile('cv.PDF', pdf, 'application/pdf'),
        })
        self.assertRedirects(response, reverse('configure_interview'), fetch_redirect_response=False)
        key = 'resumes/' + self.client.session['temp_resume_filename']
        self.assertEqual(self.objects['resumes/cv.PDF'], b'original')
        self.assertEqual(self.objects[key], pdf)
        self.assertFalse(Interview.objects.exists())
        response = self.client.get(reverse('configure_interview'))
        self.assertEqual(response.context['detected_skills'], ['python'])
        skills.assert_called_once_with('Python developer')
        self.client.post(reverse('configure_interview'), {
            'interview_type': 'technical', 'skills': ['python'],
        })
        self.assertNotIn('temp_resume_filename', self.client.session)
        interview = Interview.objects.get(user=self.user)
        self.assertEqual(interview.resume.name, key)
        self.client.get(reverse('start_interview'))
        self.client.get(reverse('retry_interview_from', args=[interview.pk]))
        self.assertEqual([call.args[0] for call in generate.call_args_list],
                         ['Python developer', 'Python developer'])
        self.assertEqual(Interview.objects.filter(user=self.user, resume=key).count(), 2)
        self.assertEqual(len(self.objects), 2)

    @patch('myapp.views.extract_skills_from_resume', return_value=['django'])
    def test_existing_docx_is_reused_without_upload(self, skills):
        document = Document()
        document.add_paragraph('Django developer')
        buffer = BytesIO()
        document.save(buffer)
        key = 'resumes/existing.DOCX'
        self.objects[key] = buffer.getvalue()
        Interview.objects.create(user=self.user, resume=key, interview_type='hr')
        self.client.get(reverse('configure_interview'))
        skills.assert_called_once_with('Django developer')
        self.client.post(reverse('configure_interview'), {'interview_type': 'hr'})
        self.assertEqual(Interview.objects.filter(resume=key).count(), 2)
        self.assertEqual(list(self.objects), [key])

    def test_owner_only_view_and_staff_download(self):
        key = 'resumes/private.pdf'
        self.objects[key] = sample_pdf()
        interview = Interview.objects.create(user=self.user, resume=key, interview_type='hr')
        admin_url = reverse('admin_view_resume', args=[interview.pk])
        viewer = reverse('view_resume')
        response = self.client.get(viewer)
        url = urlsplit(response.context['resume_url'])
        self.assertEqual(url.path, '/test-media/' + key)
        self.assertIn('X-Amz-Signature', parse_qs(url.query))
        self.assertNotIn('?v=', url.query)
        self.assertIn('no-store', response['Cache-Control'])
        other = User.objects.create_user(username='other')
        self.client.force_login(other)
        self.assertRedirects(self.client.get(viewer), reverse('resume'), fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse('retry_interview_from', args=[interview.pk])).status_code, 404)
        self.assertRedirects(self.client.get(admin_url), reverse('home'), fetch_redirect_response=False)
        self.client.logout()
        for path in (viewer, admin_url):
            self.assertTrue(self.client.get(path).url.startswith('/login/'))
        self.assertEqual(self.client.get('/media/' + key).status_code, 404)
        other.is_staff = True
        other.save()
        self.client.force_login(other)
        response = self.client.get(admin_url)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(b''.join(response.streaming_content), self.objects[key])

    def test_missing_resume(self):
        interview = Interview.objects.create(user=self.user, resume='resumes/missing.pdf',
                                             interview_type='hr')
        response = self.client.get(reverse('configure_interview'))
        self.assertEqual(response.context['detected_skills'], [])
        self.user.is_staff = True
        self.user.save()
        response = self.client.get(reverse('admin_view_resume', args=[interview.pk]))
        self.assertRedirects(response, reverse('admin_reports'), fetch_redirect_response=False)

    def test_existing_and_new_profile_photo(self):
        key = 'profile_photos/avatar.png'
        self.objects[key] = b'original'
        self.user.profile_photo = key
        self.user.save()
        response = self.client.get(reverse('profile'))
        self.assertContains(response, '/test-media/' + key + '?X-Amz-')
        self.client.post(reverse('update_profile'), {
            'profile_photo': SimpleUploadedFile('avatar.png', b'new photo', 'image/png'),
        })
        self.user.refresh_from_db()
        self.assertTrue(self.user.profile_photo.name.startswith('profile_photos/'))
        self.assertEqual(self.objects[self.user.profile_photo.name], b'new photo')
        self.assertEqual(self.objects[key], b'original')

    def test_unreadable_document_fallback(self):
        for extension in ('pdf', 'docx'):
            with SimpleUploadedFile('bad.' + extension, b'invalid') as stream:
                self.assertEqual(extract_resume_text(stream), 'Resume uploaded (could not extract text)')
                self.assertFalse(stream.closed)
