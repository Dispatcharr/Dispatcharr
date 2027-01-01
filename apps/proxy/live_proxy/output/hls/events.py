import json
import time

from ...redis_keys import RedisKeys
from ...utils import get_logger, log_system_event, resolve_channel_display_name

logger = get_logger()

_EVENT_FIELD = "hls_event"

_LUA_SET_IF_CLIENT_EXISTS = """
if redis.call('EXISTS', KEYS[1]) == 0 then
  return 0
end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
return 1
"""


def log_hls_connect(redis_client, channel_id, client_id, channel_name,
                    client_ip, user_agent, user=None):
    details = {
        "client_ip": client_ip,
        "client_id": client_id,
        "user_agent": user_agent[:100] if user_agent else None,
        "username": user.username if user else None,
    }
    try:
        stored = redis_client.eval(
            _LUA_SET_IF_CLIENT_EXISTS,
            1,
            RedisKeys.client_metadata(channel_id, client_id),
            _EVENT_FIELD,
            json.dumps({**details, "channel_name": channel_name,
                        "connected_at": time.time()}),
        )
        if not stored:
            return
        log_system_event("client_connect", channel_id=channel_id,
                         channel_name=channel_name, **details)
    except Exception as e:
        logger.error(f"Could not log client connect event: {e}")


def log_hls_disconnect(redis_client, channel_id, client_id):
    try:
        client_key = RedisKeys.client_metadata(channel_id, client_id)
        # One transaction, so two workers removing the client log it once.
        pipe = redis_client.pipeline()
        pipe.hget(client_key, _EVENT_FIELD)
        pipe.hdel(client_key, _EVENT_FIELD)
        raw, claimed = pipe.execute()
        if not claimed:
            return
        details = json.loads(raw)
        duration = round(time.time() - details.pop("connected_at"), 2)
        channel_name = resolve_channel_display_name(
            channel_id, details.pop("channel_name"), redis_client
        )
        log_system_event("client_disconnect", channel_id=channel_id,
                         channel_name=channel_name, duration=duration, **details)
    except Exception as e:
        logger.error(f"Could not log client disconnect event: {e}")


def log_hls_disconnects(redis_client, channel_id):
    try:
        client_ids = redis_client.smembers(RedisKeys.clients(channel_id)) or ()
    except Exception as e:
        logger.error(f"Could not log client disconnect events: {e}")
        return
    for client_id in client_ids:
        log_hls_disconnect(redis_client, channel_id, client_id)
