import re
from uuid import uuid4
from django.core import signing
from rest_framework import permissions, serializers
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from .models import DoctorNote, DoctorReview, Vehicle

PARTS = {
    '엔진오일': '엔진오일|엔진유|engineoil',
    '배터리': '배터리|밧데리|배터리교체|battery',
    '타이어': '타이어|tire|tyre',
    '브레이크': '브레이크|브렉패드|brake',
    '와이퍼': '와이퍼|윈도브러시|wiper',
    '냉각수': '냉각수|부동액',
    '에어컨필터': '에어컨필터|캐빈필터|실내필터',
}
def part_history(flat, car, label):
    part = next((k for k,v in PARTS.items() if re.search(v, flat)), None)
    # A time clue in a symptom ("최근 배터리를 바꿨는데…") is not a lookup.
    if not part or not (
        re.search('이력|기록|내역|언제.*(갈았|교체했|바꿨|교환했)|(갈았|교체|교환|바꾼).*언제', flat)
        or re.fullmatch(r'(최근에?|마지막|지난번)(?:' + PARTS[part] + r')(?:교체|교환|점검)?(?:일자|날짜|비용|언제|알려줘|요|[?.!])*', flat)
    ):
        return None
    if not car:
        return '차계부에서 차량을 등록하고 조회할 차량을 선택해 주세요.'
    rows = car.ledger_entries.filter(kind__in=['service','part','wheel_tire','electrical'], corrections__isnull=True).order_by('-entry_date','-id')
    for entry in rows.iterator(chunk_size=100):
        items = [entry.description, entry.part_number]
        for item in entry.line_items or []:
            if isinstance(item,dict):
                items.extend(str(item.get(key) or '') for key in ('description','name','title'))
        if not any(re.search(PARTS[part],re.sub(r'\s+','',text.lower())) for text in items if text):
            continue
        lines = [f'{label} · {part} 최근 관련 기록',str(entry.entry_date)]
        km = entry.odometer_km
        if km is not None:
            lines.append(f'기록 당시 {km:,}km')
            if car.current_odometer_km is not None and car.current_odometer_km >= km:
                lines.append(f'현재 {car.current_odometer_km:,}km · 이후 {car.current_odometer_km-km:,}km 주행')
        lines.append('점검만 한 기록일 수 있어요. 교체 여부는 차계부에서 확인해 주세요.')
        return '\n'.join(lines)
    return f'{label} 차계부에 {part} 관련 정비 기록이 없어요.'

def ticket(user,car,q,reply):
    if reply['kind'] in ('consent','duplicate','busy'):
        return {}
    data=[str(uuid4()),car.pk if car else None,q,reply['answer'],reply['kind']]
    return {'note_token':signing.dumps(data,salt=f'doctor.note.{user.pk}',compress=True)}

class NoteForm(serializers.Serializer):
    action=serializers.ChoiceField(choices=['save','solved','report'])
    token=serializers.CharField(max_length=32000)

class NoteLimit(UserRateThrottle):
    scope='doctor_notes'
    rate='40/min'

class Notes(APIView):
    permission_classes=[permissions.IsAuthenticated]
    throttle_classes=[NoteLimit]
    def finalize_response(self,*args,**kwargs):
        response=super().finalize_response(*args,**kwargs)
        response['Cache-Control']='private, no-store'
        return response

    def get(self,request):
        raw=request.query_params.get('vehicle_id','0')
        if not re.fullmatch('[0-9]{1,18}',raw):
            return Response(status=400)
        car=int(raw) or None
        notes=DoctorNote.objects.filter(member=request.user, vehicle_id=car)
        if car:
            notes=notes.filter(vehicle__status='active',vehicle__ownerships__user=request.user,vehicle__ownerships__ended_at=None)
        return Response({'notes':list(notes.values('token','question','answer','kind','created')[:100])})

    def delete(self,request):
        token=serializers.UUIDField().run_validation(request.query_params.get('token'))
        DoctorNote.objects.filter(member=request.user,token=token).delete()
        return Response(status=204)

    def post(self,request):
        form=NoteForm(data=request.data)
        form.is_valid(raise_exception=True)
        action=form.validated_data['action']
        try:
            token,car,q,answer,kind=signing.loads(form.validated_data['token'],salt=f'doctor.note.{request.user.pk}',max_age=86400)
        except signing.BadSignature:
            return Response(status=403)
        if car and not Vehicle.objects.filter(pk=car,status='active',ownerships__user=request.user,ownerships__ended_at=None).exists():
            return Response(status=403)
        if action=='save':
            DoctorNote.objects.get_or_create(token=token,defaults=dict(member=request.user,vehicle_id=car,question=q,answer=answer,kind=kind))
        else:
            DoctorReview.objects.update_or_create(token=token,defaults=dict(member=request.user,question=q if action=='report' else '',helpful=action=='solved',kind=kind))
        return Response({'ok':True})
