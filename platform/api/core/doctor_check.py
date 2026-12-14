"""Admin-only, fixed-input smoke test. All writes roll back before returning."""
import json
from uuid import uuid4
from django.core import signing
from django.db import transaction
from django.middleware.csrf import get_token
from django.test import RequestFactory
from rest_framework.authentication import SessionAuthentication
from .assistant import AssistantView
from .doctor_notes import Notes


def run_check(request, model_admin):
    def post(view, route, data):
        csrf = get_token(request)
        req = RequestFactory().post('/api/v2/mini-assistant/' + route + '/',
                                    json.dumps(data), content_type='application/json',
                                    HTTP_X_CSRFTOKEN=csrf)
        req.META['CSRF_COOKIE'] = request.META['CSRF_COOKIE']
        req.COOKIES.update(request.COOKIES)
        req.user = request.user
        req.session = request.session
        # Reuse the CSRF-protected admin session only inside this request.
        response = view.as_view(authentication_classes=[SessionAuthentication])(req)
        if response.status_code != 200:
            raise ValueError('check failed')
        return response.data

    ids, rows = [], []
    queryset = model_admin.get_queryset(request)
    with transaction.atomic():
        for question, action in [('배터리','report'), ('경고등','solved')]:
            reply = post(AssistantView, 'turn', dict(question=question, request_id=str(uuid4()), consent=False))
            if reply.get('kind') != 'clarify' or not reply.get('note_token'):
                raise ValueError('unexpected answer')
            token = reply['note_token']
            key = signing.loads(token, salt=f'doctor.note.{request.user.pk}')[0]
            ids.append(key)
            for _ in range(2):
                post(Notes, 'notes', dict(token=token, action=action))
            matches = queryset.filter(pk=key,member=request.user,kind='clarify',
                                      helpful=action=='solved',done=False,
                                      question=question if action=='report' else '')
            if matches.count() != 1:
                raise ValueError('review mismatch')
            row = matches.get()
            rows.append(model_admin.state_label(row) + ' 1건 (' + model_admin.shared_question(row) + ')')
        transaction.set_rollback(True)
    if queryset.filter(pk__in=ids).exists():
        raise ValueError('rollback failed')
    return rows
