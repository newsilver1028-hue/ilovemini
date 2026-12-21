from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from .models import SeasonBanner
from .media_views import uploaded_image_url


class SeasonBannerView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        now = timezone.now()
        banner = SeasonBanner.objects.filter(is_active=True, starts_at__lte=now).filter(
            Q(ends_at__isnull=True) | Q(ends_at__gt=now)
        ).first()
        image_url = "" if banner is None else banner.image_url if banner.image_url.startswith("https://") else ""
        wide_url = ""
        if banner and banner.wide_image_data:
            wide_url = uploaded_image_url(
                request, reverse("season_banner_wide", args=[banner.pk]), banner.wide_image_data,
            )
        if banner and banner.image_data:
            image_url = uploaded_image_url(
                request, reverse("season_banner_image", args=[banner.pk]), banner.image_data,
            )
        data = None if banner is None else {
            "id": banner.pk, "title": banner.title, "subtitle": banner.subtitle,
            # A single panoramic master also works with earlier clients.
            "image_url": image_url or wide_url,
            "wide_image_url": wide_url,
            "asset_key": banner.asset_key,
            "duration_seconds": min(5, max(1, banner.duration_seconds)),
        }
        response = Response({"banner": data})
        response["Cache-Control"] = "no-store"
        return response
