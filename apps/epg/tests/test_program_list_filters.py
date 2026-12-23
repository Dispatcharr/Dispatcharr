from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from drf_spectacular.drainage import GENERATOR_STATS
from drf_spectacular.generators import SchemaGenerator
from rest_framework import status
from rest_framework.test import APIClient

from apps.epg.models import EPGData, EPGSource, ProgramData

User = get_user_model()

PROGRAMS_URL = "/api/epg/programs/"
SEARCH_URL = "/api/epg/programs/search/"


class ProgramListFilterTests(TestCase):
    """Query params on /api/epg/programs/ must narrow the result set."""

    @classmethod
    def setUpTestData(cls):
        # Creating an active source fires a post_save that calls .delay().
        with patch("apps.epg.signals.refresh_epg_data.delay"):
            cls.epg_source = EPGSource.objects.create(
                name="Test Source", source_type="xmltv"
            )
        cls.epg_one = EPGData.objects.create(
            tvg_id="one.tv", name="Channel One", epg_source=cls.epg_source
        )
        cls.epg_two = EPGData.objects.create(
            tvg_id="two.tv", name="Channel Two", epg_source=cls.epg_source
        )

        now = timezone.now().replace(microsecond=0)
        cls.program_one = ProgramData.objects.create(
            epg=cls.epg_one,
            title="Programme On One",
            start_time=now,
            end_time=now + timedelta(hours=1),
        )
        cls.program_two = ProgramData.objects.create(
            epg=cls.epg_two,
            title="Programme On Two",
            start_time=now,
            end_time=now + timedelta(hours=1),
        )

    def setUp(self):
        self.user = User.objects.create_user(
            username="programfilteruser", password="testpass123", user_level=10
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _titles(self, response):
        # The program list endpoint is unpaginated.
        return sorted(program["title"] for program in response.data)

    def test_filter_epg_data_excludes_programs_from_other_epg_entries(self):
        response = self.client.get(PROGRAMS_URL, {"epg_data": self.epg_one.id})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._titles(response), ["Programme On One"])

    def test_filter_epg_data_with_unused_id_returns_nothing(self):
        unused_id = self.epg_two.id + 1000
        response = self.client.get(PROGRAMS_URL, {"epg_data": unused_id})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._titles(response), [])

    def test_filter_epg_data_rejects_a_non_numeric_value(self):
        response = self.client.get(PROGRAMS_URL, {"epg_data": "abc"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("epg_data", response.data)

    def test_filter_epg_data_rejects_a_fractional_id(self):
        """A fraction must not be truncated into another entry's programs."""
        response = self.client.get(PROGRAMS_URL, {"epg_data": f"{self.epg_one.id}.7"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("epg_data", response.data)

    def test_detail_lookup_respects_the_filter(self):
        """The filterset is viewset-wide, so get_object() applies it too.

        Conventional DRF: an existing program 404s when the URL carries an
        epg_data that does not match it.
        """
        matching = self.client.get(
            f"{PROGRAMS_URL}{self.program_one.id}/", {"epg_data": self.epg_one.id}
        )
        self.assertEqual(matching.status_code, status.HTTP_200_OK)

        mismatched = self.client.get(
            f"{PROGRAMS_URL}{self.program_one.id}/", {"epg_data": self.epg_two.id}
        )
        self.assertEqual(mismatched.status_code, status.HTTP_404_NOT_FOUND)

    def test_omitting_epg_data_returns_every_program(self):
        response = self.client.get(PROGRAMS_URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            self._titles(response), ["Programme On One", "Programme On Two"]
        )

    def test_search_action_does_not_advertise_the_list_filter(self):
        """search/ builds its own queryset, so it must not document epg_data.

        The search action never calls filter_queryset, so before
        filter_backends=[] was set on it, epg_data appeared in its generated
        schema while being silently ignored at runtime.
        """
        # The project's schema has pre-existing warnings; silence them so this
        # test's output stays readable.
        with GENERATOR_STATS.silence():
            schema = SchemaGenerator().get_schema(request=None, public=True)

        def query_params(path):
            return {
                parameter["name"]
                for parameter in schema["paths"][path]["get"].get("parameters", [])
            }

        self.assertIn("epg_data", query_params(PROGRAMS_URL))
        self.assertNotIn("epg_data", query_params(SEARCH_URL))
        # The action keeps its own documented parameters.
        self.assertIn("epg_source", query_params(SEARCH_URL))

    def test_search_action_ignores_epg_data_at_runtime(self):
        """Paired with the schema test: search/ really does not filter on it.

        This pins the absence of a feature, not a feature. Delete it if
        search/ ever gains a legitimate epg_data parameter of its own.
        """
        response = self.client.get(SEARCH_URL, {"epg_data": self.epg_one.id})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            sorted(program["title"] for program in response.data["results"]),
            ["Programme On One", "Programme On Two"],
        )
