"""One explicit publication per signed Doctor reply. Never retain the post or image."""
import base64
import html
import io
import re
import secrets
from datetime import timedelta
from urllib.parse import quote, urlencode

import requests
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from PIL import Image, ImageOps
from rest_framework import permissions, serializers
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView
from .models import CafeQuestion, NaverIdentity, Vehicle
from .naver_auth import exchange_code, get_profile, digest, NaverUnavailable
from .assistant import private

URL = 'https://openapi.naver.com/v1/cafe/13071593/menu/81/articles'


def box(state):
    key = salted_hmac('doctor.cafe', state, algorithm='sha256').digest()
    return Fernet(base64.urlsafe_b64encode(key))


def cafe_callback(state, code):
    rows = CafeQuestion.objects.filter(state_hash=digest(state), status='auth', expires__gt=timezone.now())
    row = rows.first()
    ok = False
    if row and code:
        try:
            token = exchange_code(code, state)
            subject = get_profile(token).get('id')
            if subject and NaverIdentity.objects.filter(user_id=row.member_id, subject=subject).exists():
                ok = bool(rows.update(status='ready', sealed=box(state).encrypt(token.encode()).decode()))
        except NaverUnavailable:
            pass
    if not ok and row:
        rows.update(status='failed', sealed='')
    message = ('네이버 계정을 확인했습니다. 아직 게시되지 않았습니다. 앱으로 돌아가 등록을 눌러 주세요.'
               if ok else '인증이 취소되었거나 만료되었습니다. 앱과 같은 네이버 계정으로 다시 연결해 주세요.')
    return HttpResponse('<meta charset="utf-8"><meta name="viewport" content="width=device-width">'
                        '<title>미니박사</title><main style="padding:2rem;line-height:1.7"><h2>아이러브미니</h2>'
                        +message+'</main>',headers={'Cache-Control':'no-store','Referrer-Policy':'no-referrer'})


def clean_photo(file):
    if file.size > 4*1024*1024:
        raise ValueError
    with Image.open(file,formats=['JPEG','PNG','WEBP']) as image:
        if image.width*image.height > 12000000:
            raise ValueError
        image.thumbnail((1600,1600))
        photo = ImageOps.exif_transpose(image).convert('RGB')
        photo.info.clear()
        output = io.BytesIO()
        photo.save(output,'JPEG',quality=85)
        return output.getvalue()


def send(token, title, body, photo):
    fields = {'subject':title,'content':html.escape(body).replace('\n','<br>')}
    # Naver expects URL-encoded UTF-8 inside the form. The outer
    # application/x-www-form-urlencoded pass handles ASCII percent escapes.
    fields = {k:quote(v,safe='') for k,v in fields.items()}
    files = None
    if photo:
        files = {'image':('photo.jpg',photo,'image/jpeg')}
    try:
        response = requests.post(URL, data=fields, files=files,
                                 headers={'Authorization':'Bearer '+token},
                                 timeout=(4,12),allow_redirects=False)
        if 400 <= response.status_code < 500:
            return 'failed',''
        message = response.json().get('message',{})
        number = str(message.get('result',{}).get('articleId',''))
        if response.status_code==200 and str(message.get('status'))=='200' and re.fullmatch('[1-9][0-9]{0,22}',number):
            return 'posted',number
    except (requests.RequestException, ValueError, AttributeError, TypeError):
        pass
    return 'unknown',''


class CafeLimit(UserRateThrottle):
    scope='doctor_cafe'
    rate='20/min'


class CafeForm(serializers.Serializer):
    action=serializers.ChoiceField(choices=['start','publish','status'])
    ticket=serializers.CharField(max_length=32000)
    state=serializers.CharField(required=False,max_length=100)
    title=serializers.CharField(required=False,min_length=2,max_length=80)
    body=serializers.CharField(required=False,min_length=5,max_length=2500)
    confirm=serializers.BooleanField(default=False)


class CafeQuestionView(APIView):
    permission_classes=[permissions.IsAuthenticated]
    throttle_classes=[CafeLimit]

    def finalize_response(self,*args,**kwargs):
        res=super().finalize_response(*args,**kwargs)
        res['Cache-Control']='private, no-store'
        return res

    def post(self, request):
        form=CafeForm(data=request.data)
        form.is_valid(raise_exception=True)
        data=form.validated_data
        user=request.user
        try:
            key,car,_,_,kind=signing.loads(data['ticket'],salt=f'doctor.note.{user.pk}',max_age=86400)
        except signing.BadSignature:
            return Response({'detail':'질문이 만료되었습니다. 다시 질문해 주세요.'},status=403)
        if car and not Vehicle.objects.filter(pk=car,status='active',ownerships__user=user,ownerships__ended_at=None).exists():
            return Response({'detail':'차량을 다시 선택해 주세요.'},status=403)
        if not NaverIdentity.objects.filter(user=user).exists():
            return Response({'detail':'네이버로 로그인한 회원만 등록할 수 있어요.'},status=403)
        action=data['action']
        now=timezone.now()
        photo=None
        if action=='publish':
            title=data.get('title','')
            body=data.get('body','')
            if not data['confirm'] or not title or not body or '\n' in title or '\r' in title:
                return Response({'detail':'제목과 본문을 확인해 주세요.'},status=400)
            if any(private(v) or private(re.sub(r'[\s.·–-]+','',v)) for v in (title,body)):
                return Response({'detail':'번호판, 연락처, 차대번호, 링크 등은 제외해 주세요.'},status=400)
            if 'photo' in request.FILES:
                try:
                    photo=clean_photo(request.FILES['photo'])
                except (ValueError,OSError,Image.DecompressionBombError,SyntaxError):
                    return Response({'detail':'4MB 이하 JPG, PNG, WebP 사진을 선택해 주세요.'},status=400)
        with transaction.atomic():
            get_user_model().objects.select_for_update().get(pk=user.pk)
            rows=CafeQuestion.objects.filter(member=user)
            rows.filter(expires__lte=now,status__in=['ready','auth']).update(status='failed',sealed='',state_hash=None)
            row=rows.select_for_update().filter(pk=key).first()
            if row and row.status in ('posted','sending','unknown'):
                return Response({'status':row.status,'article':row.article})
            if action=='start':
                if not all([settings.NAVER_CLIENT_ID,settings.NAVER_CLIENT_SECRET,settings.NAVER_REDIRECT_URI]):
                    return Response({'detail':'네이버 앱 설정이 필요합니다.'},status=503)
                state='mdc_'+secrets.token_urlsafe(32)
                CafeQuestion.objects.update_or_create(pk=key,member=user,defaults={
                    'state_hash':digest(state),'sealed':'','status':'auth','expires':now+timedelta(minutes=10)})
                query=urlencode(dict(response_type='code',client_id=settings.NAVER_CLIENT_ID,
                                     redirect_uri=settings.NAVER_REDIRECT_URI,state=state))
                return Response({'status':'auth','state':state,'url':'https://nid.naver.com/oauth2.0/authorize?'+query})
            state=data.get('state','')
            if not row or not state or row.state_hash!=digest(state) or row.expires<=now:
                return Response({'status':'failed'})
            if action=='status' or row.status!='ready':
                return Response({'status':row.status})
            fp=salted_hmac('doctor.post',str(user.pk)+'|'+title+'|'+body,algorithm='sha256').hexdigest()
            previous=rows.filter(fingerprint=fp,status__in=['posted','sending','unknown'],expires__gte=now).first()
            if previous:
                return Response({'status':previous.status,'article':previous.article})
            try:
                token=box(state).decrypt(row.sealed.encode(),ttl=600).decode()
            except InvalidToken:
                return Response({'status':'failed'})
            row.status='sending'
            row.fingerprint=fp
            row.expires=now+timedelta(hours=24)
            row.sealed=''
            row.state_hash=None
            row.save()
        status,article=send(token,title,body,photo)
        CafeQuestion.objects.filter(pk=key).update(status=status,article=article)
        return Response({'status':status,'article':article})
