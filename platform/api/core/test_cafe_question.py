from unittest.mock import patch
from uuid import uuid4
from io import BytesIO
from PIL import Image
from django.test import TestCase, override_settings
from django.core.cache import cache
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient
from .models import CafeQuestion, NaverIdentity
from .doctor_notes import ticket
from .cafe_question import URL
import requests

@override_settings(NAVER_CLIENT_ID='test', NAVER_CLIENT_SECRET='test', NAVER_REDIRECT_URI='https://example.org/callback/')
class CafeTest(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user=get_user_model().objects.create_user(username='cafe-test')
        NaverIdentity.objects.create(user=self.user,subject='sample')
        self.api=APIClient()
        self.api.force_authenticate(self.user)
        self.new_ticket()
        m=patch('core.cafe_question.requests.post')
        self.http=m.start()
        self.addCleanup(m.stop)
        self.http.return_value.status_code=200
        self.http.return_value.json.return_value={'message':{'status':'200','result':{'articleId':32}}}

    def new_ticket(self):
        self.ticket=ticket(self.user,None,'와이퍼',{'kind':'guide','answer':'test'})['note_token']

    def post(self,action,**extra):
        return self.api.post('/api/v2/mini-assistant/cafe/',dict(action=action,ticket=self.ticket,**extra),format='multipart')

    def authenticate(self,subject='sample'):
        state=self.post('start').json()['state']
        with patch('core.cafe_question.issue_grant',return_value={'access_token':'test-access','refresh_token':'test-refresh','expires_in':'3600'}),patch('core.cafe_question.get_profile',return_value={'id':subject}):
            self.api.get('/api/auth/naver/callback/',{'code':'test','state':state})
        return state

    def publish(self,state,**kwargs):
        return self.post('publish',state=state,title='와이퍼 질문',body='소음 <확인> 부탁드립니다.',**kwargs)

    def test_publish(self):
        state=self.authenticate()
        self.assertEqual(self.post('status',state=state).json()['status'],'ready')
        self.assertEqual(self.publish(state).status_code,400)
        self.http.assert_not_called()
        self.assertEqual(self.publish(state,confirm=True).json()['article'],'32')
        self.assertEqual(self.publish(state,confirm=True).json()['status'],'posted')
        self.new_ticket()
        self.assertEqual(self.publish(self.authenticate(),confirm=True).json()['status'],'posted')
        self.http.assert_called_once()
        self.assertEqual(self.http.call_args.args[0],URL)
        from urllib.parse import unquote
        fields=self.http.call_args.kwargs['data']
        self.assertIn('&lt;',unquote(fields['content']))
        self.assertEqual(unquote(fields['subject']),'와이퍼 질문')
        encoded=requests.Request('POST', URL, data=fields).prepare().body
        self.assertIn('%25EC',encoded)
        self.assertEqual(CafeQuestion.objects.get(status='posted').sealed,'')

    def test_reject(self):
        state=self.authenticate('other')
        self.assertEqual(self.publish(state,confirm=True).json()['status'],'failed')
        state=self.authenticate()
        for text in ['번호 12가3456','전화 010-1234-5678','메일 example@test.co.kr']:
            self.assertEqual(self.post('publish',state=state,title='질문입니다',body=text,confirm=True).status_code,400)
        self.api.force_authenticate(get_user_model().objects.create_user(username='second'))
        self.assertEqual(self.publish(state,confirm=True).status_code,403)
        self.http.assert_not_called()

    def test_unknown_and_photo(self):
        state=self.authenticate()
        self.http.side_effect=requests.Timeout()
        buf=BytesIO()
        Image.new('RGB',(50,50)).save(buf,'JPEG',exif=b'Exif\0\0')
        photo=SimpleUploadedFile('original.jpg',buf.getvalue())
        self.assertEqual(self.publish(state,photo=photo,confirm=True).json()['status'],'unknown')
        self.assertNotIn(b'Exif',self.http.call_args.kwargs['files']['image'][1])
        self.assertEqual(self.publish(state,confirm=True).json()['status'],'unknown')
        self.http.assert_called_once()

    def test_rejection_is_not_login_failure(self):
        state=self.authenticate()
        self.http.return_value.status_code=403
        self.http.return_value.json.return_value={'errorCode':'028','errorMessage':'sensitive'}
        result=self.publish(state,confirm=True).json()
        self.assertIn('403/028',result['detail'])
        self.assertNotIn('sensitive',str(result))
        self.assertEqual(CafeQuestion.objects.get().error_code,'403/028')
        self.assertEqual(self.publish(state,confirm=True).json()['status'],'failed')
        self.http.assert_called_once()
