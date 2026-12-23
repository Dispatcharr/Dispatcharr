"""
Stream measurement for the manual "Refresh Stream Info" button.

Steps:
    1. Reserve one provider connection.
    2. Let FFmpeg read a few seconds of the stream, without transcoding.
    3. Read the video, audio and bitrate details from FFmpeg's log.
    4. Save them on the stream and free the connection.
"""

import logging
import os
import re
import select
import time

from django.db import close_old_connections

from apps.m3u.connection_pool import release_profile_slot, reserve_profile_slot
from core.utils import RedisClient

logger = logging.getLogger(__name__)

MEASURE_SECONDS = 6   # how much of the stream to read
TIMEOUT_SECONDS = 25  # give up after this, including connection time

VIDEO_FIELDS = (
    "video_codec",
    "resolution",
    "source_fps",
    "pixel_format",
    "video_bitrate",
)
AUDIO_FIELDS = (
    "audio_codec",
    "audio_channels",
    "audio_bitrate",
    "sample_rate",
    "audio_language",
)


class StreamMeasurementError(Exception):
    """A failure to show to the user, with the HTTP status to return."""

    def __init__(self, message, status_code):
        super().__init__(message)
        self.status_code = status_code


# ── Main function (called by the API) ────────────────────────────────────────


def measure_stream(stream):
    """Measure one stream and save the result in its stream_stats."""
    from apps.proxy.live_proxy.services.channel_service import ChannelService

    if not stream.m3u_account:
        raise StreamMeasurementError("Stream has no M3U account", 400)

    redis_client = RedisClient.get_client()
    profile = reserve_connection(stream.m3u_account, redis_client)
    try:
        url, user_agent = get_stream_source(stream, profile)
        # Do not hold a database connection while FFmpeg is reading.
        close_old_connections()
        ffmpeg_log = run_ffmpeg(url, user_agent)
    finally:
        release_profile_slot(profile.id, redis_client)

    stats = read_stats(ffmpeg_log)
    if "video_codec" not in stats and "audio_codec" not in stats:
        logger.warning(
            "Could not measure stream %s: %s", stream.id, ffmpeg_log[-500:]
        )
        raise StreamMeasurementError("FFmpeg could not read this stream", 502)

    if not ChannelService.flush_probe_stats(stream.id, stats):
        raise StreamMeasurementError("Could not save the stream info", 500)


# ── Step 1: provider connection and URL ──────────────────────────────────────


def reserve_connection(account, redis_client):
    """Reserve a connection on the first free profile, default profile first."""
    profiles = account.profiles.filter(is_active=True).order_by("-is_default", "id")
    for profile in profiles:
        reserved, _count, _reason = reserve_profile_slot(profile, redis_client)
        if reserved:
            return profile

    raise StreamMeasurementError(
        "All provider connections are in use. Try again later.", 409
    )


def get_stream_source(stream, profile):
    """Return the same URL and user agent that playback would use."""
    from apps.proxy.live_proxy.url_utils import _resolve_live_stream_url
    from apps.proxy.live_proxy.utils import expand_random_user_agent

    account = stream.m3u_account
    url = _resolve_live_stream_url(stream, account, profile)
    if not url:
        raise StreamMeasurementError("Could not resolve the stream URL", 400)

    return url, expand_random_user_agent(account.get_user_agent_string())


# ── Step 2: run FFmpeg ───────────────────────────────────────────────────────


def build_ffmpeg_command(url, user_agent):
    command = ["ffmpeg", "-hide_banner", "-nostdin"]

    # FFmpeg rejects -user_agent for UDP and RTSP inputs.
    if user_agent and url.lower().startswith(("http://", "https://")):
        command += ["-user_agent", user_agent]

    command += ["-i", url]
    command += ["-t", str(MEASURE_SECONDS)]
    command += ["-c", "copy"]         # no transcoding
    command += ["-copyinkf"]          # also count video before the first keyframe
    command += ["-f", "null", "-"]    # discard the output
    return command


def run_ffmpeg(url, user_agent):
    """Run FFmpeg and return its log. It is stopped after TIMEOUT_SECONDS."""
    # Python's subprocess module hangs under gevent + uWSGI, so use the same
    # helper as the live proxy.
    from apps.proxy.live_proxy.utils import posix_spawn_proc

    process = posix_spawn_proc(build_ffmpeg_command(url, user_agent))
    try:
        log = read_until_closed(process.stderr, TIMEOUT_SECONDS)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        process.stdin.close()
        process.stdout.close()
        process.stderr.close()

    return log.decode("utf-8", errors="ignore")


def read_until_closed(pipe, timeout):
    """Read a non-blocking pipe until it closes or the timeout passes."""
    data = b""
    deadline = time.monotonic() + timeout

    while True:
        time_left = deadline - time.monotonic()
        if time_left <= 0:
            return data

        ready, _, _ = select.select([pipe], [], [], time_left)
        if not ready:
            return data

        try:
            chunk = os.read(pipe.fileno(), 4096)
        except BlockingIOError:
            continue
        if not chunk:
            return data
        data += chunk


# ── Step 3: read the details from FFmpeg's log ───────────────────────────────


def read_stats(ffmpeg_log):
    """Return the same stream_stats fields that normal playback saves."""
    # Before "Output #0" is what the provider sends. After it is the result.
    input_log, _, output_log = ffmpeg_log.partition("Output #0")

    stats = {}
    stats.update(read_input_type(input_log))
    stats.update(read_video(input_log, find_selected_streams(ffmpeg_log)))
    stats.update(read_audio(input_log))

    # Live streams rarely declare a video bitrate, so prefer the measured one.
    measured_bitrate = calculate_video_bitrate(output_log)
    if measured_bitrate:
        stats["video_bitrate"] = measured_bitrate

    return stats


def find_lines(log, line_type):
    """Return the log lines of one type: "input", "video" or "audio"."""
    from apps.proxy.live_proxy.services.log_parsers import FFmpegLogParser

    parser = FFmpegLogParser()
    lines = [line.strip() for line in log.splitlines()]
    return [line for line in lines if parser.can_parse(line) == line_type]


def pick_fields(source, fields):
    return {name: source[name] for name in fields if source.get(name) is not None}


def read_input_type(input_log):
    """Return the container type, for example mpegts or hls."""
    from apps.proxy.live_proxy.services.log_parsers import FFmpegLogParser

    for line in find_lines(input_log, "input"):
        return FFmpegLogParser().parse_input_format(line) or {}
    return {}


def find_selected_streams(ffmpeg_log):
    """Return the input stream numbers FFmpeg chose to read."""
    # Logged as "Stream #0:1 -> #0:0 (copy)". Depending on the FFmpeg version
    # this comes before or after "Output #0", so search the whole log.
    return re.findall(r"Stream #0:(\d+) -> #0:\d+ \(copy\)", ffmpeg_log)


def read_video(input_log, selected_streams):
    from apps.proxy.live_proxy.services.log_parsers import FFmpegLogParser

    lines = find_lines(input_log, "video")
    if not lines:
        return {}

    # An HLS playlist can list several qualities. Use the one FFmpeg selected.
    selected_line = lines[0]
    for line in lines:
        index = re.search(r"Stream #0:(\d+)", line)
        if index and index.group(1) in selected_streams:
            selected_line = line
            break

    video = FFmpegLogParser().parse_video_stream(selected_line) or {}
    return pick_fields(video, VIDEO_FIELDS)


def read_audio(input_log):
    """Return every audio track, plus the details of the best one."""
    from apps.proxy.live_proxy.services.log_parsers import (
        FFmpegLogParser,
        merge_audio_track,
        select_best_audio_track,
    )

    tracks = []
    for line in find_lines(input_log, "audio"):
        audio = FFmpegLogParser().parse_audio_stream(line)
        if audio and "audio_track" in audio:
            tracks = merge_audio_track(tracks, audio["audio_track"])

    if not tracks:
        return {}

    best_track = select_best_audio_track(tracks)
    return {"audio_streams": tracks, **pick_fields(best_track, AUDIO_FIELDS)}


def calculate_video_bitrate(output_log):
    """Return the video bitrate in kbps, or None if it was not measured."""
    # FFmpeg ends with "time=00:00:06.00" and "video:3000kB" (KiB in FFmpeg 7).
    times = re.findall(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", output_log)
    size = re.search(r"\bvideo:(\d+)(?:kB|KiB)", output_log)
    if not times or not size:
        return None

    hours, minutes, seconds = times[-1]
    duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    kilobits = int(size.group(1)) * 1024 * 8 / 1000
    if duration < 1 or kilobits == 0:
        return None

    return round(kilobits / duration, 1)
