"""One explicit publication per signed Doctor reply. Never retain the post or image."""
import base64
import html
import io
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone as dt_timezone
from urllib.parse import quote, urlencode

import requests
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.db import transaction
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.crypto import salted_hmac
from PIL import Image, ImageOps
from rest_framework import permissions, serializers
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView
from .models import CafeQuestion, NaverIdentity, Vehicle
from .naver_auth import (issue_grant, get_profile, digest, open_grant, save_identity_grant,
                         select_access, refresh_identity, grant_expired, NaverRejected, NaverUnavailable)

log = logging.getLogger(__name__)
from .assistant import private
from .assistant_cafe import BASE

URL = 'https://openapi.naver.com/v1/cafe/13071593/menu/81/articles'
BOARD_URL = BASE + '/menus/81'
RETIRE_AT = datetime(2027, 1, 27, tzinfo=dt_timezone(timedelta(hours=9)))
RETIRED = '네이버 카페 자동 글쓰기가 종료되었습니다. 제목과 본문을 복사한 뒤 미니박사 질문 게시판에서 직접 작성해 주세요. 아직 게시되지 않았습니다.'

def retired():
    return timezone.now() >= RETIRE_AT


def retirement_result():
    # Legacy clients know failed; never represent a manual handoff as posted.
    return {'status':'failed', 'detail':RETIRED, 'board_url':BOARD_URL, 'code':'cafe_write_retired'}


EXPIRED = '인증 시간이 지났거나 다른 인증 요청이 시작됐습니다. 다시 연결해 주세요.'
PERMISSION = '앱의 네이버 카페 글쓰기 API 설정을 확인해 주세요. (401/024)'
UNREACHABLE = '네이버 인증 서버에 연결하지 못했습니다. 잠시 후 다시 시도해 주세요.'


def box(state):
    key = salted_hmac('doctor.cafe', state, algorithm='sha256').digest()
    return Fernet(base64.urlsafe_b64encode(key))


def cafe_callback(state, code):
    rows = CafeQuestion.objects.filter(state_hash=digest(state), status='auth', expires__gt=timezone.now())
    row = rows.first()
    ok = False
    if retired():
        rows.update(status='failed', sealed='', state_hash=None)
        message = f'{RETIRED} <a href="{BOARD_URL}">미니박사 게시판 열기</a>'
        return HttpResponse(
            '<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f'<title>미니박사</title>{render_to_string("brand_icons.html")}</head>'
            f'<body><main><h2>아이러브미니</h2><p>{message}</p></main></body></html>',
            headers={'Cache-Control':'no-store', 'Referrer-Policy':'no-referrer'},
        )
    if row and code:
        try:
            grant = issue_grant(code, state)
            token = grant['access_token']
            subject = get_profile(token).get('id')
            identity = NaverIdentity.objects.filter(user_id=row.member_id, subject=subject).first()
            if identity:
                save_identity_grant(identity, grant)
                ok = bool(rows.update(status='ready', sealed=box(state).encrypt(token.encode()).decode()))
            cafe_log('callback', callback='ready' if ok else 'subject_mismatch',
                     has_refresh=int(bool(grant.get('refresh_token'))))
        except NaverUnavailable:
            cafe_log('callback', callback='provider_error', has_refresh=0)
            pass
    elif row:
        cafe_log('callback', callback='missing_code', has_refresh=0)
    if not ok and row:
        rows.update(status='failed', sealed='')
    message = ('네이버 계정을 확인했습니다. 아직 게시되지 않았습니다. 아이러브미니 앱으로 돌아가 ‘카페에 등록하기’를 눌러 글을 확인해 주세요.'
               if ok else '인증이 취소되었거나 만료되었습니다. 앱과 같은 네이버 계정으로 다시 연결해 주세요.')
    return HttpResponse(
        '<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        f'<title>미니박사</title>{render_to_string("brand_icons.html")}</head>'
        '<body><main style="padding:2rem;line-height:1.7"><h2>아이러브미니</h2>'
        f'{message}</main></body></html>',
        headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'},
    )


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


def auth_rejected(code):
    return code == '401' or str(code).endswith('/024')


def cafe_log(branch, **fields):
    """One line per cafe decision. Never include tokens, titles, or profile fields."""
    allowed = ('action', 'row_status', 'linked', 'error_code', 'refresh', 'has_refresh',
               'grant_expired', 'callback', 'token_fresh')
    parts = [f'branch={branch}']
    for key in allowed:
        if key in fields and fields[key] is not None:
            parts.append(f'{key}={fields[key]}')
    log.info('cafe_post %s', ' '.join(parts))


def reserve_send(row, key, user, fp, now):
    if row is None:
        return CafeQuestion.objects.create(
            pk=key, member=user, status='sending', fingerprint=fp, expires=now + timedelta(hours=24))
    row.status = 'sending'
    row.fingerprint = fp
    row.expires = now + timedelta(hours=24)
    row.sealed = ''
    row.state_hash = None
    row.error_code = ''
    row.save()
    return row


def finish_post(identity, token, refreshed, title, body, photo, token_fresh):
    if retired():
        return 'failed', '', 'retired', RETIRED
    status, article, code = send(token, title, body, photo)
    if not auth_rejected(code):
        cafe_log('naver_write', error_code=code or 'none', refresh='not_needed', token_fresh=int(token_fresh))
        return status, article, code, failure(code) if code else ''
    if retired():
        return 'failed', '', 'retired', RETIRED
    if refreshed:
        cafe_log('naver_write', error_code=code, refresh='already', token_fresh=1)
        return 'failed', '', code, PERMISSION
    try:
        renewed = refresh_identity(identity)
    except NaverRejected:
        # A token that was just issued and still fails is not an expired login.
        # Asking to reconnect again does not change Naver's cafe API permission.
        cafe_log('refresh', error_code=code, refresh='rejected', token_fresh=int(bool(token_fresh)))
        if token_fresh:
            return 'failed', '', code, PERMISSION
        return 'failed', '', '401/024', failure('401/024')
    except NaverUnavailable:
        cafe_log('refresh', error_code=code, refresh='unavailable', token_fresh=int(bool(token_fresh)))
        return 'failed', '', '', UNREACHABLE
    cafe_log('refresh', error_code=code, refresh='ok', token_fresh=int(bool(token_fresh)))
    status, article, code = send(renewed, title, body, photo)
    if auth_rejected(code):
        cafe_log('naver_write', error_code=code, refresh='ok', token_fresh=1)
        return 'failed', '', code, PERMISSION
    cafe_log('naver_write', error_code=code or 'none', refresh='ok', token_fresh=1)
    return status, article, code, failure(code) if code else ''


def failure(code):
    if code == 'retired':
        return RETIRED
    reason = {
        'AP001':'네이버에서 글 형식을 확인하지 못했습니다.',
        'AP002':'네이버에서 게시판 접근을 제한했습니다.',
        'AP003':'네이버가 해당 게시판의 작성 자격을 확인하지 못했습니다.',
        'AP004':'네이버에서 이 게시판의 API 등록을 허용하지 않았습니다.',
        'AP005':'스팸 보관함으로 이동했습니다. 다시 올리지 말고 운영자에게 확인해 주세요.',
        'AP006':'카페를 찾지 못했습니다.',
        'AP007':'네이버에서 카페 활동 정지 상태를 반환했습니다.',
        'AP008':'네이버 계정 이용이 제한되었습니다.',
        '0005':'카페에 가입한 네이버 계정인지 확인해 주세요.',
        '024':'네이버 인증이 유효하지 않습니다. 다시 연결해 주세요.',
        '028':'앱의 네이버 카페 글쓰기 API 설정을 운영자가 확인해야 합니다.',
    }.get(code.split('/')[-1])
    if not reason:
        reason = {'401':'네이버 인증을 다시 진행해 주세요.',
                  '429':'네이버 요청 한도에 도달했습니다. 잠시 후 다시 시도해 주세요.'}.get(code[:3],
                  '네이버가 앱의 글쓰기 요청을 거절했습니다. 초안을 복사해 카페에서 직접 작성할 수 있습니다.')
    return f'{reason} ({code})'


def send(token, title, body, photo):
    if retired():
        return 'failed', '', 'retired'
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
            code = str(response.status_code)
            try:
                data = response.json()
                message = data.get('message', {})
                error = message.get('error', {}) if isinstance(message,dict) else {}
                sub = str(data.get('errorCode') or (error.get('code') if isinstance(error,dict) else ''))
                if re.fullmatch(r'[A-Z]{0,3}[0-9]{2,5}',sub):
                    code += '/' + sub
            except (ValueError, AttributeError):
                pass
            return ('unknown' if code.endswith('/AP005') else 'failed'), '', code
        message = response.json().get('message',{})
        number = str(message.get('result',{}).get('articleId',''))
        if response.status_code==200 and str(message.get('status'))=='200' and re.fullmatch('[1-9][0-9]{0,22}',number):
            return 'posted',number,''
    except (requests.RequestException, ValueError, AttributeError, TypeError):
        pass
    return 'unknown','',''


class CafeLimit(UserRateThrottle):
    scope='doctor_cafe'
    rate='20/min'


class CafeForm(serializers.Serializer):
    action=serializers.ChoiceField(choices=['start','publish','status','manual'])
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
        action=data['action']
        if action == 'manual' or retired():
            # Read prior outcomes; never retry an already posted or uncertain write.
            rows = CafeQuestion.objects.filter(member=user)
            row = rows.filter(pk=key, status__in=['posted','sending','unknown']).first()
            if row:
                return Response({'status':row.status,'article':row.article})
            title, body = data.get('title',''), data.get('body','')
            if action != 'manual':
                # Preserve the old fingerprint dedup result too, when the draft
                # was submitted under a different signed ticket.
                if title and body:
                    fp = salted_hmac('doctor.post',str(user.pk)+'|'+title+'|'+body,algorithm='sha256').hexdigest()
                    previous = rows.filter(fingerprint=fp, status__in=['posted','sending','unknown'],
                                           expires__gte=timezone.now()).first()
                    if previous:
                        return Response({'status':previous.status,'article':previous.article})
                return Response(retirement_result())
            if not data['confirm'] or not title or not body or '\n' in title or '\r' in title:
                return Response({'detail':'제목과 본문을 확인해 주세요.'},status=400)
            if any(private(v) or private(re.sub(r'[\s.·–-]+','',v)) for v in (title,body)):
                return Response({'detail':'번호판, 연락처, 차대번호, 링크 등은 제외해 주세요.'},status=400)
            if request.FILES:
                return Response({'detail':'사진은 카페에서 직접 첨부해 주세요.'},status=400)
            fingerprint = salted_hmac('doctor.post', str(user.pk)+'|'+title+'|'+body, algorithm='sha256').hexdigest()
            previous = rows.filter(fingerprint=fingerprint, status__in=['posted','sending','unknown'],
                                   expires__gte=timezone.now()).first()
            if previous:
                return Response({'status':previous.status,'article':previous.article})
            return Response({'status':'manual','board_url':BOARD_URL,
                             'detail':'제목과 본문을 복사하고 카페에서 직접 등록해 주세요. 아직 게시되지 않았습니다.'})
        identity=NaverIdentity.objects.filter(user=user).first()
        if identity is None:
            return Response({'detail':'네이버로 로그인한 회원만 등록할 수 있어요.'},status=403)
        action=data['action']
        now=timezone.now()
        photo=None
        title=body=''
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
        token=None
        refreshed=False
        token_fresh=False
        with transaction.atomic():
            get_user_model().objects.select_for_update().get(pk=user.pk)
            identity=NaverIdentity.objects.select_for_update().get(pk=identity.pk)
            rows=CafeQuestion.objects.filter(member=user)
            rows.filter(expires__lte=now,status__in=['ready','auth']).update(status='failed',sealed='',state_hash=None)
            row=rows.select_for_update().filter(pk=key).first()
            if row and row.status in ('posted','sending','unknown'):
                return Response({'status':row.status,'article':row.article})
            if retired():
                return Response(retirement_result())
            if action=='start':
                if not all([settings.NAVER_CLIENT_ID,settings.NAVER_CLIENT_SECRET,settings.NAVER_REDIRECT_URI]):
                    return Response({'detail':'네이버 앱 설정이 필요합니다.'},status=503)
                state='mdc_'+secrets.token_urlsafe(32)
                # A previous 024 means the last consent did not yield a usable cafe token.
                reprompt=bool(row and row.error_code.rsplit('/',1)[-1]=='024')
                CafeQuestion.objects.update_or_create(pk=key,member=user,defaults={
                    'state_hash':digest(state),'error_code':'','sealed':'','status':'auth','expires':now+timedelta(minutes=10)})
                params=dict(response_type='code',client_id=settings.NAVER_CLIENT_ID,
                            redirect_uri=settings.NAVER_REDIRECT_URI,state=state)
                if reprompt:
                    params['auth_type']='reprompt'
                return Response({'status':'auth','state':state,'url':'https://nid.naver.com/oauth2.0/authorize?'+urlencode(params)})
            state=data.get('state','')
            linked=bool(row and state and row.state_hash==digest(state) and row.expires>now)
            # A stored 401/024 must not block publish once this member has a usable grant
            # or is presenting the state of a new consent. The app sends that state with
            # title and body on the same multipart call.
            grant=open_grant(identity.oauth_grant)
            retry_auth=action=='publish' and bool(row) and auth_rejected(row.error_code) and (
                (grant and not grant_expired(grant)) or linked)
            if action=='status' or (linked and row.status!='ready' and not retry_auth):
                if not linked:
                    cafe_log('expired_state', action=action, row_status=getattr(row,'status',None))
                    return Response({'status':'failed','detail':EXPIRED})
                cafe_log('stored_result', action=action, row_status=row.status, linked=1,
                         error_code=row.error_code or 'none')
                return Response({'status':row.status,'detail':failure(row.error_code) if row.error_code else ''})
            if action!='publish':
                cafe_log('expired_state', action=action, row_status=getattr(row,'status',None))
                return Response({'status':'failed','detail':EXPIRED})
            if row and row.status=='failed' and row.error_code and not linked and not retry_auth:
                cafe_log('cached_failure', action=action, row_status=row.status, linked=0,
                         error_code=row.error_code, grant_expired=int(grant_expired(grant)))
                return Response({'status':'failed','detail':failure(row.error_code)})
            fp=salted_hmac('doctor.post',str(user.pk)+'|'+title+'|'+body,algorithm='sha256').hexdigest()
            previous=rows.filter(fingerprint=fp,status__in=['posted','sending','unknown'],expires__gte=now).first()
            if previous:
                return Response({'status':previous.status,'article':previous.article})
            sealed=''
            if linked and row.sealed:
                try:
                    sealed=box(state).decrypt(row.sealed.encode(),ttl=600).decode()
                except InvalidToken:
                    sealed=''
            mode,token=select_access(grant,sealed)
            token_fresh=bool(sealed) or bool(grant and not grant_expired(grant))
            if mode=='refresh':
                refreshed=True
                token=None
            elif mode!='ok':
                cafe_log('no_token', action=action, linked=int(linked), has_refresh=int(bool((grant or {}).get('refresh_token'))),
                         grant_expired=int(grant_expired(grant)))
                return Response({'status':'failed','detail':failure('401/024') if identity.oauth_grant else EXPIRED})
            else:
                reserve_send(row,key,user,fp,now)
        if token is None:
            if retired():
                return Response(retirement_result())
            try:
                token=refresh_identity(identity)
                token_fresh=True
            except NaverRejected:
                CafeQuestion.objects.update_or_create(pk=key,member=user,defaults={
                    'status':'failed','error_code':'401/024','sealed':'','state_hash':None,
                    'expires':now+timedelta(hours=24)})
                cafe_log('refresh', action='publish', refresh='rejected', token_fresh=0)
                return Response({'status':'failed','detail':failure('401/024')})
            except NaverUnavailable:
                cafe_log('refresh', action='publish', refresh='unavailable', token_fresh=0)
                return Response({'status':'failed','detail':UNREACHABLE})
            with transaction.atomic():
                get_user_model().objects.select_for_update().get(pk=user.pk)
                row=CafeQuestion.objects.select_for_update().filter(pk=key,member=user).first()
                if row and row.status in ('posted','sending','unknown'):
                    return Response({'status':row.status,'article':row.article})
                previous=rows.filter(fingerprint=fp,status__in=['posted','sending','unknown'],expires__gte=now).exclude(pk=key).first()
                if previous:
                    return Response({'status':previous.status,'article':previous.article})
                reserve_send(row,key,user,fp,now)
        status,article,code,detail=finish_post(identity,token,refreshed,title,body,photo,token_fresh)
        CafeQuestion.objects.filter(pk=key).update(status=status,article=article,error_code=code)
        if code == 'retired':
            return Response(retirement_result())
        return Response({'status':status,'article':article,'detail':detail})
