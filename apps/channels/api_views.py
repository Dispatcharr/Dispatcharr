from rest_framework import viewsets, status
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import AllowAny
from rest_framework.decorators import action
from rest_framework_simplejwt.authentication import JWTAuthentication
from apps.accounts.authentication import ApiKeyAuthentication, QueryParamJWTAuthentication
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema,
    extend_schema_view,
    inline_serializer,
)
from drf_spectacular.types import OpenApiTypes
from rest_framework import serializers
from django.shortcuts import get_object_or_404, get_list_or_404
from django.core.paginator import Paginator
from django.db import DataError, connection, transaction
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    IntegerField,
    Min,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Lower
import os, json, requests, logging, mimetypes, threading, time
from urllib.parse import urlencode
from datetime import timedelta
from apps.accounts.permissions import (
    Authenticated,
    IsAdmin,
    IsAdminOrDVRManager,
    IsAdminOrDVRRequester,
    IsDVRViewer,
    IsStandardUser,
    permissions_for_action,
    permissions_for_method,
)
from apps.channels.access import (
    channels_queryset_for_user,
    get_channel_for_user,
    is_admin_user,
    scope_by_channel_access,
    user_may_use_profile,
)
from apps.channels.dvr_access import (
    is_dvr_manage_enabled,
    is_dvr_request_enabled,
    is_dvr_view_enabled,
    recordings_queryset_for_user,
)
from apps.channels.dvr_quota import user_dvr_quota_exceeded
from apps.m3u.models import M3UAccount

from core.models import CoreSettings
from core.utils import (
    RedisClient,
    build_absolute_uri_with_port,
    resolve_safe_local_data_path,
    safe_upload_path,
)
from core.image_proxy import (
    RawImageContentNegotiationMixin,
    image_fetch_failures as _logo_fetch_failures,
    serve_local_or_remote_image,
)
from apps.m3u.utils import convert_js_numbered_backreferences

from .models import (
    Stream,
    Channel,
    ChannelGroup,
    ChannelGroupM3UAccount,
    ChannelOverride,
    ChannelStream,
    Logo,
    ChannelProfile,
    ChannelProfileMembership,
    Recording,
    RecordingRequest,
    RecurringRecordingRule,
)
from .managers import (
    apply_effective_channel_numbers,
    channel_from_number_row,
    channel_number_is_reserved,
    effective_field_lookup_q,
    effective_number_rows,
    effective_related_name_lookup_q,
    max_reserved_channel_number,
    shift_effective_channel_numbers,
    with_effective_values,
)
from .serializers import (
    StreamSerializer,
    ChannelSerializer,
    ChannelGroupSerializer,
    ChannelGroupReorderSerializer,
    LogoSerializer,
    ChannelProfileMembershipSerializer,
    BulkChannelProfileMembershipSerializer,
    ChannelProfileSerializer,
    RecordingSerializer,
    RecurringRecordingRuleSerializer,
)
from .epg_matching import preferred_epg_data_queryset
from .tasks import (
    match_epg_channels,
    evaluate_series_rules_impl,
    match_single_channel_epg,
    match_selected_channels_epg,
    sync_recurring_rule_impl,
    purge_recurring_rule_impl,
)
import django_filters
from django_filters.rest_framework import BooleanFilter, DjangoFilterBackend
from rest_framework.filters import SearchFilter, OrderingFilter
from apps.epg.models import EPGData
from apps.vod.models import Movie, Series
from django.db.models import Q
from django.http import HttpResponse, StreamingHttpResponse, FileResponse, Http404, JsonResponse, HttpResponseRedirect
from django.utils import timezone
import mimetypes
from django.conf import settings

from rest_framework.pagination import PageNumberPagination

from dispatcharr.utils import network_access_allowed


def _parse_request_bool(value, default=False):
    """Parse a query/body boolean. Missing values use *default*."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _stop_proxy_sessions_for_channel_ids(channel_ids):
    """Stop live proxy sessions for channels before deleting their DB rows.

    Runs outside Django's delete atomic so geventpool connection release during
    teardown cannot poison the delete transaction.
    """
    if not channel_ids:
        return
    from apps.proxy.live_proxy.services.channel_service import ChannelService

    uuids = list(
        Channel.objects.filter(id__in=channel_ids).values_list("uuid", flat=True)
    )
    ChannelService.stop_channels(uuids)


logger = logging.getLogger(__name__)


class OrInFilter(django_filters.Filter):
    """
    Custom filter that handles the OR condition instead of AND.
    """

    def filter(self, queryset, value):
        if value:
            # Create a Q object for each value and combine them with OR
            query = Q()
            for val in value.split(","):
                query |= Q(**{self.field_name: val})
            return queryset.filter(query)
        return queryset


class NumberInFilter(django_filters.BaseInFilter, django_filters.NumberFilter):
    """Comma-separated numbers validated by NumberFilter (supports decimal_places)."""


class StreamPagination(PageNumberPagination):
    page_size = 50  # Default page size to match frontend default
    page_size_query_param = "page_size"  # Allow clients to specify page size
    max_page_size = 10000  # Prevent excessive page sizes


class StreamFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    channel_group_name = OrInFilter(
        field_name="channel_group__name", lookup_expr="icontains"
    )
    m3u_account = django_filters.BaseInFilter(field_name="m3u_account__id")
    m3u_account_name = django_filters.CharFilter(
        field_name="m3u_account__name", lookup_expr="icontains"
    )
    m3u_account_is_active = django_filters.BooleanFilter(
        field_name="m3u_account__is_active"
    )
    tvg_id = django_filters.CharFilter(lookup_expr="icontains")

    class Meta:
        model = Stream
        fields = [
            "name",
            "channel_group_name",
            "m3u_account",
            "m3u_account_name",
            "m3u_account_is_active",
            "tvg_id",
        ]


# ─────────────────────────────────────────────────────────
# 1) Stream API (CRUD)
# ─────────────────────────────────────────────────────────
class StreamViewSet(viewsets.ModelViewSet):
    queryset = Stream.objects.all()
    serializer_class = StreamSerializer
    pagination_class = StreamPagination

    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_class = StreamFilter
    search_fields = ["name", "channel_group__name"]
    ordering_fields = ["name", "channel_group__name", "m3u_account__name", "tvg_id"]
    ordering = ["-name"]

    def get_permissions(self):
        return permissions_for_action(self)

    def get_queryset(self):
        qs = super().get_queryset()
        # Exclude streams from inactive M3U accounts
        qs = qs.exclude(m3u_account__is_active=False)

        assigned = self.request.query_params.get("assigned")
        if assigned is not None:
            qs = qs.filter(channels__id=assigned)

        unassigned = self.request.query_params.get("unassigned")
        if unassigned and str(unassigned).lower() in ("1", "true", "yes", "on"):
            # Use annotation with Count for better performance on large datasets
            qs = qs.annotate(channel_count=Count('channels')).filter(channel_count=0)

        channel_group = self.request.query_params.get("channel_group")
        if channel_group:
            group_names = channel_group.split(",")
            qs = qs.filter(channel_group__name__in=group_names)

        # Allow client to hide stale streams (streams marked as is_stale=True)
        hide_stale = self.request.query_params.get("hide_stale")
        if hide_stale and str(hide_stale).lower() in ("1", "true", "yes", "on"):
            qs = qs.filter(is_stale=False)

        is_catchup = self.request.query_params.get("is_catchup")
        if is_catchup and str(is_catchup).lower() in ("1", "true", "yes", "on"):
            qs = qs.filter(is_catchup=True)

        is_radio = self.request.query_params.get("is_radio")
        if is_radio and str(is_radio).lower() in ("1", "true", "yes", "on"):
            qs = qs.filter(is_radio=True)

        return qs

    def list(self, request, *args, **kwargs):
        ids = request.query_params.get("ids", None)
        if ids:
            ids = ids.split(",")
            streams = get_list_or_404(Stream, id__in=ids)
            serializer = self.get_serializer(streams, many=True)
            return Response(serializer.data)

        return super().list(request, *args, **kwargs)

    @action(
        detail=False,
        methods=["get"],
        url_path="ids",
        permission_classes=[IsStandardUser],
    )
    def get_ids(self, request, *args, **kwargs):
        # Get the filtered queryset
        queryset = self.get_queryset()

        # Apply filtering, search, and ordering
        queryset = self.filter_queryset(queryset)

        # Return only the IDs from the queryset
        stream_ids = queryset.values_list("id", flat=True)

        return JsonResponse(list(stream_ids), safe=False)

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="channel_group",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Channel group name to scope the preview to.",
            ),
            OpenApiParameter(
                name="find",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Find regex for the rename preview. When supplied, "
                    "the response includes find_matches and find_match_count."
                ),
            ),
            OpenApiParameter(
                name="replace",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Replacement string used with the find pattern. "
                    "Defaults to empty string when omitted."
                ),
            ),
            OpenApiParameter(
                name="match",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Filter regex for the include preview. When supplied, "
                    "the response includes filter_matches and filter_match_count."
                ),
            ),
            OpenApiParameter(
                name="exclude",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Filter regex for the exclude preview. When supplied, "
                    "the response includes exclude_matches and "
                    "exclude_match_count."
                ),
            ),
            OpenApiParameter(
                name="limit",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Max preview entries per match list (default 10, capped at 50).",
            ),
        ],
        responses={
            200: inline_serializer(
                name="StreamRegexPreviewResponse",
                fields={
                    "total_in_group": serializers.IntegerField(),
                    "total_scanned": serializers.IntegerField(),
                    "scan_limit_hit": serializers.BooleanField(),
                    "find_matches": serializers.ListField(
                        child=serializers.DictField(), required=False
                    ),
                    "find_match_count": serializers.IntegerField(required=False),
                    "filter_matches": serializers.ListField(
                        child=serializers.DictField(), required=False
                    ),
                    "filter_match_count": serializers.IntegerField(required=False),
                    "exclude_matches": serializers.ListField(
                        child=serializers.DictField(), required=False
                    ),
                    "exclude_match_count": serializers.IntegerField(required=False),
                    "find_error": serializers.CharField(required=False),
                    "match_error": serializers.CharField(required=False),
                    "exclude_error": serializers.CharField(required=False),
                },
            )
        },
        description=(
            "Returns regex preview info for a group's streams. Used by the "
            "auto-sync gear modal so users can see how their find/replace "
            "or filter pattern affects real stream names before saving. "
            "Caps in-memory iteration at SCAN_CAP streams per call so the "
            "endpoint stays bounded even on groups with tens of thousands "
            "of streams; the caller surfaces total_in_group and "
            "scan_limit_hit so users know whether the preview is complete."
        ),
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="regex-preview",
        permission_classes=[IsStandardUser],
    )
    def regex_preview(self, request, *args, **kwargs):
        # `regex` (third-party) supports a per-call timeout that bounds
        # catastrophic backtracking; paired with PATTERN_MAX_LEN to keep
        # the endpoint safe under adversarial input.
        import regex as re

        SCAN_CAP = 5000
        PATTERN_MAX_LEN = 512
        REGEX_TIMEOUT = 0.1

        group_name = request.query_params.get("channel_group")
        if not group_name:
            return Response(
                {"detail": "channel_group is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Group names are not unique across M3U accounts (two providers
        # can both publish a "Sports" group). Scope to the calling
        # account so the sample reflects only the user's edits.
        m3u_account_id = request.query_params.get("m3u_account_id")
        if m3u_account_id is not None:
            try:
                m3u_account_id = int(m3u_account_id)
            except (TypeError, ValueError):
                return Response(
                    {"detail": "m3u_account_id must be an integer"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        find_pat = request.query_params.get("find") or None
        replace_pat = request.query_params.get("replace") or ""
        match_pat = request.query_params.get("match") or None
        exclude_pat = request.query_params.get("exclude") or None
        for label, value in (
            ("find", find_pat),
            ("replace", replace_pat),
            ("match", match_pat),
            ("exclude", exclude_pat),
        ):
            if value is not None and len(value) > PATTERN_MAX_LEN:
                return Response(
                    {"detail": f"{label} exceeds {PATTERN_MAX_LEN} characters"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        try:
            limit = int(request.query_params.get("limit", 10))
        except (TypeError, ValueError):
            limit = 10
        limit = max(1, min(limit, 50))

        find_re = None
        match_re = None
        exclude_re = None
        find_error = None
        match_error = None
        exclude_error = None
        if find_pat:
            try:
                find_re = re.compile(find_pat)
            except re.error as e:
                find_error = str(e)
        if match_pat:
            try:
                match_re = re.compile(match_pat)
            except re.error as e:
                match_error = str(e)
        if exclude_pat:
            try:
                exclude_re = re.compile(exclude_pat)
            except re.error as e:
                exclude_error = str(e)

        # The replace field accepts JS-style $1 backreferences, but the regex
        # engine honors \1. Convert once so the preview's "after" matches the
        # name the live rename produces (apps/m3u/tasks.py sync_auto_channels
        # applies the same conversion on the same engine).
        replace_repl = convert_js_numbered_backreferences(replace_pat)

        # The live rename caps the result at Channel.name's column length
        # before bulk_create; mirror that cap so the preview never shows a
        # name the sync would truncate.
        name_max_len = Channel._meta.get_field("name").max_length

        # Capped at SCAN_CAP to bound memory on huge groups; the
        # separate COUNT lets the client surface scan_limit_hit when
        # the preview covers only a sample.
        base_qs = Stream.objects.filter(channel_group__name=group_name)
        if m3u_account_id is not None:
            base_qs = base_qs.filter(m3u_account_id=m3u_account_id)
        names_iter = base_qs.values_list("name", flat=True)[:SCAN_CAP]
        total_in_group = base_qs.count()

        find_matches = []
        filter_matches = []
        exclude_matches = []
        find_match_count = 0
        filter_match_count = 0
        exclude_match_count = 0
        total_scanned = 0
        # Abort a pattern on timeout to bound CPU; partial counts and
        # an `*_error` field still flow back to the client.
        for name in names_iter:
            total_scanned += 1
            if find_re is not None:
                try:
                    new_name = find_re.sub(replace_repl, name, timeout=REGEX_TIMEOUT)
                except (TimeoutError, re.error) as e:
                    find_error = find_error or f"Pattern timed out: {e}"
                    find_re = None
                    continue
                new_name = new_name[:name_max_len]
                if new_name != name:
                    find_match_count += 1
                    if len(find_matches) < limit:
                        find_matches.append({"before": name, "after": new_name})
            if match_re is not None:
                try:
                    matched = match_re.search(name, timeout=REGEX_TIMEOUT)
                except (TimeoutError, re.error) as e:
                    match_error = match_error or f"Pattern timed out: {e}"
                    match_re = None
                    continue
                if matched:
                    filter_match_count += 1
                    if len(filter_matches) < limit:
                        filter_matches.append({"name": name, "matches": True})
            if exclude_re is not None:
                try:
                    matched = exclude_re.search(name, timeout=REGEX_TIMEOUT)
                except (TimeoutError, re.error) as e:
                    exclude_error = exclude_error or f"Pattern timed out: {e}"
                    exclude_re = None
                    continue
                if matched:
                    exclude_match_count += 1
                    if len(exclude_matches) < limit:
                        exclude_matches.append({"name": name, "matches": True})

        response_payload = {
            "total_in_group": total_in_group,
            "total_scanned": total_scanned,
            "scan_limit_hit": total_in_group > SCAN_CAP,
        }
        if find_pat:
            response_payload["find_matches"] = find_matches
            response_payload["find_match_count"] = find_match_count
            if find_error:
                response_payload["find_error"] = find_error
        if match_pat:
            response_payload["filter_matches"] = filter_matches
            response_payload["filter_match_count"] = filter_match_count
            if match_error:
                response_payload["match_error"] = match_error
        if exclude_pat:
            response_payload["exclude_matches"] = exclude_matches
            response_payload["exclude_match_count"] = exclude_match_count
            if exclude_error:
                response_payload["exclude_error"] = exclude_error
        return Response(response_payload)

    @action(
        detail=False,
        methods=["get"],
        url_path="groups",
        permission_classes=[IsStandardUser],
    )
    def get_groups(self, request, *args, **kwargs):
        # Get unique ChannelGroup names that are linked to streams
        group_names = (
            ChannelGroup.objects.filter(streams__isnull=False)
            .order_by("name")
            .values_list("name", flat=True)
            .distinct()
        )

        # Return the response with the list of unique group names
        return Response(list(group_names))

    @action(
        detail=False,
        methods=["get"],
        url_path="filter-options",
        permission_classes=[IsStandardUser],
    )
    def get_filter_options(self, request, *args, **kwargs):
        """
        Get available filter options based on current filter state.
        Uses a hierarchical approach: M3U is the parent filter, Group filters based on M3U.
        """
        # Fast path: no filters supplied - skip DISTINCT over the full streams
        # table and answer from parent tables via EXISTS semi-joins instead.
        _group_filter_params = (
            "name", "m3u_account", "m3u_account_name",
            "m3u_account_is_active", "tvg_id",
        )
        _m3u_filter_params = (
            "name", "m3u_account_name", "m3u_account_is_active", "tvg_id",
        )
        _has_group_filters = any(request.GET.get(p) for p in _group_filter_params)
        _has_m3u_filters = any(request.GET.get(p) for p in _m3u_filter_params)

        if not _has_group_filters and not _has_m3u_filters:
            base_qs = Stream.objects.exclude(m3u_account__is_active=False)
            group_names = list(
                base_qs.exclude(channel_group__isnull=True)
                .order_by("channel_group__name")
                .values_list("channel_group__name", flat=True)
                .distinct()
            )
            m3u_data = list(
                base_qs.exclude(m3u_account__isnull=True)
                .order_by("m3u_account__name")
                .values("m3u_account__id", "m3u_account__name")
                .distinct()
            )
            return Response({
                "groups": group_names,
                "m3u_accounts": [
                    {"id": m["m3u_account__id"], "name": m["m3u_account__name"]}
                    for m in m3u_data
                ],
            })

        # For group options: we need to bypass the channel_group custom queryset filtering
        # Store original request params
        original_params = request.query_params

        # Create modified params without channel_group for getting group options
        params_without_group = request.GET.copy()
        params_without_group.pop('channel_group', None)
        params_without_group.pop('channel_group_name', None)

        # Temporarily modify request to exclude channel_group
        request._request.GET = params_without_group
        base_queryset_for_groups = self.get_queryset()

        # Apply filterset (which will apply M3U filters)
        group_filterset = self.filterset_class(
            params_without_group,
            queryset=base_queryset_for_groups
        )
        group_queryset = group_filterset.qs

        group_names = (
            group_queryset.exclude(channel_group__isnull=True)
            .order_by("channel_group__name")
            .values_list("channel_group__name", flat=True)
            .distinct()
        )

        # For M3U options: show ALL M3Us (don't filter by anything except name search)
        params_for_m3u = request.GET.copy()
        params_for_m3u.pop('m3u_account', None)
        params_for_m3u.pop('channel_group', None)
        params_for_m3u.pop('channel_group_name', None)

        # Temporarily modify request to exclude filters for M3U options
        request._request.GET = params_for_m3u
        base_queryset_for_m3u = self.get_queryset()

        m3u_filterset = self.filterset_class(
            params_for_m3u,
            queryset=base_queryset_for_m3u
        )
        m3u_queryset = m3u_filterset.qs

        m3u_accounts = (
            m3u_queryset.exclude(m3u_account__isnull=True)
            .order_by("m3u_account__name")
            .values("m3u_account__id", "m3u_account__name")
            .distinct()
        )

        # Restore original params
        request._request.GET = original_params

        return Response({
            "groups": list(group_names),
            "m3u_accounts": [
                {"id": m3u["m3u_account__id"], "name": m3u["m3u_account__name"]}
                for m3u in m3u_accounts
            ]
        })

    @extend_schema(
        methods=["POST"],
        description="Retrieve streams by a list of IDs using POST to avoid URL length limitations",
        request=inline_serializer(
            name="StreamByIdsRequest",
            fields={
                "ids": serializers.ListField(
                    child=serializers.IntegerField(),
                    help_text="List of stream IDs to retrieve"
                ),
            },
        ),
        responses={200: StreamSerializer(many=True)},
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="by-ids",
        permission_classes=[IsStandardUser],
    )
    def get_by_ids(self, request, *args, **kwargs):
        ids = request.data.get("ids", [])
        if not isinstance(ids, list):
            return Response(
                {"error": "ids must be a list of integers"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        streams = Stream.objects.filter(id__in=ids)
        serializer = self.get_serializer(streams, many=True)
        return Response(serializer.data)


# ─────────────────────────────────────────────────────────
# 2) Channel Group Management (CRUD)
# ─────────────────────────────────────────────────────────
class ChannelGroupViewSet(viewsets.ModelViewSet):
    queryset = ChannelGroup.objects.all()
    serializer_class = ChannelGroupSerializer

    def get_permissions(self):
        return permissions_for_action(self)

    @extend_schema(
        request=ChannelGroupReorderSerializer,
        responses={
            204: None,
            400: inline_serializer(
                name="ChannelGroupReorderError",
                fields={"detail": serializers.CharField(required=False)},
            ),
        },
        description=(
            "Replace channel group order. Omitted groups lose their rank. "
            "An empty list resets all ranks."
        ),
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="reorder",
        permission_classes=[IsAdmin],
    )
    def reorder(self, request, *args, **kwargs):
        serializer = ChannelGroupReorderSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        group_ids = serializer.validated_data["group_ids"]

        order_by_id = {group_id: index for index, group_id in enumerate(group_ids)}
        with transaction.atomic():
            groups = list(ChannelGroup.objects.select_for_update().order_by("pk"))
            if not order_by_id.keys() <= {group.pk for group in groups}:
                return Response(
                    {"detail": "One or more channel groups do not exist."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            changed = []
            for group in groups:
                sort_order = order_by_id.get(group.pk)
                if group.sort_order != sort_order:
                    group.sort_order = sort_order
                    changed.append(group)
            ChannelGroup.objects.bulk_update(changed, ["sort_order"])

        return Response(status=status.HTTP_204_NO_CONTENT)

    @staticmethod
    def _has_effective_channels(group):
        return Channel.objects.annotate(
            effective_group_id=Coalesce(
                "override__channel_group_id",
                "channel_group_id",
            )
        ).filter(effective_group_id=group.id).exists()

    @staticmethod
    def _with_effective_channel_count(queryset):
        """Annotate groups with their override-aware channel totals."""
        effective_channel_count = (
            Channel.objects.annotate(
                effective_group_id=Coalesce(
                    "override__channel_group_id",
                    "channel_group_id",
                )
            )
            .filter(effective_group_id=OuterRef("pk"))
            .order_by()
            .values("effective_group_id")
            .annotate(count=Count("id"))
            .values("count")[:1]
        )
        return queryset.annotate(
            channel_count=Coalesce(
                Subquery(effective_channel_count),
                Value(0),
                output_field=IntegerField(),
            )
        )

    def get_queryset(self):
        # Annotate group metadata for serializer access. List channel totals
        # are computed separately with one effective-group aggregation query.
        # m3u_accounts is still prefetched for the nested serializer data.
        user = getattr(self.request, 'user', None)
        self._visible_group_counts = None

        # Non-admins only see groups that contain at least one channel they
        # can activate (user_level + optional adult hide). Groups themselves are
        # not profile-scoped, so profile membership is left out here.
        if user is not None and getattr(user, 'user_level', 10) < 10:
            visible = channels_queryset_for_user(
                Channel.objects.all(), user, profiles=False
            )
            rows = (
                visible.annotate(
                    gid=Coalesce(
                        'override__channel_group_id',
                        'channel_group_id',
                    )
                )
                .filter(gid__isnull=False)
                .values('gid')
                .annotate(c=Count('id'))
            )
            self._visible_group_counts = {
                row['gid']: row['c'] for row in rows
            }
            return ChannelGroup.objects.filter(
                pk__in=self._visible_group_counts.keys()
            ).annotate(
                is_custom=Exists(
                    ChannelGroupM3UAccount.objects.filter(
                        channel_group_id=OuterRef('pk'),
                        m3u_account__locked=True,
                    )
                )
            ).only('id', 'name')

        return (
            ChannelGroup.objects.annotate(
                is_custom=Exists(
                    ChannelGroupM3UAccount.objects.filter(
                        channel_group_id=OuterRef('pk'),
                        m3u_account__locked=True,
                    )
                ),
                m3u_account_count=Count(
                    'm3u_accounts',
                    filter=Q(m3u_accounts__m3u_account__locked=False),
                    distinct=True,
                ),
            )
            .prefetch_related(
                Prefetch(
                    'm3u_accounts',
                    queryset=ChannelGroupM3UAccount.objects.exclude(
                        m3u_account__locked=True
                    ),
                    to_attr='_provider_m3u_account_relations',
                )
            )
        )

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())

        # Evaluate the queryset once so the annotations and prefetch cache are
        # populated together, then extract IDs from the in-memory objects.
        # A second .values_list() call would fire a separate SQL query.
        groups = list(queryset)

        # Non-admin path: counts already computed via GROUP BY; skip m3u nest
        # and stream-count aggregation (provider group tooling is admin-only).
        counts = getattr(self, '_visible_group_counts', None)
        if counts is not None:
            return Response(
                [
                    {
                        'id': g.id,
                        'name': g.name,
                        'channel_count': counts.get(g.id, 0),
                        'is_custom': g.is_custom,
                        'm3u_account_count': 0,
                        'm3u_accounts': [],
                    }
                    for g in groups
                ]
            )

        group_ids = [g.id for g in groups]

        # Count effective groups in one GROUP BY query rather than using a
        # correlated count subquery for every group in the list query.
        effective_group_stats = {
            row['gid']: row
            for row in (
                Channel.objects.annotate(
                    gid=Coalesce(
                        'override__channel_group_id',
                        'channel_group_id',
                    )
                )
                .filter(gid__in=group_ids)
                .values('gid')
                .annotate(
                    c=Count("id"),
                    min_number=Min(
                        Coalesce("override__channel_number", "channel_number"),
                        filter=Q(hidden_from_output=False),
                    ),
                )
            )
        }
        for group in groups:
            stats = effective_group_stats.get(group.id, {})
            group.channel_count = stats.get("c", 0)
            group.min_channel_number = stats.get("min_number")

        # Pre-aggregate stream counts for all (account, group) pairs in a
        # single query so the nested ChannelGroupM3UAccountSerializer never
        # fires a COUNT per row.
        counts_qs = (
            Stream.objects.filter(channel_group_id__in=group_ids)
            .values('m3u_account_id', 'channel_group_id')
            .annotate(c=Count('id'))
        )
        stream_counts = {
            (row['m3u_account_id'], row['channel_group_id']): row['c']
            for row in counts_qs
        }

        page = self.paginate_queryset(groups)
        if page is not None:
            serializer = self.get_serializer(
                page, many=True,
                context={**self.get_serializer_context(), 'stream_counts': stream_counts},
            )
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(
            groups, many=True,
            context={**self.get_serializer_context(), 'stream_counts': stream_counts},
        )
        return Response(serializer.data)

    def update(self, request, *args, **kwargs):
        return self._update_group(request, partial=False)

    def partial_update(self, request, *args, **kwargs):
        return self._update_group(request, partial=True)

    def _update_group(self, request, partial):
        """Rename claimed provider groups without changing their provider identity."""
        instance = self.get_object()
        has_provider_accounts = instance.provider_m3u_accounts().exists()
        is_custom = instance.m3u_accounts.filter(m3u_account__locked=True).exists()

        if has_provider_accounts and not is_custom:
            return Response(
                {"error": "Cannot edit group with M3U account associations"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.get_serializer(
            instance,
            data=request.data,
            partial=partial,
        )
        serializer.is_valid(raise_exception=True)
        name = serializer.validated_data.get("name", instance.name)

        if has_provider_accounts and name != instance.name:
            with transaction.atomic():
                renamed_group = ChannelGroup.objects.create_manual(name=name)
                instance.channels.filter(auto_created=False).update(
                    channel_group=renamed_group
                )
                instance.m3u_accounts.filter(m3u_account__locked=True).delete()
                locked_groups = {
                    group.pk: group
                    for group in ChannelGroup.objects.select_for_update().order_by("pk")
                }
                locked_instance = locked_groups[instance.pk]
                locked_renamed = locked_groups[renamed_group.pk]
                original_rank = locked_instance.sort_order
                if original_rank is not None:
                    if not self._has_effective_channels(locked_instance):
                        if locked_renamed.sort_order is None:
                            locked_renamed.sort_order = original_rank
                            locked_renamed.save(update_fields=["sort_order"])
                        locked_instance.sort_order = None
                        locked_instance.save(update_fields=["sort_order"])
                    elif locked_renamed.sort_order is None:
                        ChannelGroup.objects.filter(
                            sort_order__gt=original_rank
                        ).update(sort_order=F("sort_order") + 1)
                        locked_renamed.sort_order = original_rank
                        locked_renamed.save(update_fields=["sort_order"])
                        locked_instance.sort_order = original_rank + 1
                        locked_instance.save(update_fields=["sort_order"])
                renamed_group = ChannelGroup.objects.get(pk=renamed_group.pk)
                demoted_group = ChannelGroup.objects.get(pk=instance.pk)
            response_data = self.get_serializer(renamed_group).data
            response_data["demoted_group"] = self.get_serializer(demoted_group).data
            return Response(response_data)

        serializer.save()
        return Response(serializer.data)

    @extend_schema(
        methods=["POST"],
        description=(
            "Delete unused provider-only channel groups. Set include_custom=true "
            "to also delete unused custom groups."
        ),
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="cleanup",
        permission_classes=[IsAdmin],
    )
    def cleanup_unused_groups(self, request):
        """Delete unused provider-only groups, optionally including custom groups."""
        # Find groups with no channels or provider associations using Exists subqueries.
        from .models import Channel, ChannelGroupM3UAccount

        has_channels = Channel.objects.annotate(
            effective_group_id=Coalesce(
                "override__channel_group_id",
                "channel_group_id",
            )
        ).filter(effective_group_id=OuterRef("pk"))
        has_provider_accounts = ChannelGroupM3UAccount.objects.filter(
            channel_group_id=OuterRef('pk'),
            m3u_account__locked=False,
        )
        has_custom_account = ChannelGroupM3UAccount.objects.filter(
            channel_group_id=OuterRef('pk'),
            m3u_account__locked=True,
        )
        include_custom = request.data.get("include_custom", False)
        include_custom = str(include_custom).lower() in {"1", "true", "yes"}

        unused_groups = ChannelGroup.objects.annotate(
            has_channels=Exists(has_channels),
            has_provider_accounts=Exists(has_provider_accounts),
            has_custom_account=Exists(has_custom_account),
        ).filter(
            has_channels=False,
            has_provider_accounts=False,
        )
        if not include_custom:
            unused_groups = unused_groups.filter(has_custom_account=False)

        deleted_count = unused_groups.count()
        group_names = list(unused_groups.values_list('name', flat=True))

        # Delete the unused groups
        unused_groups.delete()

        return Response({
            "message": f"Successfully deleted {deleted_count} unused channel groups",
            "deleted_count": deleted_count,
            "deleted_groups": group_names
        })

    @action(
        detail=True,
        methods=["post"],
        url_path="claim-custom",
        permission_classes=[IsAdmin],
    )
    def claim_custom(self, request, *args, **kwargs):
        """Mark a group as custom so provider cleanup cannot remove it."""
        instance = self.get_object()
        ChannelGroup.objects.mark_custom(instance)
        return Response(
            self.get_serializer(
                self._with_effective_channel_count(
                    ChannelGroup.objects.filter(pk=instance.pk)
                ).get()
            ).data
        )

    @action(
        detail=True,
        methods=["post"],
        url_path="unclaim-custom",
        permission_classes=[IsAdmin],
    )
    def unclaim_custom(self, request, *args, **kwargs):
        """Remove custom ownership from a group with no assigned channels."""
        instance = self.get_object()
        if self._has_effective_channels(instance):
            return Response(
                {"error": "Cannot unclaim group with associated channels"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        instance.m3u_accounts.filter(m3u_account__locked=True).delete()
        return Response(
            self.get_serializer(
                self._with_effective_channel_count(
                    ChannelGroup.objects.filter(pk=instance.pk)
                ).get()
            ).data
        )

    def destroy(self, request, *args, **kwargs):
        """Override destroy to check for associations before deletion"""
        instance = self.get_object()

        # Check if group has associated channels
        if self._has_effective_channels(instance):
            return Response(
                {"error": "Cannot delete group with associated channels"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Check if group has M3U account associations
        if instance.provider_m3u_accounts().exists():
            return Response(
                {"error": "Cannot delete group with M3U account associations"},
                status=status.HTTP_400_BAD_REQUEST
            )

        return super().destroy(request, *args, **kwargs)


# ─────────────────────────────────────────────────────────
# 3) Channel Management (CRUD)
# ─────────────────────────────────────────────────────────
class DeferredJoinPaginator(Paginator):
    """
    Sort a narrow id-only query, then load full rows for just that page.

    Ordering by an expression (the effective channel number) cannot use the
    column index, so the database must sort every matching row. Doing that
    over the fully joined, select_related row set is several times slower
    than sorting bare ids, and the page only needs a handful of rows.
    """

    def page(self, number):
        number = self.validate_number(number)
        bottom = (number - 1) * self.per_page
        top = bottom + self.per_page
        if top + self.orphans >= self.count:
            top = self.count
        page_ids = list(
            self.object_list.values_list("pk", flat=True)[bottom:top]
        )
        return self._get_page(
            self.object_list.filter(pk__in=page_ids), number, self
        )


class ChannelPagination(PageNumberPagination):
    django_paginator_class = DeferredJoinPaginator
    page_size = 50  # Default page size to match frontend default
    page_size_query_param = "page_size"  # Allow clients to specify page size
    max_page_size = 10000  # Prevent excessive page sizes

    def paginate_queryset(self, queryset, request, view=None):
        if not request.query_params.get(self.page_query_param) and not request.query_params.get(
            self.page_size_query_param
        ):
            return None  # disables pagination, returns full queryset

        return super().paginate_queryset(queryset, request, view)

    def get_paginated_response(self, data):
        # Match the epg=null filter: an override-only EPG assignment counts
        # as assigned, so the "No EPG" option tracks what the table shows.
        has_unassigned = Channel.objects.filter(
            override__epg_data__isnull=True,
            epg_data__isnull=True,
        ).exists()
        response = super().get_paginated_response(data)
        response.data['has_unassigned_epg_channels'] = has_unassigned
        return response


class EPGFilter(django_filters.Filter):
    """
    Filter channels by effective EPG source name or null (unlinked).

    Comma-separated tokens are exact source names. ``null`` selects
    channels with no effective EPG.
    """
    def filter(self, queryset, value):
        if not value:
            return queryset

        # Split comma-separated values
        values = [v.strip() for v in value.split(',')]
        query = Q()

        for val in values:
            if val == 'null':
                # Effective EPG is null only when both override and channel
                # epg_data are unset (no override row counts as unset).
                query |= Q(override__epg_data__isnull=True, epg_data__isnull=True)
            else:
                query |= effective_related_name_lookup_q(
                    "epg_data",
                    val,
                    lookup="exact",
                    name_path="epg_source__name",
                )

        return queryset.filter(query)


class ChannelFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(method="filter_effective_name")
    channel_group = django_filters.CharFilter(
        method="filter_effective_channel_group",
        help_text=(
            "Comma-separated exact effective group names, not ids. "
            "Use channel_group_id to filter by id."
        ),
    )
    channel_group_id = NumberInFilter(
        method="filter_effective_channel_group_id",
        # decimal_places=0 so a fractional id is rejected rather than truncated
        # to a different group's id.
        decimal_places=0,
        help_text=(
            "Comma-separated effective channel group ids "
            "(the override's group wins when set)."
        ),
    )
    # The rest_framework BooleanFilter, not django_filters.BooleanFilter: its
    # BooleanWidget lowercases the query value and accepts 1/0, where the plain
    # filter's NullBooleanSelect drops anything but true/True/false/False.
    auto_created = BooleanFilter(
        help_text=(
            "True for channels created by M3U auto channel sync, false for "
            "manually created ones. Accepts true/false and 1/0; any other "
            "value skips this filter instead of rejecting the request."
        )
    )
    epg = EPGFilter(
        help_text=(
            "Comma-separated exact EPG source names. "
            "Use null for channels with no effective EPG."
        )
    )

    class Meta:
        model = Channel
        fields = [
            "name",
            "channel_group",
            "channel_group_id",
            "auto_created",
            "epg",
        ]

    def filter_effective_name(self, queryset, name, value):
        return queryset.filter(
            effective_field_lookup_q("name", "icontains", value)
        )

    def filter_effective_channel_group(self, queryset, name, value):
        # Same comma-OR exact match OrInFilter did, on the effective group.
        query = Q()
        for val in value.split(","):
            query |= effective_related_name_lookup_q(
                "channel_group", val, lookup="exact"
            )
        return queryset.filter(query)

    def filter_effective_channel_group_id(self, queryset, name, value):
        # NumberInFilter passes a non-empty list. Same effective-value
        # semantics as filter_effective_channel_group, so filtering by id and
        # by name agree on an overridden channel.
        return queryset.filter(
            effective_field_lookup_q("channel_group_id", "in", value)
        )


class EffectiveChannelSearchFilter(SearchFilter):
    """Search the override-aware name and group name the Channels table shows."""

    def filter_queryset(self, request, queryset, view):
        search_terms = self.get_search_terms(request)
        if not search_terms:
            return queryset

        conditions = Q()
        for term in search_terms:
            conditions &= (
                effective_field_lookup_q("name", "icontains", term)
                | effective_related_name_lookup_q("channel_group", term)
            )
        return queryset.filter(conditions)


class EffectiveChannelOrderingFilter(OrderingFilter):
    """
    Sort by the override-aware value for fields a ChannelOverride can set.

    The Channels table displays the override when one exists, so ordering
    by the raw Channel column leaves overridden rows looking out of order.
    Clients keep sending the existing ordering keys; each maps to a
    query-only alias (never selected) that coalesces override over channel.
    """

    # ordering key -> (alias name, Coalesce args)
    EFFECTIVE_ORDER_MAP = {
        "channel_number": ("sort_channel_number", ("override__channel_number", "channel_number")),
        "name": ("sort_name", ("override__name", "name")),
        "channel_group__name": (
            "sort_channel_group_name",
            ("override__channel_group__name", "channel_group__name"),
        ),
        "epg_data__name": (
            "sort_epg_data_name",
            ("override__epg_data__name", "epg_data__name"),
        ),
    }

    def filter_queryset(self, request, queryset, view):
        ordering = self.get_ordering(request, queryset, view)
        if not ordering:
            return queryset

        aliases = {}
        terms = []
        for term in ordering:
            prefix = "-" if term.startswith("-") else ""
            field = term.lstrip("-")
            if field == "group_order":
                number_alias, number_coalesce = self.EFFECTIVE_ORDER_MAP["channel_number"]
                _, group_name_coalesce = self.EFFECTIVE_ORDER_MAP["channel_group__name"]
                aliases.update(
                    group_rank=Case(
                        When(
                            override__channel_group_id__isnull=False,
                            then=F("override__channel_group__sort_order"),
                        ),
                        default=F("channel_group__sort_order"),
                        output_field=IntegerField(),
                    ),
                    # Fall back to case-insensitive A-Z group name when no custom
                    # sort_order is set. Ungrouped channels evaluate to NULL and
                    # always sort after groups.
                    group_name_lower=Lower(Coalesce(*group_name_coalesce)),
                    effective_group_id=Coalesce(
                        "override__channel_group_id", "channel_group_id"
                    ),
                    **{number_alias: Coalesce(*number_coalesce)},
                )
                direction = (
                    lambda expr: expr.desc(nulls_last=True)
                    if prefix
                    else expr.asc(nulls_last=True)
                )
                terms.extend([
                    direction(F("group_rank")),
                    direction(F("group_name_lower")),
                    direction(F("effective_group_id")),
                    F(number_alias).asc(nulls_last=True),
                    "pk",
                ])
                break
            mapped = self.EFFECTIVE_ORDER_MAP.get(field)
            if mapped:
                alias, coalesce_args = mapped
                aliases[alias] = Coalesce(*coalesce_args)
                field = alias
            terms.append(f"{prefix}{field}")

        if aliases:
            queryset = queryset.alias(**aliases)
        return queryset.order_by(*terms)


class ChannelViewSet(viewsets.ModelViewSet):
    queryset = Channel.objects.all()
    serializer_class = ChannelSerializer
    pagination_class = ChannelPagination

    filter_backends = [
        DjangoFilterBackend,
        EffectiveChannelSearchFilter,
        EffectiveChannelOrderingFilter,
    ]
    filterset_class = ChannelFilter
    ordering_fields = [
        "channel_number", "name", "channel_group__name", "epg_data__name",
        "group_order",
    ]
    ordering = ["-channel_number"]

    def create(self, request, *args, **kwargs):
        """Override create to handle channel profile membership"""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            channel = serializer.save()

            # Handle channel profile membership
            # Semantics:
            # - Omitted (None): add to ALL profiles (backward compatible default)
            # - Empty array []: add to NO profiles
            # - Sentinel [0] or 0: add to ALL profiles (explicit)
            # - [1,2,...]: add to specified profile IDs only
            channel_profile_ids = request.data.get("channel_profile_ids")
            if channel_profile_ids is not None:
                # Normalize single ID to array
                if not isinstance(channel_profile_ids, list):
                    channel_profile_ids = [channel_profile_ids]

            # Determine action based on semantics
            if channel_profile_ids is None:
                # Omitted -> add to all profiles (backward compatible)
                profiles = ChannelProfile.objects.all()
                ChannelProfileMembership.objects.bulk_create([
                    ChannelProfileMembership(channel_profile=profile, channel=channel, enabled=True)
                    for profile in profiles
                ])
            elif isinstance(channel_profile_ids, list) and len(channel_profile_ids) == 0:
                # Empty array -> add to no profiles
                pass
            elif isinstance(channel_profile_ids, list) and 0 in channel_profile_ids:
                # Sentinel 0 -> add to all profiles (explicit)
                profiles = ChannelProfile.objects.all()
                ChannelProfileMembership.objects.bulk_create([
                    ChannelProfileMembership(channel_profile=profile, channel=channel, enabled=True)
                    for profile in profiles
                ])
            else:
                # Specific profile IDs
                try:
                    channel_profiles = ChannelProfile.objects.filter(id__in=channel_profile_ids)
                    if len(channel_profiles) != len(channel_profile_ids):
                        missing_ids = set(channel_profile_ids) - set(channel_profiles.values_list('id', flat=True))
                        return Response(
                            {"error": f"Channel profiles with IDs {list(missing_ids)} not found"},
                            status=status.HTTP_400_BAD_REQUEST,
                        )

                    ChannelProfileMembership.objects.bulk_create([
                        ChannelProfileMembership(
                            channel_profile=profile,
                            channel=channel,
                            enabled=True
                        )
                        for profile in channel_profiles
                    ])
                except Exception as e:
                    return Response(
                        {"error": f"Error creating profile memberships: {str(e)}"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    def destroy(self, request, *args, **kwargs):
        """Delete a channel. Optionally stop an active proxy session first.

        Query param ``stop_stream`` (default false): when true, stop the live
        proxy session *before* the DB delete (outside the delete atomic) so
        playback ends with the channel row. When false, an in-progress stream
        keeps playing until stopped from Stats or the client disconnects.
        """
        instance = self.get_object()
        stop_stream = _parse_request_bool(request.query_params.get("stop_stream"))
        if stop_stream:
            # Stop before super().destroy() so teardown is not inside the
            # collector's transaction.atomic.
            _stop_proxy_sessions_for_channel_ids([instance.id])
        return super().destroy(request, *args, **kwargs)

    def get_permissions(self):
        return permissions_for_action(self)

    def get_queryset(self):
        # get_ids and summary only need the filter conditions, not the full
        # object graph. Skipping the select_related joins and the channelstream
        # prefetch for those actions cuts their DB cost significantly.
        action = getattr(self, "action", None)
        qs = super().get_queryset()

        if action not in ("get_ids", "summary"):
            qs = qs.select_related(
                "channel_group",
                "logo",
                "epg_data",
                "stream_profile",
                "override",
                "auto_created_by",
            ).prefetch_related(
                # Default-attr prefetch shares the cache with M2M writes;
                # a named `to_attr` would isolate it and trigger N+1.
                # Stream ids and include_streams both read this cache, so a
                # second prefetch of the streams M2M would load the same rows.
                Prefetch(
                    "channelstream_set",
                    queryset=ChannelStream.objects.select_related(
                        "stream__m3u_account"
                    ).order_by("order"),
                ),
            )

        filters = {}
        q_filters = Q()

        channel_profile_id = self.request.query_params.get("channel_profile_id")
        if channel_profile_id is not None and (
            channel_profile_id == "" or str(channel_profile_id).lower() == "all"
        ):
            channel_profile_id = None
        show_disabled_param = self.request.query_params.get("show_disabled", None)
        only_streamless = self.request.query_params.get("only_streamless", None)
        only_stale = self.request.query_params.get("only_stale", None)
        only_has_overrides = self.request.query_params.get("only_has_overrides", None)
        only_catchup = self.request.query_params.get("only_catchup", None)
        only_radio = self.request.query_params.get("only_radio", None)
        visibility_filter = self.request.query_params.get("visibility_filter", "active")

        if channel_profile_id:
            try:
                profile_id_int = int(channel_profile_id)
            except (ValueError, TypeError):
                # Ignore invalid profile id values
                profile_id_int = None

            if profile_id_int is not None:
                # A user limited to assigned profiles can only scope to one of them.
                if not user_may_use_profile(self.request.user, profile_id_int):
                    return qs.none()

                if show_disabled_param is None:
                    # Show only enabled channels: channels that have a membership
                    # record for this profile with enabled=True
                    # Default is DISABLED (channels without membership are hidden)
                    filters["channelprofilemembership__channel_profile_id"] = profile_id_int
                    filters["channelprofilemembership__enabled"] = True
                # With show_disabled there is no explicit-profile filter. The
                # user's own profile scoping below still applies.

        if only_streamless:
            q_filters &= Q(streams__isnull=True)
        if only_stale:
            # Filter channels that have at least one related stream marked as stale
            q_filters &= Q(streams__is_stale=True)
        if only_has_overrides:
            q_filters &= Q(override__isnull=False)
        if only_catchup:
            q_filters &= Q(is_catchup=True)
        if only_radio:
            # Effective value: the override wins when set.
            q_filters &= Q(override__is_radio=True) | Q(
                override__is_radio__isnull=True, is_radio=True
            )

        # The hidden-from-output filter applies to list-style reads only;
        # retrieve / update / delete must still reach a hidden channel by id so
        # the frontend can unhide. Summary powers the TV Guide and follows
        # the same hidden semantic as downstream clients.
        if self.action in ("list", "get_ids", "summary"):
            if visibility_filter == "hidden":
                q_filters &= Q(hidden_from_output=True)
            elif visibility_filter != "all":
                q_filters &= Q(hidden_from_output=False)

        if filters:
            qs = qs.filter(**filters)
        if q_filters:
            qs = qs.filter(q_filters)

        # Level, adult preference, and assigned profiles apply to every action,
        # lookups by id included. Admins are never restricted.
        qs = channels_queryset_for_user(qs, self.request.user)

        # DISTINCT when a join (explicit profile filter or stale streams) can
        # duplicate channel rows. The shared Exists profile filter does not.
        if channel_profile_id or only_stale:
            return qs.distinct()
        return qs

    def get_serializer_context(self):
        context = super().get_serializer_context()
        include_streams = (
            self.request.query_params.get("include_streams", "false") == "true"
        )
        context["include_streams"] = include_streams
        # source_stream is only needed by the channel edit form. For get_ids
        # and summary the channelstream_set prefetch is skipped entirely, so
        # source_stream cannot be computed without hitting the DB per channel.
        # For list and write/retrieve paths the prefetch is present, so we
        # can populate it from memory without extra queries.
        context["include_source_stream"] = action not in (
            "get_ids", "summary"
        ) if (action := getattr(self, "action", None)) else False
        return context

    @extend_schema(
        methods=["PATCH"],
        description=(
            "Bulk edit multiple channels in a single request. "
            "Accepts a JSON array of channel update objects. Each object must include `id` (the channel's primary key). "
            "All other fields are optional and support partial updates. "
            "The `streams` field accepts a list of stream IDs and will replace the channel's current stream assignments. "
            "All updates are validated before any changes are applied and executed in a single database transaction."
        ),
        request=inline_serializer(
            name="ChannelBulkEditRequest",
            fields={
                "id": serializers.IntegerField(help_text="ID of the channel to update (required)."),
                "name": serializers.CharField(required=False),
                "channel_number": serializers.FloatField(required=False),
                "channel_group_id": serializers.IntegerField(required=False, allow_null=True),
                "streams": serializers.ListField(
                    child=serializers.IntegerField(),
                    required=False,
                    help_text="List of stream IDs to assign to this channel (replaces existing assignments).",
                ),
                "stream_profile_id": serializers.IntegerField(required=False, allow_null=True),
                "logo_id": serializers.IntegerField(required=False, allow_null=True),
                "tvg_id": serializers.CharField(required=False, allow_blank=True),
                "tvc_guide_stationid": serializers.CharField(required=False, allow_blank=True),
                "epg_data_id": serializers.IntegerField(required=False, allow_null=True),
                "user_level": serializers.IntegerField(required=False),
                "is_adult": serializers.BooleanField(required=False),
            },
            many=True,
        ),
        responses={
            200: inline_serializer(
                name="ChannelBulkEditResponse",
                fields={
                    "message": serializers.CharField(),
                    "channels": ChannelSerializer(many=True),
                },
            ),
            400: inline_serializer(
                name="ChannelBulkEditErrorResponse",
                fields={
                    "errors": serializers.ListField(child=serializers.DictField()),
                },
            ),
        },
    )
    @action(detail=False, methods=["patch"], url_path="edit/bulk", permission_classes=[IsAdmin])
    def edit_bulk(self, request):
        """
        Bulk edit channels efficiently.
        Validates all updates first, then applies in a single transaction.
        """
        data = request.data
        if not isinstance(data, list):
            return Response(
                {"error": "Expected a list of channel updates"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Extract IDs and validate presence
        channel_updates = {}
        missing_ids = []

        for i, channel_data in enumerate(data):
            channel_id = channel_data.get("id")
            if not channel_id:
                missing_ids.append(f"Item {i}: Channel ID is required")
            else:
                channel_updates[channel_id] = channel_data

        if missing_ids:
            return Response(
                {"errors": missing_ids},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Fetch all channels at once (one query)
        channels_dict = {
            c.id: c for c in Channel.objects.filter(id__in=channel_updates.keys())
        }

        # Validate and prepare updates
        validated_updates = []
        errors = []

        for channel_id, channel_data in channel_updates.items():
            channel = channels_dict.get(channel_id)

            if not channel:
                errors.append({
                    "channel_id": channel_id,
                    "error": "Channel not found"
                })
                continue

            # Handle channel_group_id conversion
            if 'channel_group_id' in channel_data:
                group_id = channel_data['channel_group_id']
                if group_id is not None:
                    try:
                        channel_data['channel_group_id'] = int(group_id)
                    except (ValueError, TypeError):
                        channel_data['channel_group_id'] = None

            # Validate with serializer
            serializer = ChannelSerializer(
                channel, data=channel_data, partial=True
            )

            if serializer.is_valid():
                validated_updates.append((channel, serializer.validated_data))
            else:
                errors.append({
                    "channel_id": channel_id,
                    "errors": serializer.errors
                })

        if errors:
            return Response(
                {"errors": errors, "updated_count": len(validated_updates)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Capture override intent from the raw payload: presence of the
        # key distinguishes "no change" from explicit null ("clear"),
        # which `validated_data` would collapse.
        override_intents = {}
        for channel_data in data:
            if "override" in channel_data:
                cid = channel_data.get("id")
                override_intents[cid] = channel_data["override"]

        # Capture hide / unhide transitions before setattr overwrites
        # the in-memory channels. bulk_update skips post_save, so the
        # compact-mode assign / release runs explicitly below.
        unhide_transition_ids = [
            channel.id
            for channel, validated_data in validated_updates
            if validated_data.get("hidden_from_output") is False
            and channel.hidden_from_output is True
        ]
        hide_transition_candidates = [
            channel
            for channel, validated_data in validated_updates
            if validated_data.get("hidden_from_output") is True
            and channel.hidden_from_output is False
            and channel.channel_number is not None
            and channel.auto_created
            and channel.auto_created_by_id
        ]

        # Apply all updates in a transaction
        with transaction.atomic():
            streams_updates = []
            manual_groups_to_mark = set()
            for channel, validated_data in validated_updates:
                # Streams (M2M) and override (reverse OneToOne) cannot
                # ride the setattr loop; handle each separately below.
                streams = validated_data.pop("streams", None)
                if streams is not None:
                    streams_updates.append((channel, streams))
                validated_data.pop("override", None)
                if (
                    not channel.auto_created
                    and validated_data.get("channel_group") is not None
                ):
                    manual_groups_to_mark.add(validated_data["channel_group"])
                for key, value in validated_data.items():
                    setattr(channel, key, value)

            # Single bulk_update query instead of individual saves
            channels_to_update = [channel for channel, _ in validated_updates]
            if channels_to_update:
                # Collect all unique field names from all updates (streams already popped)
                all_fields = set()
                for _, validated_data in validated_updates:
                    all_fields.update(validated_data.keys())

                # Only call bulk_update if there are non-M2M fields to update
                if all_fields:
                    Channel.objects.bulk_update(
                        channels_to_update,
                        fields=list(all_fields),
                        batch_size=100
                    )

            for group in manual_groups_to_mark:
                try:
                    ChannelGroup.objects.mark_custom(group)
                except M3UAccount.DoesNotExist:
                    # The locked account is created by a data migration and
                    # can be absent from isolated test fixtures.
                    continue

            # On unhide under compact mode, assign a number so the
            # channel is immediately addressable by clients.
            if unhide_transition_ids:
                from .compact_numbering import (
                    assign_compact_numbers_for_channels,
                )
                assign_compact_numbers_for_channels(unhide_transition_ids)

            # On hide under compact mode, release the channel_number
            # so the slot is reused. The bulk path bypasses the
            # post_save signal that handles single-row hides.
            if hide_transition_candidates:
                from .compact_numbering import (
                    get_group_relation_for_channel,
                    is_compact_group,
                )
                ids_to_release = []
                for ch in hide_transition_candidates:
                    relation = get_group_relation_for_channel(ch)
                    if relation and is_compact_group(relation):
                        ids_to_release.append(ch.id)
                if ids_to_release:
                    Channel.objects.filter(id__in=ids_to_release).update(
                        channel_number=None
                    )
                    # Refresh in-memory copies so the response shape
                    # reflects the cleared numbers.
                    for ch in channels_to_update:
                        if ch.id in ids_to_release:
                            ch.channel_number = None

            # Override (reverse OneToOne) needs a separate write path.
            if override_intents:
                from apps.channels.models import ChannelOverride
                from apps.channels.managers import OVERRIDABLE_FIELDS
                override_fields = OVERRIDABLE_FIELDS
                # Block override mutations on manual channels. Mixed
                # selections with override:null are tolerated because
                # clearing a non-existent row is a no-op.
                manual_with_override = []
                for channel, _ in validated_updates:
                    if channel.id not in override_intents:
                        continue
                    intent = override_intents[channel.id]
                    if (
                        intent is not None
                        and intent != {}
                        and not channel.auto_created
                    ):
                        manual_with_override.append(channel.id)
                if manual_with_override:
                    return Response(
                        {
                            "errors": [
                                {
                                    "channel_id": cid,
                                    "error": (
                                        "Cannot set override on a manual channel; "
                                        "overrides only apply to auto-created channels."
                                    ),
                                }
                                for cid in manual_with_override
                            ]
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                channels_to_clear = []
                overrides_to_upsert = []
                for channel, _ in validated_updates:
                    if channel.id not in override_intents:
                        continue
                    intent = override_intents[channel.id]
                    if intent is None:
                        channels_to_clear.append(channel.id)
                    elif intent == {}:
                        # Empty dict means no override intent; treat as no-op.
                        continue
                    else:
                        defaults = {
                            f: intent.get(f)
                            for f in override_fields
                            if f in intent
                        }
                        # Coerce FK aliases (logo, channel_group, ...) to
                        # the *_id columns ChannelOverride actually stores.
                        for raw, mapped in (
                            ("logo", "logo_id"),
                            ("channel_group", "channel_group_id"),
                            ("epg_data", "epg_data_id"),
                            ("stream_profile", "stream_profile_id"),
                        ):
                            if raw in intent and mapped not in defaults:
                                val = intent[raw]
                                defaults[mapped] = (
                                    val.id if hasattr(val, "id") else val
                                )
                        overrides_to_upsert.append((channel.id, defaults))

                if channels_to_clear:
                    ChannelOverride.objects.filter(
                        channel_id__in=channels_to_clear
                    ).delete()

                # Bulk upsert keeps a 1000-channel batch to two
                # statements (one INSERT, one UPDATE) instead of the
                # per-row SELECT + INSERT-or-UPDATE that update_or_create
                # would generate.
                if overrides_to_upsert:
                    existing_overrides = {
                        o.channel_id: o
                        for o in ChannelOverride.objects.filter(
                            channel_id__in=[
                                cid for cid, _ in overrides_to_upsert
                            ]
                        )
                    }
                    to_create = []
                    to_update = []
                    update_field_set = set()
                    changed_override_epg_ids = set()
                    override_epg_assignment_changed = False
                    for channel_id, defaults in overrides_to_upsert:
                        existing = existing_overrides.get(channel_id)
                        if existing:
                            if "epg_data_id" in defaults:
                                new_epg_id = defaults.get("epg_data_id")
                                if new_epg_id != existing.epg_data_id:
                                    override_epg_assignment_changed = True
                                    if new_epg_id:
                                        changed_override_epg_ids.add(new_epg_id)
                            for f, v in defaults.items():
                                setattr(existing, f, v)
                                update_field_set.add(f)
                            to_update.append(existing)
                        else:
                            new_epg_id = defaults.get("epg_data_id")
                            if new_epg_id:
                                override_epg_assignment_changed = True
                                changed_override_epg_ids.add(new_epg_id)
                            to_create.append(
                                ChannelOverride(
                                    channel_id=channel_id, **defaults
                                )
                            )
                    if to_update:
                        ChannelOverride.objects.bulk_update(
                            to_update,
                            fields=list(update_field_set),
                            batch_size=200,
                        )
                    if to_create:
                        ChannelOverride.objects.bulk_create(
                            to_create, batch_size=200
                        )

                    # bulk_* bypasses post_save: drop XMLTV chunk cache and
                    # queue programme import for newly assigned override EPG.
                    if override_epg_assignment_changed:
                        from apps.output.streaming_chunk_cache import (
                            invalidate_epg_chunk_cache,
                        )
                        invalidate_epg_chunk_cache()
                    if changed_override_epg_ids:
                        from apps.epg.tasks import (
                            dispatch_program_refresh_for_epg_ids,
                        )
                        dispatch_program_refresh_for_epg_ids(
                            changed_override_epg_ids
                        )

                    # Drop override rows that ended up all-null; an empty
                    # override would falsely surface as active in the UI.
                    touched_ids = [cid for cid, _ in overrides_to_upsert]
                    empty_overrides = [
                        o for o in ChannelOverride.objects.filter(
                            channel_id__in=touched_ids
                        )
                        if not o.has_any_override()
                    ]
                    if empty_overrides:
                        ChannelOverride.objects.filter(
                            id__in=[o.id for o in empty_overrides]
                        ).delete()

                # Queryset writes leave the reverse-OneToOne cache stale;
                # clear it so the serializer reads the new override state.
                touched_channel_ids = {cid for cid, _ in overrides_to_upsert}
                touched_channel_ids.update(channels_to_clear)
                if touched_channel_ids:
                    for channel, _ in validated_updates:
                        if channel.id not in touched_channel_ids:
                            continue
                        try:
                            channel._state.fields_cache.pop("override", None)
                        except AttributeError:
                            pass
                        if hasattr(channel, "_channel_override_cache"):
                            delattr(channel, "_channel_override_cache")

            # Handle streams M2M updates separately
            for channel, streams in streams_updates:
                normalized_ids = [
                    stream.id if hasattr(stream, "id") else stream for stream in streams
                ]
                current_links = {
                    cs.stream_id: cs for cs in channel.channelstream_set.all()
                }
                existing_ids = set(current_links.keys())
                new_ids = set(normalized_ids)

                to_remove = existing_ids - new_ids
                if to_remove:
                    channel.channelstream_set.filter(stream_id__in=to_remove).delete()

                to_update = []
                for order, stream_id in enumerate(normalized_ids):
                    if stream_id in current_links:
                        cs = current_links[stream_id]
                        if cs.order != order:
                            cs.order = order
                            to_update.append(cs)
                    else:
                        ChannelStream.objects.create(
                            channel=channel, stream_id=stream_id, order=order
                        )

                if to_update:
                    ChannelStream.objects.bulk_update(to_update, ["order"])

        # Return the updated objects (already in memory)
        serialized_channels = ChannelSerializer(
            [channel for channel, _ in validated_updates],
            many=True,
            context=self.get_serializer_context()
        ).data

        return Response({
            "message": f"Successfully updated {len(validated_updates)} channels",
            "channels": serialized_channels
        })

    @extend_schema(
        methods=["POST"],
        description=(
            "Bulk rename channel names using a regex find/replace executed server-side. "
            "Accepts JavaScript-style named groups (e.g., (?<name>...)) and converts them to Python syntax. "
            "Supports flags: 'i' (IGNORECASE). Replacement tokens like $1, $& and $<name> are translated to Python."
        ),
        request=inline_serializer(
            name="BulkRegexRenameRequest",
            fields={
                "channel_ids": serializers.ListField(child=serializers.IntegerField()),
                "find": serializers.CharField(),
                "replace": serializers.CharField(required=False, allow_blank=True),
                "flags": serializers.CharField(required=False, allow_blank=True),
            },
        ),
    )
    @action(detail=False, methods=["post"], url_path="edit/bulk-regex", permission_classes=[IsAdmin])
    def bulk_regex_rename(self, request):
        """
        Efficiently apply a regex find/replace to the `name` field of multiple channels.
        """
        import regex as re

        channel_ids = request.data.get("channel_ids", [])
        pattern = request.data.get("find", "")
        replace = request.data.get("replace", "")
        flags_str = request.data.get("flags", "") or ""

        if not isinstance(channel_ids, list) or len(channel_ids) == 0:
            return Response({"error": "channel_ids must be a non-empty list"}, status=status.HTTP_400_BAD_REQUEST)
        if not isinstance(pattern, str) or pattern.strip() == "":
            return Response({"error": "find (regex pattern) is required"}, status=status.HTTP_400_BAD_REQUEST)
        if not isinstance(replace, str):
            return Response({"error": "replace must be a string"}, status=status.HTTP_400_BAD_REQUEST)

        # Convert JS-style named groups to Python (?<name>...) -> (?P<name>...)
        try:
            converted_pattern = re.sub(r"\(\?<([^>]+)>", r"(?P<\1>", pattern)
        except Exception as e:
            return Response({"error": f"Failed to normalize pattern: {e}"}, status=status.HTTP_400_BAD_REQUEST)

        # Compile flags
        re_flags = 0
        if "i" in flags_str:
            re_flags |= re.IGNORECASE
        # Note: 'g' (global) is the default behavior of re.sub; no action needed.

        # Translate common JS replacement tokens to Python
        def translate_js_replacement(rep: str) -> str:
            # $$ -> $
            rep = rep.replace("$$", "$")
            # $& -> \g<0>
            rep = rep.replace("$&", r"\g<0>")
            # $<name> -> \g<name>
            rep = re.sub(r"\$<([A-Za-z_][A-Za-z0-9_]*)>", r"\\g<\1>", rep)
            # $1 -> \g<1>, $2 -> \g<2>, etc.
            rep = re.sub(r"\$(\d+)", r"\\g<\1>", rep)
            return rep

        try:
            replacement_py = translate_js_replacement(replace)
            compiled = re.compile(converted_pattern, flags=re_flags)
        except Exception as e:
            return Response({"error": f"Invalid regex pattern: {e}"}, status=status.HTTP_400_BAD_REQUEST)

        # Fetch channels in one query
        channels = list(Channel.objects.filter(id__in=channel_ids))
        if not channels:
            return Response({"error": "No matching channels found for provided IDs"}, status=status.HTTP_404_NOT_FOUND)

        changed = []
        for ch in channels:
            current = ch.name or ""
            try:
                new_name = compiled.sub(replacement_py, current)
            except Exception as e:
                # Skip problematic replacements but continue processing others
                logger.warning(f"Regex replacement failed for channel {ch.id}: {e}")
                continue

            # Only update if name actually changes and remains non-empty
            if new_name != current and new_name.strip():
                ch.name = new_name
                changed.append(ch)

        # Apply updates in bulk
        updated_count = 0
        if changed:
            with transaction.atomic():
                Channel.objects.bulk_update(changed, fields=["name"], batch_size=100)
                updated_count = len(changed)

        return Response({
            "success": True,
            "updated_count": updated_count,
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=["post"], url_path="set-names-from-epg", permission_classes=[IsAdmin])
    def set_names_from_epg(self, request):
        """
        Trigger a Celery task to set channel names from EPG data
        """
        from .tasks import set_channels_names_from_epg

        data = request.data
        channel_ids = data.get("channel_ids", [])

        if not channel_ids:
            return Response(
                {"error": "channel_ids is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not isinstance(channel_ids, list):
            return Response(
                {"error": "channel_ids must be a list"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Start the Celery task
        task = set_channels_names_from_epg.delay(channel_ids)

        return Response({
            "message": f"Started EPG name setting task for {len(channel_ids)} channels",
            "task_id": task.id,
            "channel_count": len(channel_ids)
        })

    @action(detail=False, methods=["post"], url_path="set-logos-from-epg", permission_classes=[IsAdmin])
    def set_logos_from_epg(self, request):
        """
        Trigger a Celery task to set channel logos from EPG data.
        Provide channel_ids or epg_source_id (not both).
        """
        from .tasks import set_channels_logos_from_epg

        data = request.data
        channel_ids = data.get("channel_ids")
        epg_source_id = data.get("epg_source_id")

        if channel_ids and epg_source_id:
            return Response(
                {"error": "Provide either channel_ids or epg_source_id, not both"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not channel_ids and not epg_source_id:
            return Response(
                {"error": "channel_ids or epg_source_id is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if channel_ids is not None:
            if not isinstance(channel_ids, list):
                return Response(
                    {"error": "channel_ids must be a list"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not channel_ids:
                return Response(
                    {"error": "channel_ids cannot be empty"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            task = set_channels_logos_from_epg.delay(channel_ids=channel_ids)
            channel_count = len(channel_ids)
        else:
            from .utils import channels_with_epg_icon_queryset

            task = set_channels_logos_from_epg.delay(epg_source_id=epg_source_id)
            channel_count = channels_with_epg_icon_queryset(
                epg_source_id=epg_source_id,
            ).count()

        return Response({
            "message": f"Started EPG logo setting task for {channel_count} channels",
            "task_id": task.id,
            "channel_count": channel_count,
        })

    @action(detail=False, methods=["post"], url_path="set-tvg-ids-from-epg", permission_classes=[IsAdmin])
    def set_tvg_ids_from_epg(self, request):
        """
        Trigger a Celery task to set channel TVG-IDs from EPG data
        """
        from .tasks import set_channels_tvg_ids_from_epg

        data = request.data
        channel_ids = data.get("channel_ids", [])

        if not channel_ids:
            return Response(
                {"error": "channel_ids is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not isinstance(channel_ids, list):
            return Response(
                {"error": "channel_ids must be a list"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Start the Celery task
        task = set_channels_tvg_ids_from_epg.delay(channel_ids)

        return Response({
            "message": f"Started EPG TVG-ID setting task for {len(channel_ids)} channels",
            "task_id": task.id,
            "channel_count": len(channel_ids)
        })

    @action(detail=False, methods=["get"], url_path="ids", permission_classes=[IsStandardUser])
    def get_ids(self, request, *args, **kwargs):
        # Get the filtered queryset
        queryset = self.get_queryset()

        # Apply filtering, search, and ordering
        queryset = self.filter_queryset(queryset)

        # Return only the IDs from the queryset
        channel_ids = queryset.values_list("id", flat=True)

        # JsonResponse skips DRF's renderer pipeline for a flat int list.
        return JsonResponse(list(channel_ids), safe=False)

    @action(detail=False, methods=["get"], url_path="summary", permission_classes=[IsStandardUser])
    def summary(self, request, *args, **kwargs):
        """Return a lightweight list of channels with only the fields needed by the TV Guide.

        The TV Guide is a downstream output surface like HDHR / M3U / EPG /
        XC and must reflect the user's overrides. Effective values are
        coalesced at the SQL layer; the annotated columns are renamed
        back to the raw field names on the way out so the response
        shape stays unchanged for the frontend.
        """
        queryset = with_effective_values(
            self.filter_queryset(self.get_queryset())
        )
        return JsonResponse(
            [
                {
                    "id": row["id"],
                    "uuid": row["uuid"],
                    "name": row["effective_name"],
                    "logo_id": row["effective_logo_id"],
                    "channel_number": row["effective_channel_number"],
                    "epg_data_id": row["effective_epg_data_id"],
                    "channel_group_id": row["effective_channel_group_id"],
                }
                for row in queryset.values(
                    "id",
                    "uuid",
                    "effective_name",
                    "effective_logo_id",
                    "effective_channel_number",
                    "effective_epg_data_id",
                    "effective_channel_group_id",
                )
            ],
            safe=False,
        )

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="start",
                type=OpenApiTypes.NUMBER,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Inclusive lower bound of the range to scan.",
            ),
            OpenApiParameter(
                name="end",
                type=OpenApiTypes.NUMBER,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Inclusive upper bound. If omitted or equal to start, "
                    "behaves as a single-number lookup."
                ),
            ),
        ],
        responses={
            200: inline_serializer(
                name="ChannelsInRangeResponse",
                fields={
                    "occupants": serializers.ListField(
                        child=serializers.DictField()
                    )
                },
            )
        },
        description=(
            "Returns the channels (including those whose effective number is "
            "set via override) currently occupying numbers within the given "
            "range. Used by the group settings form to surface inline range "
            "conflict warnings. Capped at 50 entries to bound the response "
            "payload; the frontend only needs to know whether any conflicts "
            "exist after filtering, not the entire list."
        ),
    )
    # filter_backends=[]: this action builds its own number-range queryset and
    # never calls filter_queryset, so ChannelFilter must not be advertised here.
    @action(
        detail=False,
        methods=["get"],
        url_path="numbers-in-range",
        permission_classes=[IsStandardUser],
        filter_backends=[],
    )
    def numbers_in_range(self, request, *args, **kwargs):
        raw_start = request.query_params.get("start")
        raw_end = request.query_params.get("end")
        if raw_start is None or raw_start == "":
            return Response({"occupants": []})
        try:
            start = float(raw_start)
        except (TypeError, ValueError):
            return Response(
                {"detail": "Invalid start value"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            end = float(raw_end) if raw_end not in (None, "") else start
        except (TypeError, ValueError):
            return Response(
                {"detail": "Invalid end value"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if end < start:
            start, end = end, start

        queryset = (
            with_effective_values(
                channels_queryset_for_user(Channel.objects.all(), request.user),
                select_related_fks=True,
            )
            .filter(
                effective_channel_number__gte=start,
                effective_channel_number__lte=end,
            )
            .order_by("effective_channel_number")[:50]
        )

        occupants = []
        for occupant in queryset:
            effective_group = getattr(
                occupant, "effective_channel_group_obj", None
            )
            group_name = (
                getattr(effective_group, "name", None)
                if effective_group is not None
                else None
            )
            effective_group_id = getattr(
                occupant, "effective_channel_group_id", None
            )
            override = getattr(occupant, "override", None)
            override_sets_number = bool(
                override is not None and override.channel_number is not None
            )
            occupants.append(
                {
                    "id": occupant.id,
                    "name": getattr(
                        occupant, "effective_name", occupant.name
                    ),
                    "channel_number": getattr(
                        occupant,
                        "effective_channel_number",
                        occupant.channel_number,
                    ),
                    "channel_group": group_name,
                    "channel_group_id": effective_group_id,
                    "auto_created": bool(occupant.auto_created),
                    "auto_created_by_account_id": (
                        occupant.auto_created_by_id
                        if occupant.auto_created_by_id
                        else None
                    ),
                    "has_channel_number_override": override_sets_number,
                }
            )

        return Response({"occupants": occupants})

    @extend_schema(
        methods=["POST"],
        description="Retrieve channels by a list of UUIDs using POST to avoid URL length limitations",
        request=inline_serializer(
            name="ChannelByUUIDsRequest",
            fields={
                "uuids": serializers.ListField(
                    child=serializers.CharField(),
                    help_text="List of channel UUIDs to retrieve",
                )
            },
        ),
        responses={200: ChannelSerializer(many=True)},
    )
    # filter_backends=[]: this action looks channels up by the posted uuids and
    # never calls filter_queryset, so ChannelFilter must not be advertised here.
    @action(
        detail=False,
        methods=["post"],
        url_path="by-uuids",
        permission_classes=[IsStandardUser],
        filter_backends=[],
    )
    def get_by_uuids(self, request, *args, **kwargs):
        uuids = request.data.get("uuids", [])
        if not isinstance(uuids, list):
            return Response(
                {"error": "uuids must be a list of strings"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        channels = channels_queryset_for_user(
            Channel.objects.filter(uuid__in=uuids), request.user
        )
        serializer = self.get_serializer(channels, many=True)
        return Response(serializer.data)

    @extend_schema(
        methods=["POST"],
        description="Auto-assign channel_number in bulk by an ordered list of channel IDs.",
        request=inline_serializer(
            name="AssignChannelsRequest",
            fields={
                "starting_number": serializers.FloatField(
                    help_text="Starting channel number to assign (can be decimal)",
                    required=False,
                ),
                "channel_ids": serializers.ListField(
                    child=serializers.IntegerField(),
                    help_text="Channel IDs to assign",
                ),
            },
        ),
    )
    @action(detail=False, methods=["post"], url_path="assign", permission_classes=[IsAdmin])
    def assign(self, request):
        with transaction.atomic():
            raw_ids = request.data.get("channel_ids", [])
            if not isinstance(raw_ids, list):
                return Response(
                    {"error": "channel_ids must be a list"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            channel_ids = []
            for cid in raw_ids:
                try:
                    channel_ids.append(int(cid))
                except (TypeError, ValueError):
                    return Response(
                        {"error": f"Invalid channel id: {cid!r}"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            # Ensure starting_number is processed as a float
            try:
                channel_num = float(request.data.get("starting_number", 1))
            except (ValueError, TypeError):
                channel_num = 1.0

            # Preserve request order; write through override for auto-synced
            # channels so assign changes what the UI actually shows.
            channels_by_id = {
                channel.id: channel
                for channel in Channel.objects.filter(
                    id__in=channel_ids
                ).select_related("override")
            }
            assignments = []
            for channel_id in channel_ids:
                channel = channels_by_id.get(channel_id)
                if channel is None:
                    continue
                assignments.append((channel, channel_num))
                channel_num += 1
            apply_effective_channel_numbers(assignments)

        return Response(
            {"message": "Channels have been auto-assigned!"}, status=status.HTTP_200_OK
        )

    @extend_schema(
        methods=["POST"],
        description=(
            "Create a new channel from an existing stream. "
            "If 'channel_number' is provided, it will be used (if available); "
            "otherwise, the next available channel number is assigned. "
            "If 'channel_profile_ids' is provided, the channel will only be added to those profiles. "
            "Accepts either a single ID or an array of IDs."
        ),
        request=inline_serializer(
            name="FromStreamRequest",
            fields={
                "stream_id": serializers.IntegerField(help_text="ID of the stream to link"),
                "channel_number": serializers.FloatField(
                    help_text="(Optional) Desired channel number. Must not be in use.",
                    required=False,
                ),
                "name": serializers.CharField(help_text="Desired channel name", required=False),
                "channel_profile_ids": serializers.ListField(
                    child=serializers.IntegerField(),
                    help_text="(Optional) Channel profile ID(s). Behavior: omitted = add to ALL profiles (default); empty array [] = add to NO profiles; [0] = add to ALL profiles (explicit); [1,2,...] = add only to specified profiles.",
                    required=False,
                ),
            },
        ),
        responses={201: ChannelSerializer()},
    )
    @action(detail=False, methods=["post"], url_path="from-stream", permission_classes=[IsAdmin])
    def from_stream(self, request):
        stream_id = request.data.get("stream_id")
        if not stream_id:
            return Response(
                {"error": "Missing stream_id"}, status=status.HTTP_400_BAD_REQUEST
            )
        stream = get_object_or_404(Stream, pk=stream_id)
        channel_group = stream.channel_group

        name = request.data.get("name")


        if name is None:
            name = stream.name

        # Check if client provided a channel_number; if not, use stream_chno or auto-assign
        channel_number = request.data.get("channel_number")

        if channel_number is None:
            # Channel number not provided by client, check stream's channel number or auto-assign
            if stream.stream_chno is not None:
                channel_number = stream.stream_chno
        elif channel_number == 0:
            # Special case: 0 means ignore provider numbers and auto-assign
            channel_number = None
        elif channel_number == -1:
            # Special case: -1 means assign the number after the current highest
            # (raw numbers and override pins both count).
            highest = max_reserved_channel_number()
            channel_number = (int(highest) + 1) if highest is not None else 1

        if channel_number is None:
            # Still None, auto-assign the next available channel number
            channel_number = Channel.get_next_available_channel_number()


        try:
            channel_number = float(channel_number)
        except ValueError:
            return Response(
                {"error": "channel_number must be an integer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Reserve both raw and override pins so we never hand out a number
        # that is already visible via ChannelOverride.
        if channel_number_is_reserved(channel_number):
            channel_number = Channel.get_next_available_channel_number(channel_number)
        # Get the tvc_guide_stationid from custom properties if it exists
        stream_custom_props = stream.custom_properties or {}
        tvc_guide_stationid = stream_custom_props.get("tvc-guide-stationid")

        channel_data = {
            "channel_number": channel_number,
            "name": name,
            "tvg_id": stream.tvg_id,
            "tvc_guide_stationid": tvc_guide_stationid,
            "streams": [stream_id],
            "is_adult": stream.is_adult,
            "is_radio": stream.is_radio,
        }

        # Only add channel_group_id if the stream has a channel group
        if channel_group:
            channel_data["channel_group_id"] = channel_group.id

        if stream.logo_url:
            # Import validation function
            from apps.channels.tasks import validate_logo_url
            validated_logo_url = validate_logo_url(stream.logo_url)
            if validated_logo_url:
                logo, _ = Logo.objects.get_or_create(
                    url=validated_logo_url, defaults={"name": stream.name or stream.tvg_id}
                )
                channel_data["logo_id"] = logo.id

        # Attempt to find an existing EPG entry with the same tvg-id
        if stream.tvg_id:
            epg = preferred_epg_data_queryset(
                EPGData.objects.filter(tvg_id=stream.tvg_id)
            ).first()
            if epg:
                channel_data["epg_data_id"] = epg.id

        serializer = self.get_serializer(data=channel_data)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            channel = serializer.save()
            channel.streams.add(stream)

            # Handle channel profile membership
            # Semantics:
            # - Omitted (None): add to ALL profiles (backward compatible default)
            # - Empty array []: add to NO profiles
            # - Sentinel [0] or 0: add to ALL profiles (explicit)
            # - [1,2,...]: add to specified profile IDs only
            channel_profile_ids = request.data.get("channel_profile_ids")
            if channel_profile_ids is not None:
                # Normalize single ID to array
                if not isinstance(channel_profile_ids, list):
                    channel_profile_ids = [channel_profile_ids]

            # Determine action based on semantics
            if channel_profile_ids is None:
                # Omitted -> add to all profiles (backward compatible)
                profiles = ChannelProfile.objects.all()
                ChannelProfileMembership.objects.bulk_create([
                    ChannelProfileMembership(channel_profile=profile, channel=channel, enabled=True)
                    for profile in profiles
                ])
            elif isinstance(channel_profile_ids, list) and len(channel_profile_ids) == 0:
                # Empty array -> add to no profiles
                pass
            elif isinstance(channel_profile_ids, list) and 0 in channel_profile_ids:
                # Sentinel 0 -> add to all profiles (explicit)
                profiles = ChannelProfile.objects.all()
                ChannelProfileMembership.objects.bulk_create([
                    ChannelProfileMembership(channel_profile=profile, channel=channel, enabled=True)
                    for profile in profiles
                ])
            else:
                # Specific profile IDs
                try:
                    channel_profiles = ChannelProfile.objects.filter(id__in=channel_profile_ids)
                    if len(channel_profiles) != len(channel_profile_ids):
                        missing_ids = set(channel_profile_ids) - set(channel_profiles.values_list('id', flat=True))
                        return Response(
                            {"error": f"Channel profiles with IDs {list(missing_ids)} not found"},
                            status=status.HTTP_400_BAD_REQUEST,
                        )

                    ChannelProfileMembership.objects.bulk_create([
                        ChannelProfileMembership(
                            channel_profile=profile,
                            channel=channel,
                            enabled=True
                        )
                        for profile in channel_profiles
                    ])
                except Exception as e:
                    return Response(
                        {"error": f"Error creating profile memberships: {str(e)}"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        # Send WebSocket notification for single channel creation
        from core.utils import send_websocket_update
        send_websocket_update('updates', 'update', {
            'type': 'channels_created',
            'count': 1,
            'channel_id': channel.id,
            'channel_name': channel.name,
            'channel_number': channel.channel_number
        })

        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @extend_schema(
        methods=["POST"],
        description=(
            "Asynchronously bulk create channels from stream IDs. "
            "Returns a task ID to track progress via WebSocket. "
            "This is the recommended approach for large bulk operations."
        ),
        request=inline_serializer(
            name="FromStreamBulkRequest",
            fields={
                "stream_ids": serializers.ListField(
                    child=serializers.IntegerField(),
                    help_text="List of stream IDs to create channels from"
                ),
                "channel_profile_ids": serializers.ListField(
                    child=serializers.IntegerField(),
                    help_text="(Optional) Channel profile ID(s). Behavior: omitted = add to ALL profiles (default); empty array [] = add to NO profiles; [0] = add to ALL profiles (explicit); [1,2,...] = add only to specified profiles.",
                    required=False,
                ),
                "starting_channel_number": serializers.IntegerField(
                    help_text="(Optional) Starting channel number mode: null=use provider numbers, 0=lowest available, other=start from specified number",
                    required=False,
                ),
            },
        ),
    )
    @action(detail=False, methods=["post"], url_path="from-stream/bulk", permission_classes=[IsAdmin])
    def from_stream_bulk(self, request):
        from .tasks import bulk_create_channels_from_streams

        stream_ids = request.data.get("stream_ids", [])
        channel_profile_ids = request.data.get("channel_profile_ids")
        starting_channel_number = request.data.get("starting_channel_number")

        if not stream_ids:
            return Response(
                {"error": "stream_ids is required and cannot be empty"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not isinstance(stream_ids, list):
            return Response(
                {"error": "stream_ids must be a list of integers"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Normalize channel_profile_ids to array if single ID provided
        if channel_profile_ids is not None:
            if not isinstance(channel_profile_ids, list):
                channel_profile_ids = [channel_profile_ids]

        # Start the async task
        task = bulk_create_channels_from_streams.delay(stream_ids, channel_profile_ids, starting_channel_number)

        return Response({
            "task_id": task.id,
            "message": f"Bulk channel creation task started for {len(stream_ids)} streams",
            "stream_count": len(stream_ids),
            "status": "started"
        }, status=status.HTTP_202_ACCEPTED)

    # ─────────────────────────────────────────────────────────
    # 6) EPG Fuzzy Matching
    # ─────────────────────────────────────────────────────────
    @extend_schema(
        methods=["POST"],
        description="Kick off a Celery task that tries to fuzzy-match channels with EPG data. If channel_ids are provided, only those channels will be processed.",
        request=inline_serializer(
            name="MatchEpgRequest",
            fields={
                'channel_ids': serializers.ListField(
                    child=serializers.IntegerField(),
                    help_text='List of channel IDs to process (includes channels that already have EPG). If empty or not provided, only channels without EPG are processed.',
                    required=False,
                )
            }
        ),
    )
    @action(detail=False, methods=["post"], url_path="match-epg", permission_classes=[IsAdmin])
    def match_epg(self, request):
        # Get channel IDs from request body if provided
        channel_ids = request.data.get('channel_ids', [])

        if channel_ids:
            # Process only selected channels
            from .tasks import match_selected_channels_epg
            match_selected_channels_epg.delay(channel_ids)
            message = f"EPG matching task initiated for {len(channel_ids)} selected channel(s)."
        else:
            # Process all channels without EPG (original behavior)
            match_epg_channels.delay()
            message = "EPG matching task initiated for all channels without EPG."

        return Response(
            {"message": message}, status=status.HTTP_202_ACCEPTED
        )

    @extend_schema(
        methods=["POST"],
        description="Try to auto-match this specific channel with EPG data.",
    )
    @action(detail=True, methods=["post"], url_path="match-epg", permission_classes=[IsAdmin])
    def match_channel_epg(self, request, pk=None):
        channel = self.get_object()

        match_single_channel_epg.delay(channel.id)
        return Response(
            {
                "message": f"EPG matching started for channel '{channel.name}'",
                "accepted": True,
                "channel_id": channel.id,
            },
            status=status.HTTP_202_ACCEPTED,
        )

    # ─────────────────────────────────────────────────────────
    # 7) Set EPG and Refresh
    # ─────────────────────────────────────────────────────────
    @extend_schema(
        methods=["POST"],
        description="Set EPG data for a channel and refresh program data",
        request=inline_serializer(
            name="SetEpgRequest",
            fields={
                "epg_data_id": serializers.IntegerField(help_text="EPG data ID to link")
            },
        ),
        responses={200: "EPG data linked and refresh triggered"},
    )
    @action(detail=True, methods=["post"], url_path="set-epg", permission_classes=[IsAdmin])
    def set_epg(self, request, pk=None):
        channel = self.get_object()
        epg_data_id = request.data.get("epg_data_id")

        # Handle removing EPG link
        if epg_data_id in (None, "", "0", 0):
            channel.epg_data = None
            channel.save(update_fields=["epg_data"])
            return Response(
                {"message": f"EPG data removed from channel {channel.name}"}
            )

        try:
            # Get the EPG data object
            from apps.epg.models import EPGData

            epg_data = EPGData.objects.get(pk=epg_data_id)

            # Set the EPG data and save. refresh_epg_programs (post_save) queues
            # parse_programs_for_tvg_id for non-dummy sources — no second dispatch here.
            channel.epg_data = epg_data
            channel.save(update_fields=["epg_data"])

            status_message = None
            if epg_data.epg_source.source_type != 'dummy':
                status_message = "EPG refresh queued"

            # Build response message
            message = f"EPG data set to {epg_data.tvg_id} for channel {channel.name}"
            if status_message:
                message += f". {status_message}"

            return Response(
                {
                    "message": message,
                    "channel": self.get_serializer(channel).data,
                    "task_status": status_message,
                }
            )
        except Exception as e:
            return Response({"error": str(e)}, status=400)

    @extend_schema(
        description=(
            "Reorder a channel by moving it after another channel (or to the start if insert_after_id is null). "
            "The channel will receive the next whole number after the target channel, and all subsequent "
            "channels will be renumbered accordingly."
        ),
        request=inline_serializer(
            name="ReorderChannelRequest",
            fields={
                "insert_after_id": serializers.IntegerField(
                    help_text="ID of the channel to insert after. Use null to move to the beginning.",
                    required=False,
                    allow_null=True,
                ),
            },
        ),
    )
    @action(detail=True, methods=["post"], url_path="reorder", permission_classes=[IsAdmin])
    def reorder(self, request, pk=None):
        """
        Reorder a channel by moving it after another channel (or to the start
        if insert_after_id is null). Operates on effective channel numbers so
        drag-reorder matches the override-aware table order, writing pins to
        ChannelOverride for auto-synced rows.
        """
        channel = self.get_object()
        insert_after_id = request.data.get("insert_after_id")

        with transaction.atomic():
            moved_row = effective_number_rows(
                Channel.objects.filter(pk=channel.pk)
            ).first()
            if moved_row is None:
                return Response(
                    {"error": "Channel not found"},
                    status=status.HTTP_404_NOT_FOUND,
                )
            old_number = moved_row["_eff"]

            if insert_after_id is None:
                desired_number = 1.0
            else:
                try:
                    target_row = effective_number_rows(
                        Channel.objects.filter(pk=insert_after_id)
                    ).first()
                except (TypeError, ValueError):
                    target_row = None
                if target_row is None:
                    return Response(
                        {"error": "Target channel not found"},
                        status=status.HTTP_404_NOT_FOUND,
                    )
                target_number = target_row["_eff"] or 0
                desired_number = float(int(target_number) + 1)

            if old_number is not None and float(old_number) == float(desired_number):
                return Response(
                    {
                        "message": (
                            f"Channel {channel.name} already at position "
                            f"{desired_number}"
                        ),
                        "channel": self.get_serializer(channel).data,
                    },
                    status=status.HTTP_200_OK,
                )

            # Shift the affected range with SQL F() updates on both the
            # channel and override tables (same cost class as the old
            # single-table UPDATE), then write only the moved channel's
            # new effective number through the override-aware helper.
            if old_number is None:
                shift_effective_channel_numbers(
                    exclude_channel_id=channel.pk,
                    delta=1,
                    gte=desired_number,
                )
                final_number = desired_number
            elif desired_number < old_number:
                shift_effective_channel_numbers(
                    exclude_channel_id=channel.pk,
                    delta=1,
                    gte=desired_number,
                    lt=old_number,
                )
                final_number = desired_number
            else:
                final_number = desired_number - 1
                if desired_number > old_number + 1:
                    shift_effective_channel_numbers(
                        exclude_channel_id=channel.pk,
                        delta=-1,
                        gt=old_number,
                        lt=desired_number,
                    )

            apply_effective_channel_numbers(
                [(channel_from_number_row(moved_row), final_number)]
            )

        channel.refresh_from_db()
        return Response(
            {
                "message": (
                    f"Channel {channel.name} moved to position {final_number}"
                ),
                "channel": self.get_serializer(channel).data,
            },
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        methods=["POST"],
        description="Associate multiple channels with EPG data without triggering a full refresh",
        request=inline_serializer(
            name="BatchSetEpgRequest",
            fields={
                "associations": serializers.ListField(
                    child=inline_serializer(
                        name="EpgAssociation",
                        fields={
                            "channel_id": serializers.IntegerField(),
                            "epg_data_id": serializers.IntegerField(
                                required=False,
                                allow_null=True,
                                help_text="EPG data ID to link. Pass null to remove EPG linkage.",
                            ),
                        },
                    ),
                )
            },
        ),
    )
    @action(detail=False, methods=["post"], url_path="batch-set-epg", permission_classes=[IsAdmin])
    def batch_set_epg(self, request):
        """Efficiently associate multiple channels with EPG data at once."""
        associations = request.data.get("associations", [])

        if not associations:
            return Response(
                {"error": "associations list is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Extract channel IDs upfront
        channel_updates = {}

        for assoc in associations:
            channel_id = assoc.get("channel_id")
            epg_data_id = assoc.get("epg_data_id")

            if not channel_id:
                continue

            channel_updates[channel_id] = epg_data_id

        # Batch fetch all channels (single query)
        channels_dict = {
            c.id: c for c in Channel.objects.filter(id__in=channel_updates.keys())
        }

        # Collect channels whose EPG assignment actually changes
        channels_to_update = []
        changed_epg_ids = set()
        for channel_id, epg_data_id in channel_updates.items():
            if channel_id not in channels_dict:
                logger.error(f"Channel with ID {channel_id} not found")
                continue

            channel = channels_dict[channel_id]
            if channel.epg_data_id == epg_data_id:
                continue

            channel.epg_data_id = epg_data_id
            channels_to_update.append(channel)
            if epg_data_id:
                changed_epg_ids.add(epg_data_id)

        # Bulk update all channels (single query)
        if channels_to_update:
            with transaction.atomic():
                Channel.objects.bulk_update(
                    channels_to_update,
                    fields=["epg_data_id"],
                    batch_size=100
                )

        channels_updated = len(channels_to_update)

        from apps.epg.tasks import dispatch_program_refresh_for_epg_ids

        programs_refreshed = dispatch_program_refresh_for_epg_ids(changed_epg_ids)

        return Response(
            {
                "success": True,
                "channels_updated": channels_updated,
                "programs_refreshed": programs_refreshed,
            }
        )


# ─────────────────────────────────────────────────────────
# 4) Bulk Delete Streams
# ─────────────────────────────────────────────────────────
class BulkDeleteStreamsAPIView(APIView):
    def get_permissions(self):
        return permissions_for_method(self.request)

    @extend_schema(
        description="Bulk delete streams by ID",
        request=inline_serializer(
            name="BulkDeleteStreamsRequest",
            fields={
                "stream_ids": serializers.ListField(
                    child=serializers.IntegerField(),
                    help_text="Stream IDs to delete",
                )
            },
        ),
    )
    def delete(self, request, *args, **kwargs):
        stream_ids = request.data.get("stream_ids", [])
        Stream.objects.filter(id__in=stream_ids).delete()
        return Response(
            {"message": "Streams deleted successfully!"},
            status=status.HTTP_204_NO_CONTENT,
        )


# ─────────────────────────────────────────────────────────
# 5) Bulk Delete Channels
# ─────────────────────────────────────────────────────────
class BulkDeleteChannelsAPIView(APIView):
    def get_permissions(self):
        return permissions_for_method(self.request)

    @extend_schema(
        description=(
            "Bulk delete channels by ID. Optional ``stop_stream`` (default false) "
            "stops active proxy sessions for those channels before deleting."
        ),
        request=inline_serializer(
            name="BulkDeleteChannelsRequest",
            fields={
                "channel_ids": serializers.ListField(
                    child=serializers.IntegerField(),
                    help_text="Channel IDs to delete",
                ),
                "stop_stream": serializers.BooleanField(
                    required=False,
                    default=False,
                    help_text=(
                        "When true, stop active live proxy sessions for these "
                        "channels before deleting. Default false leaves streams "
                        "playing until stopped separately."
                    ),
                ),
            },
        ),
    )
    def delete(self, request):
        channel_ids = request.data.get("channel_ids", [])
        stop_stream = _parse_request_bool(request.data.get("stop_stream"), default=False)
        if stop_stream:
            _stop_proxy_sessions_for_channel_ids(channel_ids)
        Channel.objects.filter(id__in=channel_ids).delete()
        return Response(
            {"message": "Channels deleted"}, status=status.HTTP_204_NO_CONTENT
        )


# ─────────────────────────────────────────────────────────
# 6) Bulk Delete Logos
# ─────────────────────────────────────────────────────────
class BulkDeleteLogosAPIView(APIView):
    def get_permissions(self):
        return permissions_for_method(self.request)

    @extend_schema(
        description="Bulk delete logos by ID",
        request=inline_serializer(
            name="BulkDeleteLogosRequest",
            fields={
                "logo_ids": serializers.ListField(
                    child=serializers.IntegerField(),
                    help_text="Logo IDs to delete",
                ),
                "delete_files": serializers.BooleanField(
                    required=False,
                    default=False,
                    help_text="Whether to also delete local logo files from disk.",
                ),
            },
        ),
    )
    def delete(self, request):
        logo_ids = request.data.get("logo_ids", [])
        delete_files = request.data.get("delete_files", False)

        # Get logos and their usage info before deletion
        logos_to_delete = Logo.objects.filter(id__in=logo_ids)
        total_channels_affected = 0
        local_files_deleted = 0

        for logo in logos_to_delete:
            # Handle file deletion for local files
            local_path = resolve_safe_local_data_path(logo.url) if delete_files else None
            if local_path:
                try:
                    if os.path.exists(local_path):
                        os.remove(local_path)
                        local_files_deleted += 1
                        logger.info(f"Deleted local logo file: {logo.url}")
                except Exception as e:
                    logger.error(f"Failed to delete logo file {logo.url}: {str(e)}")
                    return Response(
                        {"error": f"Failed to delete logo file {logo.url}: {str(e)}"},
                        status=status.HTTP_500_INTERNAL_SERVER_ERROR
                    )

            if logo.channels.exists():
                channel_count = logo.channels.count()
                total_channels_affected += channel_count
                # Remove logo from channels
                logo.channels.update(logo=None)
                logger.info(f"Removed logo {logo.name} from {channel_count} channels before deletion")

        # Delete logos
        deleted_count = logos_to_delete.delete()[0]

        message = f"Successfully deleted {deleted_count} logos"
        if total_channels_affected > 0:
            message += f" and removed them from {total_channels_affected} channels"
        if local_files_deleted > 0:
            message += f" and deleted {local_files_deleted} local files"

        return Response(
            {"message": message},
            status=status.HTTP_204_NO_CONTENT
        )


class CleanupUnusedLogosAPIView(APIView):
    def get_permissions(self):
        return permissions_for_method(self.request)

    @extend_schema(
        description="Delete all channel logos that are not used by any channels",
        request=inline_serializer(
            name="CleanupUnusedLogosRequest",
            fields={
                "delete_files": serializers.BooleanField(
                    help_text="Whether to delete local logo files from disk",
                    default=False,
                    required=False,
                )
            },
        ),
    )
    def post(self, request):
        """Delete all channel logos with no channel associations"""
        delete_files = request.data.get("delete_files", False)

        # Find logos that are not used by any channels
        unused_logos = Logo.objects.filter(channels__isnull=True)
        deleted_count = unused_logos.count()
        logo_names = list(unused_logos.values_list('name', flat=True))
        local_files_deleted = 0

        # Handle file deletion for local files if requested
        if delete_files:
            for logo in unused_logos:
                local_path = resolve_safe_local_data_path(logo.url)
                if local_path:
                    try:
                        if os.path.exists(local_path):
                            os.remove(local_path)
                            local_files_deleted += 1
                            logger.info(f"Deleted local logo file: {logo.url}")
                    except Exception as e:
                        logger.error(f"Failed to delete logo file {logo.url}: {str(e)}")
                        return Response(
                            {"error": f"Failed to delete logo file {logo.url}: {str(e)}"},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR
                        )

        # Delete the unused logos
        unused_logos.delete()

        message = f"Successfully deleted {deleted_count} unused logos"
        if local_files_deleted > 0:
            message += f" and deleted {local_files_deleted} local files"

        return Response({
            "message": message,
            "deleted_count": deleted_count,
            "deleted_logos": logo_names,
            "local_files_deleted": local_files_deleted
        })


class LogoPagination(PageNumberPagination):
    page_size = 50  # Default page size to match frontend default
    page_size_query_param = "page_size"  # Allow clients to specify page size
    max_page_size = 1000  # Prevent excessive page sizes

    def paginate_queryset(self, queryset, request, view=None):
        # Check if pagination should be disabled for specific requests
        if request.query_params.get('no_pagination') == 'true':
            return None  # disables pagination, returns full queryset

        return super().paginate_queryset(queryset, request, view)


class LogoViewSet(RawImageContentNegotiationMixin, viewsets.ModelViewSet):
    queryset = Logo.objects.all()
    serializer_class = LogoSerializer
    pagination_class = LogoPagination
    parser_classes = (MultiPartParser, FormParser, JSONParser)

    def get_permissions(self):
        return permissions_for_action(self)

    def get_queryset(self):
        """Optimize queryset with prefetch and add filtering"""
        visible_channels = channels_queryset_for_user(Channel.objects.all(), self.request.user)
        queryset = (
            Logo.objects
            .annotate(channel_count=Count('channels', filter=Q(channels__in=visible_channels)))
            .prefetch_related(Prefetch('channels', queryset=visible_channels))
            .order_by('name')
        )

        # Filter by specific IDs
        ids = self.request.query_params.getlist('ids')
        if ids:
            try:
                # Convert string IDs to integers and filter
                id_list = [int(id_str) for id_str in ids if id_str.isdigit()]
                if id_list:
                    queryset = queryset.filter(id__in=id_list)
            except (ValueError, TypeError):
                pass  # Invalid IDs, return empty queryset
                queryset = Logo.objects.none()

        # Filter by usage
        used_filter = self.request.query_params.get('used', None)
        if used_filter == 'true':
            queryset = queryset.filter(channel_count__gt=0)
        elif used_filter == 'false':
            queryset = queryset.filter(channel_count=0)

        # Filter by name
        name_filter = self.request.query_params.get('name', None)
        if name_filter:
            queryset = queryset.filter(name__icontains=name_filter)

        return queryset

    def create(self, request, *args, **kwargs):
        """Create a new logo entry"""
        serializer = self.get_serializer(data=request.data)
        if serializer.is_valid():
            logo = serializer.save()
            return Response(self.get_serializer(logo).data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def update(self, request, *args, **kwargs):
        """Update an existing logo"""
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        if serializer.is_valid():
            logo = serializer.save()
            return Response(self.get_serializer(logo).data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def destroy(self, request, *args, **kwargs):
        """Delete a logo and remove it from any channels using it"""
        logo = self.get_object()
        delete_file = request.query_params.get('delete_file', 'false').lower() == 'true'

        # Check if it's a local file that should be deleted
        local_path = resolve_safe_local_data_path(logo.url) if delete_file else None
        if local_path:
            try:
                if os.path.exists(local_path):
                    os.remove(local_path)
                    logger.info(f"Deleted local logo file: {logo.url}")
            except Exception as e:
                logger.error(f"Failed to delete logo file {logo.url}: {str(e)}")
                return Response(
                    {"error": f"Failed to delete logo file: {str(e)}"},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR
                )

        # Instead of preventing deletion, remove the logo from channels
        if logo.channels.exists():
            channel_count = logo.channels.count()
            logo.channels.update(logo=None)
            logger.info(f"Removed logo {logo.name} from {channel_count} channels before deletion")

        return super().destroy(request, *args, **kwargs)

    @action(detail=False, methods=["post"], permission_classes=[IsAdmin])
    def upload(self, request):
        if "file" not in request.FILES:
            return Response(
                {"error": "No file uploaded"}, status=status.HTTP_400_BAD_REQUEST
            )

        file = request.FILES["file"]

        # Validate file
        try:
            from dispatcharr.utils import validate_logo_file
            validate_logo_file(file)
        except Exception as e:
            return Response(
                {"error": str(e)}, status=status.HTTP_400_BAD_REQUEST
            )

        # Sanitize filename: strip directory components to prevent path traversal
        try:
            file_path = safe_upload_path(file.name, "/data/logos")
        except ValueError:
            return Response({"error": "Invalid filename."}, status=status.HTTP_400_BAD_REQUEST)

        overwrite = _parse_request_bool(request.data.get("overwrite"))
        if os.path.exists(file_path) and not overwrite:
            return Response(
                {
                    "error": f"A logo named '{os.path.basename(file_path)}' already exists.",
                    "already_exists": True,
                },
                status=status.HTTP_409_CONFLICT,
            )

        os.makedirs("/data/logos", exist_ok=True)
        with open(file_path, "wb+") as destination:
            for chunk in file.chunks():
                destination.write(chunk)

        # Mark file as processed in Redis to prevent file scanner notifications
        try:
            redis_client = RedisClient.get_client()
            if redis_client:
                # Use the same key format as the file scanner
                redis_key = f"processed_file:{file_path}"
                # Store the actual file modification time to match the file scanner's expectation
                file_mtime = os.path.getmtime(file_path)
                redis_client.setex(redis_key, 60 * 60 * 24 * 3, str(file_mtime))  # 3 day TTL
                logger.debug(f"Marked uploaded logo file as processed in Redis: {file_path} (mtime: {file_mtime})")
        except Exception as e:
            logger.warning(f"Failed to mark logo file as processed in Redis: {e}")

        # Get custom name from request data, fallback to filename
        custom_name = request.data.get('name', '').strip()
        logo_name = custom_name if custom_name else os.path.basename(file_path)

        logo, _ = Logo.objects.update_or_create(
            url=file_path,
            defaults={
                "name": logo_name,
            },
        )

        # Use get_serializer to ensure proper context
        serializer = self.get_serializer(logo)
        return Response(
            serializer.data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["get"], permission_classes=[AllowAny])
    def cache(self, request, pk=None):
        """Streams the logo file, whether it's local or remote."""
        logo = self.get_object()
        return serve_local_or_remote_image(
            logo.url,
            failure_cache=_logo_fetch_failures,
            log_label="logo",
        )


class ChannelProfileViewSet(viewsets.ModelViewSet):
    queryset = ChannelProfile.objects.all()
    serializer_class = ChannelProfileSerializer

    def get_queryset(self):
        from django.db.models import Prefetch
        enabled_memberships_prefetch = Prefetch(
            'channelprofilemembership_set',
            queryset=ChannelProfileMembership.objects.filter(enabled=True),
            to_attr='enabled_memberships',
        )
        user = self.request.user

        if hasattr(user, "user_level") and user.user_level == 10:
            return ChannelProfile.objects.prefetch_related(enabled_memberships_prefetch)

        return self.request.user.channel_profiles.prefetch_related(enabled_memberships_prefetch)

    def get_permissions(self):
        return permissions_for_action(self)

    @action(detail=True, methods=["post"], url_path="duplicate", permission_classes=[IsAdmin])
    def duplicate(self, request, pk=None):
        requested_name = str(request.data.get("name", "")).strip()

        if not requested_name:
            return Response(
                {"detail": "Name is required to duplicate a profile."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if ChannelProfile.objects.filter(name=requested_name).exists():
            return Response(
                {"detail": "A channel profile with this name already exists."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        source_profile = self.get_object()

        with transaction.atomic():
            new_profile = ChannelProfile.objects.create(name=requested_name)

            source_memberships = ChannelProfileMembership.objects.filter(
                channel_profile=source_profile
            )
            source_enabled_map = {
                membership.channel_id: membership.enabled
                for membership in source_memberships
            }

            new_memberships = list(
                ChannelProfileMembership.objects.filter(channel_profile=new_profile)
            )
            for membership in new_memberships:
                membership.enabled = source_enabled_map.get(
                    membership.channel_id, False
                )

            if new_memberships:
                ChannelProfileMembership.objects.bulk_update(
                    new_memberships, ["enabled"]
                )

        serializer = self.get_serializer(new_profile)
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class GetChannelStreamsAPIView(APIView):
    def get_permissions(self):
        return permissions_for_method(self.request)

    def get(self, request, channel_id):
        channel = get_object_or_404(
            channels_queryset_for_user(Channel.objects.all(), request.user),
            id=channel_id,
        )
        # Order the streams by channelstream__order to match the order in the channel view
        streams = channel.streams.all().order_by("channelstream__order")
        serializer = StreamSerializer(
            streams, many=True, context={"request": request}
        )
        return Response(serializer.data)


class GetChannelStreamStatsAPIView(APIView):
    """Returns a stats delta for a channel's streams (id, stream_stats,
    stream_stats_updated_at). Supports `since` (ISO 8601) and `ids`
    (comma-separated) query params."""

    def get_permissions(self):
        return permissions_for_method(self.request)

    @extend_schema(
        description=(
            "Return a minimal stats delta for the streams attached to a "
            "channel. Used by the channel table to refresh `stream_stats` "
            "on row expand and after a preview closes without re-pulling "
            "full stream rows."
        ),
        parameters=[
            OpenApiParameter(
                name="since",
                type=OpenApiTypes.DATETIME,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "ISO 8601 timestamp. Returns only streams whose "
                    "`stream_stats_updated_at` is strictly newer than this "
                    "value. Omit to return all streams for the channel."
                ),
            ),
            OpenApiParameter(
                name="ids",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Comma-separated stream IDs to restrict the response "
                    "to. Combined with `since` via AND."
                ),
            ),
        ],
        responses={
            200: inline_serializer(
                name="ChannelStreamStatsDelta",
                fields={
                    "id": serializers.IntegerField(),
                    "stream_stats": serializers.JSONField(allow_null=True),
                    "stream_stats_updated_at": serializers.DateTimeField(allow_null=True),
                },
                many=True,
            ),
            400: inline_serializer(
                name="ChannelStreamStatsErrorResponse",
                fields={"detail": serializers.CharField()},
            ),
        },
    )
    def get(self, request, channel_id):
        from django.utils.dateparse import parse_datetime

        get_object_or_404(
            channels_queryset_for_user(Channel.objects.all(), request.user),
            id=channel_id,
        )

        qs = Stream.objects.filter(channels=channel_id)

        since_raw = request.query_params.get("since")
        if since_raw:
            since_dt = parse_datetime(since_raw)
            if since_dt is None:
                return Response(
                    {"detail": "Invalid 'since' value. Expected ISO 8601."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            qs = qs.filter(stream_stats_updated_at__gt=since_dt)

        ids_raw = request.query_params.get("ids")
        if ids_raw:
            try:
                ids = [int(x) for x in ids_raw.split(",") if x.strip()]
            except ValueError:
                return Response(
                    {"detail": "Invalid 'ids' value. Expected comma-separated integers."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            qs = qs.filter(id__in=ids)

        data = list(
            qs.values("id", "stream_stats", "stream_stats_updated_at")
        )
        return Response(data)


class UpdateChannelMembershipAPIView(APIView):
    permission_classes = [IsStandardUser]

    def patch(self, request, profile_id, channel_id):
        """Enable or disable a channel for a specific group"""
        # Scope the fetch to profiles the caller may touch (admin: all,
        # otherwise their assigned profiles). Auth is the queryset itself,
        # so there is no second ownership lookup after get_object_or_404.
        user = request.user
        if getattr(user, "user_level", None) == 10:
            profiles = ChannelProfile.objects.all()
        else:
            profiles = user.channel_profiles.all()
        channel_profile = get_object_or_404(profiles, id=profile_id)
        channel = get_object_or_404(
            channels_queryset_for_user(Channel.objects.all(), user, profiles=False),
            id=channel_id,
        )
        try:
            membership = ChannelProfileMembership.objects.get(
                channel_profile=channel_profile, channel=channel
            )
        except ChannelProfileMembership.DoesNotExist:
            # Create the membership if it does not exist (for custom channels)
            membership = ChannelProfileMembership.objects.create(
                channel_profile=channel_profile,
                channel=channel,
                enabled=False  # Default to False, will be updated below
            )

        serializer = ChannelProfileMembershipSerializer(
            membership, data=request.data, partial=True
        )
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class BulkUpdateChannelMembershipAPIView(APIView):
    def get_permissions(self):
        return permissions_for_method(self.request)

    @extend_schema(
        description="Bulk enable or disable channels for a specific profile. Creates membership records if they don't exist.",
        request=BulkChannelProfileMembershipSerializer,
    )
    def patch(self, request, profile_id):
        """Bulk enable or disable channels for a specific profile"""
        # Get the channel profile
        channel_profile = get_object_or_404(ChannelProfile, id=profile_id)

        # Validate the incoming data using the serializer
        serializer = BulkChannelProfileMembershipSerializer(data=request.data)

        if serializer.is_valid():
            updates = serializer.validated_data["channels"]
            channel_ids = [entry["channel_id"] for entry in updates]

            # Validate that all channels exist
            existing_channels = set(
                Channel.objects.filter(id__in=channel_ids).values_list("id", flat=True)
            )
            invalid_channels = [cid for cid in channel_ids if cid not in existing_channels]

            if invalid_channels:
                return Response(
                    {
                        "error": "Some channels do not exist",
                        "invalid_channels": invalid_channels,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Get existing memberships
            existing_memberships = ChannelProfileMembership.objects.filter(
                channel_profile=channel_profile, channel_id__in=channel_ids
            )
            membership_dict = {m.channel_id: m for m in existing_memberships}

            # Prepare lists for bulk operations
            memberships_to_update = []
            memberships_to_create = []

            for entry in updates:
                channel_id = entry["channel_id"]
                enabled_status = entry["enabled"]

                if channel_id in membership_dict:
                    # Update existing membership
                    membership_dict[channel_id].enabled = enabled_status
                    memberships_to_update.append(membership_dict[channel_id])
                else:
                    # Create new membership
                    memberships_to_create.append(
                        ChannelProfileMembership(
                            channel_profile=channel_profile,
                            channel_id=channel_id,
                            enabled=enabled_status,
                        )
                    )

            # Perform bulk operations
            with transaction.atomic():
                if memberships_to_update:
                    ChannelProfileMembership.objects.bulk_update(
                        memberships_to_update, ["enabled"]
                    )
                if memberships_to_create:
                    ChannelProfileMembership.objects.bulk_create(memberships_to_create)

            return Response(
                {
                    "status": "success",
                    "updated": len(memberships_to_update),
                    "created": len(memberships_to_create),
                    "invalid_channels": [],
                },
                status=status.HTTP_200_OK,
            )

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class RecurringRecordingRuleViewSet(viewsets.ModelViewSet):
    queryset = RecurringRecordingRule.objects.all().select_related("channel")
    serializer_class = RecurringRecordingRuleSerializer

    def get_permissions(self):
        return [IsAdminOrDVRManager()]

    def get_queryset(self):
        return scope_by_channel_access(super().get_queryset(), self.request.user)

    def perform_create(self, serializer):
        rule = serializer.save()
        try:
            sync_recurring_rule_impl(rule.id, drop_existing=True)
        except Exception as err:
            logger.warning(f"Failed to initialize recurring rule {rule.id}: {err}")
        return rule

    def perform_update(self, serializer):
        rule = serializer.save()
        try:
            if rule.enabled:
                sync_recurring_rule_impl(rule.id, drop_existing=True)
            else:
                purge_recurring_rule_impl(rule.id)
        except Exception as err:
            logger.warning(f"Failed to resync recurring rule {rule.id}: {err}")
        return rule

    def perform_destroy(self, instance):
        rule_id = instance.id
        super().perform_destroy(instance)
        try:
            purge_recurring_rule_impl(rule_id)
        except Exception as err:
            logger.warning(f"Failed to purge recordings for rule {rule_id}: {err}")


def _stop_dvr_clients(channel_uuid, recording_id=None):
    """Stop DVR recording clients for a channel.

    If recording_id is provided, only the client whose User-Agent exactly matches
    dispatcharr_dvr_user_agent(recording_id) is stopped (safe for simultaneous
    recordings on the same channel; recording-4 must not also match recording-42).
    If recording_id is None, all Dispatcharr-DVR clients for the channel are stopped.

    Returns the number of DVR clients stopped.
    """
    from core.utils import RedisClient, dispatcharr_dvr_user_agent
    from apps.proxy.live_proxy.redis_keys import RedisKeys
    from apps.proxy.live_proxy.services.channel_service import ChannelService

    r = RedisClient.get_client()
    if not r:
        return 0
    client_set_key = RedisKeys.clients(channel_uuid)
    client_ids = r.smembers(client_set_key) or []
    stopped = 0
    for raw_id in client_ids:
        try:
            cid = raw_id.decode("utf-8") if isinstance(raw_id, (bytes, bytearray)) else str(raw_id)
            meta_key = RedisKeys.client_metadata(channel_uuid, cid)
            ua = r.hget(meta_key, "user_agent")
            ua_s = ua.decode("utf-8") if isinstance(ua, (bytes, bytearray)) else (ua or "")
            if not (ua_s and "Dispatcharr-DVR" in ua_s):
                continue
            # When a recording_id is specified, only stop the client for that recording.
            # Each run_recording task connects with User-Agent "Dispatcharr-DVR/recording-{id}",
            # so we can safely target just this recording without affecting others on the channel.
            # Exact match: recording-4 must not also match recording-42.
            if recording_id is not None and ua_s != dispatcharr_dvr_user_agent(recording_id):
                continue
            try:
                ChannelService.stop_client(channel_uuid, cid)
                stopped += 1
            except Exception as inner_e:
                logger.debug(f"Failed to stop DVR client {cid} for channel {channel_uuid}: {inner_e}")
        except Exception as inner:
            logger.debug(f"Error while checking client metadata: {inner}")
    # Do not call ChannelService.stop_channel() here.
    # Stopping the channel proxy would terminate the source connection which may
    # be shared with other recordings on the same channel.  The TS proxy server
    # already detects when client count reaches zero and tears down the channel
    # cleanly on its own (with the configured shutdown delay).
    return stopped


# QueryParamJWTAuthentication supports native <video src> clients that cannot
# send Authorization headers. Authorization still requires an authenticated
# user via _playable_recording; these classes only populate request.user.
RECORDING_PLAYBACK_AUTHENTICATORS = [
    JWTAuthentication,
    ApiKeyAuthentication,
    QueryParamJWTAuthentication,
]


def _recording_auth_query_suffix(request):
    """Suffix for rewritten recording URLs when auth used ?token= (native <video>).

    hls.js clients authenticate via Authorization on each XHR and do not need
    tokens embedded in playlist segment lines.
    """
    from rest_framework.request import Request as DRFRequest

    if isinstance(request, DRFRequest):
        params = request.query_params
    else:
        params = request.GET
    token = params.get("token")
    if not token:
        return ""
    return "?" + urlencode({"token": token})


RECORDINGS_STORAGE_ROOT = "/data/recordings"


def _resolve_recording_storage_path(path):
    """Return a realpath under /data/recordings, or None if unsafe/missing path."""
    return resolve_safe_local_data_path(
        path, allowed_roots=(RECORDINGS_STORAGE_ROOT,)
    )


# A recording in one of these states gets no TV Guide indicator. The frontend
# applies the same rule in utils/guideRecordingFilter.js.
_GUIDE_HIDDEN_RECORDING_STATUSES = ("stopped", "completed", "interrupted", "failed")


def _guide_indicator_recordings(queryset):
    """Limit *queryset* to recordings that are scheduled or recording."""
    # Scheduled recordings can have no status key. Excluding by status alone
    # would drop them, because SQL comparisons with a missing key are null.
    return queryset.filter(
        Q(custom_properties__status__isnull=True)
        | ~Q(custom_properties__status__in=_GUIDE_HIDDEN_RECORDING_STATUSES),
        end_time__gt=timezone.now(),
    )


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                "for_guide",
                OpenApiTypes.BOOL,
                description=(
                    "Only return recordings the TV Guide shows an indicator for: "
                    "those that have not ended and are not stopped, completed, "
                    "interrupted, or failed."
                ),
            ),
        ],
    ),
)
class RecordingViewSet(viewsets.ModelViewSet):
    queryset = Recording.objects.all()
    serializer_class = RecordingSerializer

    def get_queryset(self):
        qs = super().get_queryset().select_related("channel")
        qs = recordings_queryset_for_user(qs, getattr(self.request, "user", None))
        if self.action == "list" and _parse_request_bool(
            self.request.query_params.get("for_guide")
        ):
            qs = _guide_indicator_recordings(qs)
        return qs

    def get_permissions(self):
        # file/hls use AllowAny so DRF does not reject requests before auth
        # classes run; _playable_recording enforces authenticated access.
        if self.action in ('file', 'hls'):
            return [AllowAny()]
        if self.action in ('list', 'retrieve', 'disk_usage'):
            return [IsDVRViewer()]
        if self.action in ('create', 'destroy'):
            # Object-level ownership (request-tier users may only act on
            # recordings they own) is enforced inside create()/destroy().
            return [IsAdminOrDVRRequester()]
        if self.action in (
            'update',
            'partial_update',
            'stop',
            'extend',
            'comskip',
            'refresh_artwork',
            'update_metadata',
        ):
            return [IsAdminOrDVRManager()]
        return permissions_for_action(self, default=IsAdminOrDVRManager)

    def _channel_visible_to_user(self, channel_id, user):
        """Mirrors recordings_queryset_for_user's channel scoping, applied
        directly to Channel so create() can check it before a Recording
        (and thus a queryset row) exists."""
        filters = {"pk": channel_id, "user_level__lte": getattr(user, "user_level", 0)}
        try:
            has_profiles = user.channel_profiles.exists()
        except Exception:
            has_profiles = False

        qs = Channel.objects.filter(**filters)
        if has_profiles:
            qs = qs.filter(
                channelprofilemembership__enabled=True,
                channelprofilemembership__channel_profile__in=user.channel_profiles.all(),
            )
        return qs.exists()

    def _find_duplicate_recording(self, channel_id, start_time, end_time):
        """An existing Recording for the exact same channel + timeslot, if any.

        Deliberately an exact match (not fuzzy overlap) -- this only catches
        the "two users scheduled the same program" case, not merely nearby
        recordings that happen to overlap, which should stay separate.
        """
        from django.utils.dateparse import parse_datetime

        if not channel_id or not start_time or not end_time:
            return None
        start_dt = parse_datetime(str(start_time)) if isinstance(start_time, str) else start_time
        end_dt = parse_datetime(str(end_time)) if isinstance(end_time, str) else end_time
        if start_dt is None or end_dt is None:
            return None
        if timezone.is_naive(start_dt):
            start_dt = timezone.make_aware(start_dt, timezone.get_current_timezone())
        if timezone.is_naive(end_dt):
            end_dt = timezone.make_aware(end_dt, timezone.get_current_timezone())
        return (
            Recording.objects.filter(
                channel_id=channel_id, start_time=start_dt, end_time=end_dt
            )
            .order_by("id")
            .first()
        )

    def create(self, request, *args, **kwargs):
        """Schedule a recording and attribute it to the requesting user.

        Request-tier (non-manager) users may only schedule recordings for
        channels their view access already covers; manager/admin creation is
        unrestricted, matching their existing full-catalog visibility.

        If another user already scheduled the exact same channel+timeslot,
        join their existing Recording as a requester instead of creating a
        duplicate -- this is what makes ownership reassignment on delete
        meaningful (see destroy()).
        """
        user = request.user
        channel_id = request.data.get("channel")
        request_tier_only = is_dvr_request_enabled(user=user) and not is_dvr_manage_enabled(
            user=user
        )
        if request_tier_only:
            if not channel_id or not self._channel_visible_to_user(channel_id, user):
                return Response(
                    {"detail": "You do not have access to this channel."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        duplicate = self._find_duplicate_recording(
            channel_id, request.data.get("start_time"), request.data.get("end_time")
        )
        if duplicate is not None:
            # Joining an existing recording someone else already scheduled
            # costs the joining user zero extra storage -- they don't own
            # new bytes, just add a "want" -- so this is exempt from the
            # quota check below, which only applies to actually creating a
            # new Recording.
            RecordingRequest.objects.get_or_create(
                recording=duplicate,
                user=user,
                defaults={"is_owner": duplicate.owner is None},
            )
            serializer = self.get_serializer(duplicate)
            return Response(serializer.data, status=status.HTTP_200_OK)

        if request_tier_only and user_dvr_quota_exceeded(user):
            return Response(
                {
                    "detail": "You are at your DVR storage quota. Delete an "
                    "existing recording to free up space before scheduling "
                    "a new one."
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        response = super().create(request, *args, **kwargs)
        if response.status_code == status.HTTP_201_CREATED:
            recording_id = response.data.get("id")
            if recording_id is not None:
                RecordingRequest.objects.get_or_create(
                    recording_id=recording_id,
                    user=user,
                    defaults={"is_owner": True},
                )
                # super().create()'s response body was serialized before the
                # RecordingRequest above existed, so it always showed
                # owner: null -- re-serialize now so the response reflects
                # the actual state a follow-up GET would return.
                recording = Recording.objects.get(pk=recording_id)
                response.data = self.get_serializer(recording).data
        return response

    def _user_owns_recording(self, user, recording):
        return RecordingRequest.objects.filter(
            recording_id=recording.pk, user_id=user.pk, is_owner=True
        ).exists()

    def _playable_recording(self, request, pk):
        """Return a recording the caller may play, or raise/return an error response.

        Cheap gates (auth, DVR view) run in memory. The scoped queryset load is
        one SQL round trip on the success path (admins are unscoped). Missing
        vs forbidden is distinguished only when the scoped lookup misses.
        """
        user = getattr(request, "user", None)
        if not user or not getattr(user, "is_authenticated", False):
            return None, JsonResponse({"error": "Forbidden"}, status=403)
        if not is_dvr_view_enabled(user=user):
            return None, JsonResponse({"error": "Forbidden"}, status=403)

        recording = recordings_queryset_for_user(
            Recording.objects.filter(pk=pk), user
        ).first()
        if recording is not None:
            return recording, None
        # Admins are unscoped, so a miss is absence. Everyone else needs one
        # more lookup to tell a hidden recording (403) from a missing one (404).
        if not is_admin_user(user) and Recording.objects.filter(pk=pk).exists():
            return None, JsonResponse({"error": "Forbidden"}, status=403)
        raise Http404

    @action(detail=False, methods=["get"], url_path="disk-usage")
    def disk_usage(self, request):
        """Free/used/total bytes on the filesystem backing the DVR storage
        root. Informational only (not a security boundary, so any DVR
        viewer can see it) -- gives users context for why they're being
        blocked/evicted beyond just their own per-user quota, since the
        server can run out of room even for unlimited-quota users.

        The storage root itself may not exist yet (e.g. a fresh install
        that has never recorded anything, or a test environment) -- walk
        up to the nearest existing ancestor, which lives on the same
        filesystem/mount and so reports the same disk stats.
        """
        import shutil

        path = os.path.normpath(RECORDINGS_STORAGE_ROOT)
        while path and not os.path.exists(path):
            parent = os.path.dirname(path)
            if parent == path:
                break
            path = parent

        try:
            usage = shutil.disk_usage(path)
        except OSError as e:
            return Response({"detail": str(e)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response({
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
        })

    @action(detail=True, methods=["post"], url_path="comskip")
    def comskip(self, request, pk=None):
        """Trigger comskip processing for this recording."""
        from .tasks import comskip_process_recording
        rec = self.get_object()
        try:
            comskip_process_recording.delay(rec.id)
            return Response({"success": True, "queued": True})
        except Exception as e:
            return Response({"success": False, "error": str(e)}, status=400)

    @action(
        detail=True,
        methods=["get"],
        url_path="file",
        authentication_classes=RECORDING_PLAYBACK_AUTHENTICATORS,
    )
    def file(self, request, pk=None):
        """Stream a completed recording file with HTTP Range support for seeking.

        For in-progress recordings, file_url in custom_properties points to
        /hls/index.m3u8.  If a client hits this endpoint while the recording
        is still running (or the MKV is not yet produced), it is redirected to
        the HLS playlist endpoint.
        """
        if not network_access_allowed(request, "STREAMS", request.user):
            return JsonResponse({"error": "Forbidden"}, status=403)
        recording, denied = self._playable_recording(request, pk)
        if denied is not None:
            return denied
        cp = recording.custom_properties or {}
        file_path = _resolve_recording_storage_path(cp.get("file_path"))
        file_name = cp.get("file_name") or "recording"
        hls_dir = _resolve_recording_storage_path(cp.get("_hls_dir"))

        if not file_path or not os.path.exists(file_path) or os.path.getsize(file_path) == 0:
            # Redirect to HLS if recording is still in progress
            if hls_dir and os.path.isdir(hls_dir):
                hls_url = build_absolute_uri_with_port(
                    request, f"/api/channels/recordings/{pk}/hls/index.m3u8"
                ) + _recording_auth_query_suffix(request)
                return HttpResponseRedirect(hls_url)
            if not file_path or not os.path.exists(file_path):
                raise Http404("Recording file not found")

        # Guess content type
        ext = os.path.splitext(file_path)[1].lower()
        if ext == ".mp4":
            content_type = "video/mp4"
        elif ext == ".mkv":
            content_type = "video/x-matroska"
        else:
            content_type = mimetypes.guess_type(file_path)[0] or "application/octet-stream"

        file_size = os.path.getsize(file_path)
        range_header = request.META.get("HTTP_RANGE", "").strip()

        def file_iterator(path, start=0, end=None, chunk_size=8192):
            with open(path, "rb") as f:
                f.seek(start)
                remaining = (end - start + 1) if end is not None else None
                while True:
                    if remaining is not None and remaining <= 0:
                        break
                    bytes_to_read = min(chunk_size, remaining) if remaining is not None else chunk_size
                    data = f.read(bytes_to_read)
                    if not data:
                        break
                    if remaining is not None:
                        remaining -= len(data)
                    yield data

        if range_header and range_header.startswith("bytes="):
            # Parse Range header
            try:
                range_spec = range_header.split("=", 1)[1]
                start_str, end_str = range_spec.split("-", 1)
                start = int(start_str) if start_str else 0
                end = int(end_str) if end_str else file_size - 1
                start = max(0, start)
                end = min(file_size - 1, end)
                length = end - start + 1

                resp = StreamingHttpResponse(
                    file_iterator(file_path, start, end),
                    status=206,
                    content_type=content_type,
                )
                resp["Content-Range"] = f"bytes {start}-{end}/{file_size}"
                resp["Content-Length"] = str(length)
                resp["Accept-Ranges"] = "bytes"
                resp["Content-Disposition"] = f"inline; filename=\"{file_name}\""
                return resp
            except Exception:
                # Fall back to full file if parsing fails
                pass

        # Full file response
        response = FileResponse(open(file_path, "rb"), content_type=content_type)
        response["Content-Length"] = str(file_size)
        response["Accept-Ranges"] = "bytes"
        response["Content-Disposition"] = f"inline; filename=\"{file_name}\""
        return response

    @action(
        detail=True,
        methods=["get"],
        url_path="hls/(?P<seg_path>.+)",
        authentication_classes=RECORDING_PLAYBACK_AUTHENTICATORS,
    )
    def hls(self, request, pk=None, seg_path=None):
        """Serve HLS playlist and segment files for an in-progress (or completed) recording.

        Clients connecting during recording should use the m3u8 URL returned in
        custom_properties.file_url.  Segment URLs inside the playlist are rewritten
        to route through this endpoint so authentication and path isolation are
        preserved.
        """
        if not network_access_allowed(request, "STREAMS", request.user):
            return JsonResponse({"error": "Forbidden"}, status=403)
        recording, denied = self._playable_recording(request, pk)
        if denied is not None:
            return denied
        cp = recording.custom_properties or {}
        hls_dir = _resolve_recording_storage_path(cp.get("_hls_dir"))

        if not hls_dir or not os.path.isdir(hls_dir):
            # HLS dir is gone, recording is likely complete.  Redirect to the
            # permanent MKV endpoint for .m3u8 requests so clients that still
            # have the HLS URL bookmarked get a useful response.
            file_path = _resolve_recording_storage_path(cp.get("file_path"))
            if seg_path.endswith(".m3u8") and file_path and os.path.exists(file_path) and os.path.getsize(file_path) > 0:
                file_url = build_absolute_uri_with_port(
                    request, f"/api/channels/recordings/{pk}/file/"
                ) + _recording_auth_query_suffix(request)
                return HttpResponseRedirect(file_url)
            raise Http404("HLS content not available for this recording")

        # Security: prevent path traversal outside the HLS directory
        safe_dir = os.path.realpath(hls_dir)
        requested = os.path.realpath(os.path.join(hls_dir, seg_path))
        if not requested.startswith(safe_dir + os.sep) and requested != safe_dir:
            return Response({"error": "Forbidden"}, status=403)

        if not os.path.isfile(requested):
            raise Http404(f"HLS file not found: {seg_path}")

        if seg_path.endswith(".m3u8"):
            # Rewrite relative segment lines to absolute URLs through this API.
            # Propagate ?token= only for native <video> clients (see helper).
            base_url = build_absolute_uri_with_port(
                request, f"/api/channels/recordings/{pk}/hls/"
            )
            auth_suffix = _recording_auth_query_suffix(request)
            lines = []
            with open(requested) as _f:
                for line in _f:
                    stripped = line.strip()
                    if stripped and not stripped.startswith("#"):
                        lines.append(f"{base_url}{stripped}{auth_suffix}\n")
                    else:
                        lines.append(line)

            resp = HttpResponse("".join(lines), content_type="application/x-mpegURL")
            resp["Cache-Control"] = "no-cache"
            return resp

        if seg_path.endswith(".ts"):
            # Refresh the viewer heartbeat in Redis so the Celery task knows an
            # active client is still fetching segments.  TTL is 20 s, enough for
            # three 4-second segments plus network margin.
            try:
                from core.utils import RedisClient
                _rv = RedisClient.get_client(max_retries=1, retry_interval=0)
                if _rv:
                    _rv.set(f"dvr:hls_viewer:{pk}", "1", ex=20)
            except Exception:
                pass
            return FileResponse(open(requested, "rb"), content_type="video/mp2t")

        raise Http404("Unsupported HLS file type")

    @action(detail=True, methods=["post"], url_path="stop")
    def stop(self, request, pk=None):
        """Stop a recording early while retaining the partial content for playback."""
        instance = self.get_object()

        cp = instance.custom_properties or {}
        current_status = cp.get("status", "")

        # Reject stop on recordings that are already in a terminal state.
        # Without this guard, stop() would overwrite "completed" or
        # "interrupted" with "stopped", losing the original outcome.
        terminal = {"completed", "interrupted", "failed"}
        if current_status in terminal:
            return Response(
                {"success": False, "error": f"Recording is already {current_status}"},
                status=status.HTTP_409_CONFLICT,
            )

        # Mark as stopped in the DB first so run_recording detects it.
        # This is the only operation that MUST be synchronous — run_recording reads
        # the status field to decide whether the stream disconnection was deliberate.
        cp["status"] = "stopped"
        cp["stopped_at"] = str(timezone.now())
        instance.custom_properties = cp
        instance.save(update_fields=["custom_properties"])

        # send_websocket_update offloads async_to_sync to a real OS thread when gevent is active.
        channel_uuid = str(instance.channel.uuid)
        recording_id = instance.id
        task_id = instance.task_id
        channel_name = instance.channel.name

        try:
            from core.utils import send_websocket_update
            send_websocket_update('updates', 'update', {
                "success": True,
                "type": "recording_stopped",
                "channel": channel_name,
            })
        except Exception:
            pass

        # DVR client teardown and task revocation are deferred to a daemon thread
        # because they have occasional slow paths (Redis timeouts, Celery control
        # broadcasts) that would otherwise add 5-15 s to the HTTP response time.
        def _background_stop():
            try:
                stopped = _stop_dvr_clients(channel_uuid, recording_id=recording_id)
                if stopped:
                    logger.info(
                        f"Stopped {stopped} DVR client(s) for channel {channel_uuid} (recording stopped early)"
                    )
            except Exception as e:
                logger.debug(f"Unable to stop DVR clients for stopped recording: {e}")

            try:
                from apps.channels.signals import revoke_task
                revoke_task(task_id)
            except Exception as e:
                logger.debug(f"Unable to revoke task for stopped recording: {e}")

            try:
                from django.db import connection as _conn
                _conn.close()
            except Exception:
                pass

        threading.Thread(target=_background_stop, daemon=True).start()

        return Response({"success": True, "status": "stopped"})

    @action(detail=True, methods=["post"], url_path="extend")
    def extend(self, request, pk=None):
        """Extend an in-progress recording's end_time without interrupting the stream.

        The running task re-reads end_time every ~2 s and adjusts its deadline
        dynamically.  The pre_save signal skips task revocation while the
        recording status is 'recording'.
        """
        instance = self.get_object()
        cp = instance.custom_properties or {}

        if cp.get("status") in ("completed", "stopped", "interrupted"):
            return Response(
                {"success": False, "error": "Recording has already finished"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            extra_minutes = int(request.data.get("extra_minutes", 0))
        except (TypeError, ValueError):
            extra_minutes = 0

        if extra_minutes <= 0:
            return Response(
                {"success": False, "error": "extra_minutes must be a positive integer"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        new_end_time = instance.end_time + timedelta(minutes=extra_minutes)
        # Remember the extended end so the TV Guide counts the extra time as
        # recorded instead of treating it like post recording padding.
        # The row is locked between reading and writing the properties, so a
        # status or file path saved while the recording runs is kept.
        # Use queryset .update() to bypass pre_save/post_save signals.
        # This avoids the pre_save signal revoking the scheduled/running
        # Celery task.  The running task's 2-second polling loop re-reads
        # end_time from the DB and extends its deadline dynamically.
        # If the task hasn't started yet (still in Beat's queue), it will
        # read the updated end_time from the DB on its first poll cycle.
        with transaction.atomic():
            row = Recording.objects.filter(pk=instance.pk)
            saved = (
                row.select_for_update()
                .values_list("custom_properties", flat=True)
                .first()
            )
            row.update(
                end_time=new_end_time,
                custom_properties={
                    **(saved or {}),
                    "extended_end_time": new_end_time.isoformat(),
                },
            )

        try:
            from core.utils import send_websocket_update
            send_websocket_update('updates', 'update', {
                "success": True,
                "type": "recording_extended",
                "recording_id": instance.id,
                "new_end_time": new_end_time.isoformat(),
                "extra_minutes": extra_minutes,
                "channel": instance.channel.name,
            })
        except Exception:
            pass

        return Response({"success": True, "new_end_time": new_end_time.isoformat()})

    @action(detail=True, methods=["post"], url_path="refresh-artwork")
    def refresh_artwork(self, request, pk=None):
        """Re-run the poster resolution pipeline for this recording.

        Useful when a recording fell back to a channel logo or default logo
        because external sources were temporarily unavailable.
        """
        instance = self.get_object()

        def _background_refresh(rec_id):
            try:
                from .tasks import _resolve_poster_for_program
                from .models import Recording
                from core.utils import send_websocket_update
                from django.db import close_old_connections

                rec = Recording.objects.select_related("channel").get(id=rec_id)
                cp = rec.custom_properties or {}
                program = cp.get("program") or {}

                poster_logo_id, poster_url = _resolve_poster_for_program(
                    rec.channel.name, program, channel_logo_id=rec.channel.logo_id,
                )

                # Refresh and merge to avoid overwriting concurrent changes.
                # Only upgrade — never replace a real poster with a channel logo fallback.
                rec.refresh_from_db()
                fresh_cp = rec.custom_properties or {}
                updated = False
                is_channel_logo_fallback = (
                    poster_logo_id == rec.channel.logo_id
                    and not poster_url
                )
                if program and program.get("id"):
                    fresh_cp["program"] = program
                    updated = True
                if not is_channel_logo_fallback:
                    if poster_logo_id and fresh_cp.get("poster_logo_id") != poster_logo_id:
                        fresh_cp["poster_logo_id"] = poster_logo_id
                        updated = True
                    if poster_url and fresh_cp.get("poster_url") != poster_url:
                        fresh_cp["poster_url"] = poster_url
                        updated = True

                if updated:
                    rec.custom_properties = fresh_cp
                    rec.save(update_fields=["custom_properties"])

                send_websocket_update('updates', 'update', {
                    "success": True,
                    "type": "recording_updated",
                    "recording_id": rec_id,
                })
            except Exception as e:
                logger.debug(f"refresh-artwork background failed for {rec_id}: {e}")
            finally:
                close_old_connections()

        t = threading.Thread(target=_background_refresh, args=(instance.id,), daemon=True)
        t.start()

        return Response({"success": True, "message": "Artwork refresh started"})

    @action(detail=True, methods=["post"], url_path="update-metadata")
    def update_metadata(self, request, pk=None):
        """Update user-editable recording metadata (title, description).

        Sets user_edited flag to prevent EPG auto-enrichment from overwriting
        the user's changes on subsequent task runs.
        """
        instance = self.get_object()
        title = request.data.get("title")
        description = request.data.get("description")

        if title is None and description is None:
            return Response(
                {"success": False, "error": "No fields to update"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Strip whitespace; treat blank strings as "no change"
        clean_title = str(title).strip() if title is not None else None
        clean_desc = str(description).strip() if description is not None else None

        if not clean_title and not clean_desc:
            return Response(
                {"success": False, "error": "Title and description cannot be blank"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        cp = instance.custom_properties or {}
        program = cp.get("program") or {}

        if clean_title:
            program["title"] = clean_title
        if clean_desc:
            program["description"] = clean_desc
        program["user_edited"] = True

        cp["program"] = program
        instance.custom_properties = cp
        instance.save(update_fields=["custom_properties"])

        try:
            from core.utils import send_websocket_update
            send_websocket_update('updates', 'update', {
                "success": True,
                "type": "recording_updated",
                "recording_id": instance.id,
            })
        except Exception:
            pass

        return Response({"success": True})

    def destroy(self, request, *args, **kwargs):
        """Delete the Recording and ensure any active DVR client connection is closed.

        Also removes the associated file(s) from disk if present.

        Operation order matters for correctness:
          1. Delete the DB record first — run_recording's cancellation guard
             (Recording.objects.filter(id=...).exists()) will now return False,
             preventing it from saving 'interrupted' status or sending
             recording_ended after the stream is torn down.
          2. Send recording_cancelled WebSocket immediately so the frontend
             removes the card without waiting for the slow DVR client teardown.
          3. Spawn a background thread to stop the DVR client and delete files.
             This mirrors the stop() endpoint's approach and avoids the 5-15 s
             delay that _stop_dvr_clients() can introduce.
        """
        instance = self.get_object()
        recording_id = instance.pk
        channel_name = instance.channel.name

        user = request.user
        request_tier_only = is_dvr_request_enabled(user=user) and not is_dvr_manage_enabled(
            user=user
        )
        is_owner = self._user_owns_recording(user, instance)
        if request_tier_only and not is_owner:
            return Response(
                {"detail": "You do not own this recording."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # If the deleting user owns this recording and someone else still
        # wants it, reassign ownership to the next-oldest requester and keep
        # the recording/file instead of deleting them. Admins/managers
        # deleting a recording they don't own always hard-delete (an
        # explicit administrative removal, not a "requester" giving it up).
        if is_owner and instance.requests.exclude(user=user).exists():
            RecordingRequest.objects.filter(recording=instance, user=user).delete()
            new_owner_request = instance.promote_next_owner()
            try:
                from core.utils import send_websocket_update
                send_websocket_update('updates', 'update', {
                    "success": True,
                    "type": "recording_reassigned",
                    "recording_id": recording_id,
                    "channel": channel_name,
                    "new_owner_id": new_owner_request.user_id if new_owner_request else None,
                })
            except Exception:
                pass
            return Response(status=status.HTTP_204_NO_CONTENT)

        # Capture paths before deletion. Resolve under /data/recordings so a
        # poisoned custom_properties value cannot escape that tree.
        cp = instance.custom_properties or {}
        rec_status = cp.get("status", "")
        file_path = _resolve_recording_storage_path(cp.get("file_path"))
        hls_dir = _resolve_recording_storage_path(cp.get("_hls_dir"))
        channel_uuid = str(instance.channel.uuid)

        # Stop writes "stopped" before remux. remux_success is only set at finalize,
        # so a delete in that gap still needs recording_end (cancelled).
        _awaiting_finalize = (
            rec_status == "recording"
            or (rec_status == "stopped" and "remux_success" not in cp)
        )
        if _awaiting_finalize:
            try:
                from core.utils import log_system_event
                from apps.channels.tasks import _dvr_recording_end_payload
                user = getattr(request, "user", None)
                log_system_event(
                    'recording_end',
                    channel_id=instance.channel.uuid,
                    channel_name=channel_name,
                    recording_id=recording_id,
                    **_dvr_recording_end_payload(
                        cp, None, False,
                        start_time=instance.start_time,
                        end_time=instance.end_time,
                        cancelled=True,
                        cancelled_by=getattr(user, "username", None),
                        cancelled_by_id=getattr(user, "pk", None),
                    ),
                )
            except Exception as e:
                logger.error(f"Could not log recording end event for cancelled recording {recording_id}: {e}")

        # 1. Delete the DB record (also fires post_delete → revoke_task_on_delete)
        response = super().destroy(request, *args, **kwargs)

        # 2. Notify frontends immediately
        try:
            from core.utils import send_websocket_update
            send_websocket_update('updates', 'update', {
                "success": True,
                "type": "recording_cancelled",
                "recording_id": recording_id,
                "channel": channel_name,
                "was_in_progress": rec_status == "recording",
            })
        except Exception:
            pass

        # 3. Defer slow teardown to a background thread.
        recordings_root = os.path.normpath(RECORDINGS_STORAGE_ROOT)

        def _safe_remove(path: str):
            if not path or not isinstance(path, str):
                return
            try:
                if os.path.exists(path):
                    os.remove(path)
                    logger.info(f"Deleted recording artifact: {path}")
            except Exception as ex:
                logger.warning(f"Failed to delete recording artifact {path}: {ex}")

        def _safe_rmtree(path: str):
            if not path or not isinstance(path, str):
                return
            try:
                import shutil as _shutil
                if os.path.isdir(path):
                    _shutil.rmtree(path)
                    logger.info(f"Deleted recording HLS directory: {path}")
            except Exception as ex:
                logger.warning(f"Failed to delete HLS directory {path}: {ex}")

        # Clean up empty parent directories up to the recordings root to prevent orphaned folders from accumulating over time.

        def _prune_empty_parents(path: str):
            if not path or not isinstance(path, str):
                return
            try:
                parent = os.path.dirname(os.path.normpath(path))
                while (
                    parent
                    and parent != recordings_root
                    and parent.startswith(recordings_root + os.sep)
                    and os.path.isdir(parent)
                    and not os.listdir(parent)
                ):
                    try:
                        os.rmdir(parent)
                        logger.info(f"Removed empty recording directory: {parent}")
                    except OSError:
                        break
                    parent = os.path.dirname(parent)
            except Exception as ex:
                logger.debug(f"Unable to prune empty parents for {path}: {ex}")

        def _background_cancel():
            # Stop this recording's DVR client when it was streaming or was just
            # stopped (stop() writes "stopped" before its background teardown
            # finishes). Completed/upcoming deletes have no client to tear down;
            # _stop_dvr_clients exact-matches by recording id either way.
            if rec_status in ("recording", "stopped"):
                try:
                    stopped = _stop_dvr_clients(channel_uuid, recording_id=recording_id)
                    if stopped:
                        logger.info(
                            f"Stopped {stopped} DVR client(s) for channel {channel_uuid} due to recording cancellation"
                        )
                        # If no clients remain after stopping this recording's DVR
                        # client, proactively stop the channel.
                        try:
                            from core.utils import RedisClient
                            from apps.proxy.live_proxy.redis_keys import RedisKeys
                            from apps.proxy.live_proxy.services.channel_service import ChannelService

                            r = RedisClient.get_client()
                            remaining = r.scard(RedisKeys.clients(channel_uuid)) if r else None
                            if not remaining:
                                ChannelService.stop_channel(channel_uuid)
                                logger.info(f"Stopped channel {channel_uuid} (no clients remain)")
                        except Exception as sc_e:
                            logger.debug(f"Unable to stop channel {channel_uuid}: {sc_e}")
                except Exception as e:
                    logger.debug(f"Unable to stop DVR clients for cancelled recording: {e}")

            # Best-effort file cleanup in case run_recording already exited
            # before the DB delete.
            _safe_remove(file_path)
            _safe_rmtree(hls_dir)

            # If removing the file/HLS dir leaves the show/season folder
            # empty, clean those up too.  Both paths share the same parent
            # in normal layouts, but run the prune for each just in case.
            _prune_empty_parents(file_path)
            _prune_empty_parents(hls_dir)

            try:
                from django.db import connection as _conn
                _conn.close()
            except Exception:
                pass

        threading.Thread(target=_background_cancel, daemon=True).start()

        return response


class ComskipConfigAPIView(APIView):
    """Upload or inspect the custom comskip.ini used by DVR processing."""

    parser_classes = [MultiPartParser, FormParser]

    def get_permissions(self):
        return [IsAdmin()]

    def get(self, request):
        path = CoreSettings.get_dvr_comskip_custom_path()
        exists = bool(path and os.path.exists(path))
        return Response({"path": path, "exists": exists})

    def post(self, request):
        uploaded = request.FILES.get("file") or request.FILES.get("comskip_ini")
        if not uploaded:
            return Response({"error": "No file provided"}, status=status.HTTP_400_BAD_REQUEST)

        name = (uploaded.name or "").lower()
        if not name.endswith(".ini"):
            return Response({"error": "Only .ini files are allowed"}, status=status.HTTP_400_BAD_REQUEST)

        if uploaded.size and uploaded.size > 1024 * 1024:
            return Response({"error": "File too large (limit 1MB)"}, status=status.HTTP_400_BAD_REQUEST)

        dest_dir = os.path.join(settings.MEDIA_ROOT, "comskip")
        os.makedirs(dest_dir, exist_ok=True)
        dest_path = os.path.join(dest_dir, "comskip.ini")

        try:
            with open(dest_path, "wb") as dest:
                for chunk in uploaded.chunks():
                    dest.write(chunk)
        except Exception as e:
            logger.error(f"Failed to save uploaded comskip.ini: {e}")
            return Response({"error": "Unable to save file"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        # Persist path setting so DVR processing picks it up immediately
        CoreSettings.set_dvr_comskip_custom_path(dest_path)

        return Response({"success": True, "path": dest_path, "exists": os.path.exists(dest_path)})


class BulkDeleteUpcomingRecordingsAPIView(APIView):
    """Delete all upcoming (future) recordings."""
    def get_permissions(self):
        return [IsAdminOrDVRManager()]

    def post(self, request):
        now = timezone.now()
        qs = recordings_queryset_for_user(
            Recording.objects.filter(start_time__gt=now), request.user
        )
        removed = qs.count()
        qs.delete()
        try:
            from core.utils import send_websocket_update
            send_websocket_update('updates', 'update', {"success": True, "type": "recordings_refreshed", "removed": removed})
        except Exception:
            pass
        return Response({"success": True, "removed": removed})


class SeriesRulesAPIView(APIView):
    """Manage DVR series recording rules (list/add)."""
    def get_permissions(self):
        if self.request.method == "GET":
            return [IsDVRViewer()]
        return [IsAdminOrDVRManager()]

    @extend_schema(
        summary="List all series rules",
        description="Retrieve all configured DVR series recording rules.",
    )
    def get(self, request):
        return Response({"rules": CoreSettings.get_dvr_series_rules()})

    @extend_schema(
        summary="Create or update a series rule",
        description="Add a new series recording rule or update an existing one. Rules will be evaluated immediately to find matching episodes.",
        request=inline_serializer(
            name="SeriesRuleRequest",
            fields={
                'tvg_id': serializers.CharField(required=False, allow_blank=True, help_text='Optional channel TVG ID. Omit to match across all channels.'),
                'mode': serializers.ChoiceField(choices=['all', 'new'], default='all', help_text='all: record all episodes, new: record only new episodes'),
                'untagged_is_new': serializers.BooleanField(required=False, default=False, help_text="mode 'new' only: treat a program tagged neither new nor previously-shown as new, for EPG feeds that only tag repeats"),
                'title': serializers.CharField(help_text='Series title', required=False),
                'title_mode': serializers.ChoiceField(choices=['exact', 'contains', 'search', 'regex'], default='exact', required=False, help_text='How to match the title field'),
                'description': serializers.CharField(required=False, help_text='Optional description match expression'),
                'description_mode': serializers.ChoiceField(choices=['contains', 'search', 'regex'], default='contains', required=False, help_text='How to match the description field'),
                'channel_id': serializers.IntegerField(required=False, help_text='Optional channel to pin recordings to (defaults to lowest-numbered channel for the EPG)'),
                'epg_source_id': serializers.IntegerField(required=False, help_text='Optional EPG source. Combined with tvg_id this picks a specific EPG row when the same tvg_id exists on more than one source. Omit on legacy rules to use every mapped copy of that tvg_id.'),
            },
        ),
    )
    def post(self, request):
        data = request.data or {}
        tvg_id = str(data.get("tvg_id") or "").strip()
        mode = (data.get("mode") or "all").lower()
        title = data.get("title") or ""
        title_mode = (data.get("title_mode") or "exact").lower()
        description = data.get("description") or ""
        description_mode = (data.get("description_mode") or "contains").lower()
        channel_id = data.get("channel_id")
        from apps.channels.managers import parse_optional_epg_source_id
        epg_source_id = parse_optional_epg_source_id(data.get("epg_source_id"))
        if mode not in ("all", "new"):
            return Response({"error": "mode must be 'all' or 'new'"}, status=status.HTTP_400_BAD_REQUEST)
        if title_mode not in ("exact", "contains", "search", "regex"):
            return Response({"error": "title_mode must be one of exact, contains, search, regex"}, status=status.HTTP_400_BAD_REQUEST)
        if description_mode not in ("contains", "search", "regex"):
            return Response({"error": "description_mode must be one of contains, search, regex"}, status=status.HTTP_400_BAD_REQUEST)
        if not title.strip() and not description.strip():
            return Response({"error": "A title or description is required"}, status=status.HTTP_400_BAD_REQUEST)

        from apps.epg.query_utils import validate_program_text_query

        if title.strip() and title_mode != "exact":
            title_error = validate_program_text_query(
                "title",
                title,
                use_regex=(title_mode == "regex"),
                whole_words=(title_mode == "search"),
            )
            if title_error:
                return Response(
                    {"error": f"Invalid title pattern: {title_error}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        if description.strip():
            description_error = validate_program_text_query(
                "description",
                description,
                use_regex=(description_mode == "regex"),
                whole_words=(description_mode == "search"),
            )
            if description_error:
                return Response(
                    {"error": f"Invalid description pattern: {description_error}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Coerce / validate optional pinned channel
        pinned_channel_id = None
        if channel_id not in (None, ""):
            try:
                pinned_channel_id = int(channel_id)
            except (TypeError, ValueError):
                return Response({"error": "channel_id must be an integer"}, status=status.HTTP_400_BAD_REQUEST)
            if get_channel_for_user(request.user, id=pinned_channel_id) is None:
                return Response({"error": "channel_id does not exist"}, status=status.HTTP_400_BAD_REQUEST)

        untagged_is_new = bool(data.get("untagged_is_new"))

        rule_record = {
            "tvg_id": tvg_id,
            "mode": mode,
            "title": title,
            "title_mode": title_mode,
            "description": description,
            "description_mode": description_mode,
        }
        if mode == "new" and untagged_is_new:
            rule_record["untagged_is_new"] = True
        if pinned_channel_id is not None:
            rule_record["channel_id"] = pinned_channel_id
        if epg_source_id is not None:
            rule_record["epg_source_id"] = epg_source_id

        rules = CoreSettings.get_dvr_series_rules()
        # Upsert by (tvg_id, title, epg_source_id). Re-saving a legacy
        # unsourced rule from the editor with a source selected upgrades
        # that rule in place rather than creating a second copy.
        incoming_source = epg_source_id
        existing = next(
            (
                r for r in rules
                if str(r.get("tvg_id") or "") == tvg_id
                and str(r.get("title") or "") == title
                and parse_optional_epg_source_id(r.get("epg_source_id")) == incoming_source
            ),
            None
        )
        if existing is None and incoming_source is not None:
            existing = next(
                (
                    r for r in rules
                    if str(r.get("tvg_id") or "") == tvg_id
                    and str(r.get("title") or "") == title
                    and parse_optional_epg_source_id(r.get("epg_source_id")) is None
                ),
                None
            )
        if existing:
            existing.clear()
            existing.update(rule_record)
        else:
            rules.append(rule_record)
        CoreSettings.set_dvr_series_rules(rules)
        # Note: frontend calls the evaluate endpoint explicitly after creating
        # the rule, so do NOT fire evaluate_series_rules.delay() here to
        # avoid a race that creates duplicate recordings.
        return Response({"success": True, "rules": rules})

    @extend_schema(
        summary="Delete a series rule",
        description="Remove a series recording rule by tvg_id + title and clean up future scheduled recordings. Pass epg_source_id to delete only that source copy when the same title exists on more than one source.",
        parameters=[
            OpenApiParameter('tvg_id', str, OpenApiParameter.QUERY, required=False, description='Channel TVG ID (may be blank for title-only rules)'),
            OpenApiParameter('title', str, OpenApiParameter.QUERY, required=False, description='Series title'),
            OpenApiParameter('epg_source_id', int, OpenApiParameter.QUERY, required=False, description='Optional EPG source. When set, only the rule for that source is removed, and only recordings tagged with that source (plus untagged legacy snapshots) are cleaned up.'),
        ],
    )
    def delete(self, request):
        from apps.channels.managers import parse_optional_epg_source_id

        tvg_id = str(request.query_params.get("tvg_id") or "").strip()
        title = request.query_params.get("title")
        epg_source_id = parse_optional_epg_source_id(
            request.query_params.get("epg_source_id")
        )

        rules = CoreSettings.get_dvr_series_rules()

        def _matches(r):
            tvg_match = str(r.get("tvg_id") or "") == tvg_id
            title_match = title is None or str(r.get("title") or "") == title
            if not (tvg_match and title_match):
                return False
            if epg_source_id is None:
                return True
            # Recordings carry program.epg_source_id even when the rule does
            # not. A DVR "entire series" delete forwards that id and must
            # still match the unsourced rule.
            rule_source = parse_optional_epg_source_id(r.get("epg_source_id"))
            return rule_source is None or rule_source == epg_source_id

        deleted_rule = next((r for r in rules if _matches(r)), None)
        remaining = [r for r in rules if not _matches(r)]
        CoreSettings.set_dvr_series_rules(remaining)

        removed = 0
        if deleted_rule:
            from apps.channels.managers import future_recordings_for_series

            qs = future_recordings_for_series(
                tvg_id=deleted_rule.get("tvg_id") or "",
                title=deleted_rule.get("title") or "",
                epg_source_id=epg_source_id,
            )
            removed = qs.count()
            qs.delete()

        try:
            from core.utils import send_websocket_update
            send_websocket_update('updates', 'update', {
                "success": True, "type": "recordings_refreshed", "removed": removed,
            })
        except Exception:
            pass

        return Response({"success": True, "rules": remaining, "removed": removed})


class SeriesRulePreviewAPIView(APIView):
    """Preview which upcoming programs a series rule would match.

    Accepts the same payload as SeriesRulesAPIView.post but does not persist
    anything. Returns up to `limit` upcoming programs (default 25, max 100)
    within the standard 7-day evaluation horizon.
    """
    def get_permissions(self):
        return [IsAdminOrDVRManager()]

    @extend_schema(
        summary="Preview series rule matches",
        description="Return upcoming programs that the given rule would match without persisting the rule.",
        request=inline_serializer(
            name="SeriesRulePreviewRequest",
            fields={
                'tvg_id': serializers.CharField(required=False, allow_blank=True, help_text='Optional channel TVG ID. Omit to search across all channels.'),
                'mode': serializers.ChoiceField(choices=['all', 'new'], default='all', required=False),
                'untagged_is_new': serializers.BooleanField(required=False, default=False, help_text="mode 'new' only: treat a program tagged neither new nor previously-shown as new, for EPG feeds that only tag repeats"),
                'title': serializers.CharField(required=False),
                'title_mode': serializers.ChoiceField(choices=['exact', 'contains', 'search', 'regex'], default='exact', required=False),
                'description': serializers.CharField(required=False),
                'description_mode': serializers.ChoiceField(choices=['contains', 'search', 'regex'], default='contains', required=False),
                'epg_source_id': serializers.IntegerField(required=False, help_text='Optional EPG source, combined with tvg_id'),
                'limit': serializers.IntegerField(required=False, help_text='Max programs to return (default 25, max 100)'),
            },
        ),
    )
    def post(self, request):
        from apps.epg.models import ProgramData
        from apps.epg.query_utils import parse_text_query
        from apps.channels.managers import program_is_new_for_rule

        data = request.data or {}
        tvg_id = str(data.get("tvg_id") or "").strip()
        mode = (data.get("mode") or "all").lower()
        title = (data.get("title") or "").strip()
        title_mode = (data.get("title_mode") or "exact").lower()
        description = (data.get("description") or "").strip()
        description_mode = (data.get("description_mode") or "contains").lower()
        try:
            limit = int(data.get("limit") or 25)
        except (TypeError, ValueError):
            limit = 25
        limit = max(1, min(limit, 100))

        if not title and not description:
            return Response({"error": "A title or description is required"}, status=status.HTTP_400_BAD_REQUEST)

        now = timezone.now()
        horizon = now + timedelta(days=7)

        if tvg_id:
            from apps.channels.managers import (
                parse_optional_epg_source_id,
                resolve_epg_data_for_series_rule,
            )

            source_id = parse_optional_epg_source_id(data.get("epg_source_id"))
            resolved_epgs, epg_status = resolve_epg_data_for_series_rule(
                tvg_id, source_id
            )
            if epg_status:
                return Response({
                    "matches": [],
                    "total": 0,
                    "epg_found": epg_status != "no_epg_match",
                    "status": epg_status,
                })
            qs = ProgramData.objects.filter(
                epg_id__in=[e.id for e in resolved_epgs],
                end_time__gt=now,
                start_time__lte=horizon,
            )
        else:
            qs = ProgramData.objects.filter(end_time__gt=now, start_time__lte=horizon)

        if title:
            if title_mode == "exact":
                qs = qs.filter(title__iexact=title)
            else:
                qs = qs.filter(parse_text_query(
                    "title", title,
                    use_regex=(title_mode == "regex"),
                    whole_words=(title_mode == "search"),
                ))
        if description:
            qs = qs.filter(parse_text_query(
                "description", description,
                use_regex=(description_mode == "regex"),
                whole_words=(description_mode == "search"),
            ))

        qs = qs.distinct().order_by("start_time")

        # Apply "new" filter in Python (custom_properties JSON lookup), but only
        # over the bounded result set we already filtered down to.
        try:
            with transaction.atomic():
                # Small overshoot so mode=new filtering still has room to trim.
                candidates = list(qs[:limit * 4])
        except DataError as exc:
            return Response(
                {"error": f"Invalid search pattern: {exc}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        untagged_is_new = mode == "new" and bool(data.get("untagged_is_new"))
        if mode == "new":
            candidates = [
                p for p in candidates
                if program_is_new_for_rule(p.custom_properties, untagged_is_new)
            ]

        total = len(candidates)
        candidates = candidates[:limit]

        matches = []
        for p in candidates:
            cp = p.custom_properties or {}
            matches.append({
                "id": p.id,
                "tvg_id": p.tvg_id,
                "title": p.title,
                "sub_title": p.sub_title,
                "description": p.description,
                "start_time": p.start_time.isoformat(),
                "end_time": p.end_time.isoformat(),
                "season": cp.get("season"),
                "episode": cp.get("episode"),
                "is_new": program_is_new_for_rule(cp, untagged_is_new),
            })

        return Response({
            "matches": matches,
            "total": total,
            "limit": limit,
            "epg_found": True,
            "warn": total > 50,
        })


class EvaluateSeriesRulesAPIView(APIView):
    def get_permissions(self):
        return [IsAdminOrDVRManager()]

    @extend_schema(
        summary="Evaluate series rules",
        description="Trigger evaluation of series recording rules to find and schedule matching episodes. Can evaluate all rules or a specific channel.",
        request=inline_serializer(
            name="EvaluateSeriesRulesRequest",
            fields={
                "tvg_id": serializers.CharField(required=False, help_text="Optional: evaluate only rules for this channel TVG ID. If omitted, all rules are evaluated."),
            },
        ),
    )
    def post(self, request):
        tvg_id = request.data.get("tvg_id")
        # Run synchronously so UI sees results immediately
        result = evaluate_series_rules_impl(str(tvg_id)) if tvg_id else evaluate_series_rules_impl()
        return Response({"success": True, **result})


class BulkRemoveSeriesRecordingsAPIView(APIView):
    """Bulk remove scheduled recordings for a series rule.

    POST body:
      - tvg_id: required (EPG channel id)
      - title: optional (series title)
      - scope: 'title' (default) or 'channel'
    """
    def get_permissions(self):
        return [IsAdminOrDVRManager()]

    @extend_schema(
        summary="Bulk remove scheduled recordings for a series",
        description="Delete future scheduled recordings for a series rule. Useful for stopping a rule without losing the configuration. Matches by channel and optionally by series title.",
        request=inline_serializer(
            name="BulkRemoveSeriesRecordingsRequest",
            fields={
                "tvg_id": serializers.CharField(required=True, help_text="Channel TVG ID (required)"),
                "title": serializers.CharField(required=False, help_text="Series title - when scope=title, only recordings matching this title are removed"),
                "scope": serializers.ChoiceField(choices=["title", "channel"], default="title", required=False, help_text="title: remove only matching title on channel, channel: remove all future recordings on channel"),
                "epg_source_id": serializers.IntegerField(required=False, help_text="Optional EPG source. When set, only recordings tagged with that source (and untagged legacy snapshots) are removed."),
            },
        ),
    )
    def post(self, request):
        from apps.channels.managers import (
            future_recordings_for_series,
            parse_optional_epg_source_id,
        )

        tvg_id = str(request.data.get("tvg_id") or "").strip()
        title = request.data.get("title")
        scope = (request.data.get("scope") or "title").lower()
        epg_source_id = parse_optional_epg_source_id(
            request.data.get("epg_source_id")
        )
        if not tvg_id and not title:
            return Response({"error": "tvg_id or title is required"}, status=status.HTTP_400_BAD_REQUEST)

        qs = future_recordings_for_series(
            tvg_id=tvg_id,
            title=title if scope == "title" else "",
            epg_source_id=epg_source_id,
        )

        count = qs.count()
        qs.delete()
        try:
            from core.utils import send_websocket_update
            send_websocket_update('updates', 'update', {"success": True, "type": "recordings_refreshed", "removed": count})
        except Exception:
            pass
        return Response({"success": True, "removed": count})
