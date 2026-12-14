from uuid import uuid4
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.core.cache import cache
from django.urls import reverse
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken
from .models import DoctorReview


class DoctorReviewFlow(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.admin = get_user_model().objects.create_superuser(username='ops-test')
        self.owner = get_user_model().objects.create_user(username='qa-owner')
        self.client.force_login(self.admin)
        self.url = reverse('admin:core_doctorreview_changelist')

    def test_check(self):
        url = reverse('admin:core_doctorreview_check')
        c = Client(enforce_csrf_checks=True)
        c.force_login(self.admin)
        self.assertEqual(c.get(url).status_code, 405)
        self.assertEqual(c.post(url).status_code, 403)
        self.assertContains(c.get(self.url),'연동 점검 실행')
        r=c.post(url,{'csrfmiddlewaretoken':c.cookies['csrftoken'].value},follow=True)
        self.assertContains(r,'연동 점검 통과')
        self.assertFalse(DoctorReview.objects.exists())
        self.owner.is_staff=True
        self.owner.save()
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(url).status_code,403)

    def test_member_api_to_admin(self):
        api=APIClient()
        api.credentials(HTTP_AUTHORIZATION='Bearer '+str(AccessToken.for_user(self.owner)))
        for q,action in [('배터리','report'),('경고등','solved')]:
            r=api.post('/api/v2/mini-assistant/turn/',dict(question=q,request_id=str(uuid4())),format='json')
            data=dict(token=r.json()['note_token'],action=action)
            for _ in range(2):
                self.assertEqual(api.post('/api/v2/mini-assistant/notes/',data,format='json').status_code,200)
        self.assertEqual(DoctorReview.objects.count(),2)
        self.assertContains(self.client.get('/admin/'),'미니박사')
        self.assertContains(self.client.get(self.url+'?queue=open'),'배터리')
        solved=self.client.get(self.url+'?queue=solved')
        self.assertContains(solved,'질문 비공유')
        self.assertNotContains(solved,'배터리')
        self.assertNotContains(solved,'경고등')
        item=DoctorReview.objects.get(helpful=False)
        edit=reverse('admin:core_doctorreview_change',args=[item.pk])
        self.assertContains(self.client.get(edit),'배터리')
        self.client.post(edit,{'done':'on','memo':'검토 테스트','_save':'저장'})
        self.assertContains(self.client.get(self.url+'?queue=done'),'검토 테스트')
        self.assertNotContains(self.client.get(self.url+'?queue=open'),'배터리')
