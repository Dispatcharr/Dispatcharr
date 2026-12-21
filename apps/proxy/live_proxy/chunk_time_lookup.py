"""Shared Redis helpers for joining a reader behind the buffer head by stream time.

Chunk scores (end-of-chunk PTS/PCR for the input buffer, PublishedClock end for
fMP4) live in one sorted set: chunk index (member) to media seconds (score).
The join runs as a single Lua script (one EVALSHA round trip) instead of a
chain of GET / ZSCORE / ZRANGE calls from Python.

The wall-clock join used when Advanced stream analysis is off is unchanged and lives
in ``StreamBuffer``.
"""

# Chunks retained in a media-score zset. 16 per TTL second covers a high-bitrate
# 1MB chunk cadence for the Redis chunk lifetime without unbounded growth.
MEDIA_SCORE_CHUNKS_PER_TTL_SECOND = 16
MEDIA_SCORE_MIN_KEEP = 64
# How many chunk indexes to step back when the head itself has no score.
HEAD_SCORE_LOOKBACK = 8

# Behind-buffer-head join in one script.
#
# KEYS[1] = score zset (chunk_media_scores or fmp4 scores)
# KEYS[2] = buffer index key (published head)
# KEYS[3] = discontinuities zset (optional; ignored when ARGV[3] == 0)
# ARGV[1] = seconds_behind
# ARGV[2] = head_score_lookback (chunk indexes)
# ARGV[3] = use_discontinuity_era (1 or 0)
#
# Returns {chunk_index, target_media} to position at (caller subtracts 1 for
# last-consumed). target_media is head_score - behind for mid-chunk trim.
# Redis integer-replies truncate Lua numbers, so target_media is returned as a
# string to keep fractional PTS seconds. {-2} = no buffer head, {-1} = no
# scored member in era (after shallow fallback).
FIND_CHUNK_BEHIND_HEAD_LUA = """
local scores_key = KEYS[1]
local index_key = KEYS[2]
local disc_key = KEYS[3]
local behind = tonumber(ARGV[1])
local lookback = tonumber(ARGV[2])
if not lookback or lookback < 0 then
    lookback = 0
end
local use_disc = tonumber(ARGV[3])
if not use_disc then
    use_disc = 0
end

local head_raw = redis.call('GET', index_key)
if not head_raw then
    return {-2}
end
local head = tonumber(head_raw)
if not head or head <= 0 then
    return {-2}
end

local era_floor = 0
if use_disc == 1 then
    if redis.call('EXISTS', disc_key) == 1 then
        local discs = redis.call('ZREVRANGEBYSCORE', disc_key, head, '-inf', 'LIMIT', 0, 1)
        if #discs > 0 then
            era_floor = tonumber(discs[1])
        end
    end
end

local head_score = redis.call('ZSCORE', scores_key, tostring(head))
if not head_score then
    local low = era_floor
    if lookback > 0 then
        local bound = head - lookback
        if bound > low then
            low = bound
        end
    end
    for i = head - 1, low, -1 do
        local s = redis.call('ZSCORE', scores_key, tostring(i))
        if s then
            head_score = s
            break
        end
    end
end
if not head_score then
    return {-1}
end

local target = tonumber(head_score) - behind
-- tostring keeps fractional media seconds (Redis would truncate a number).
local target_s = tostring(target)
local result = redis.call('ZREVRANGEBYSCORE', scores_key, target, '-inf', 'LIMIT', 0, 64)
for _, member in ipairs(result) do
    if tonumber(member) >= era_floor then
        return {tonumber(member), target_s}
    end
end

local members = redis.call('ZRANGE', scores_key, 0, -1)
local min_idx = nil
for _, member in ipairs(members) do
    local idx = tonumber(member)
    if idx and idx >= era_floor then
        if not min_idx or idx < min_idx then
            min_idx = idx
        end
    end
end
if min_idx then
    return {min_idx, target_s}
end
return {-1}
"""


def _earliest_score_in_era(redis_client, key, era_floor):
    """PTS score at the lowest chunk index in ``key`` that is still in the era.

    Members are chunk indexes; zset order is by score, not index, so the first
    member is not necessarily the oldest chunk in the buffer.
    """
    if not key:
        return None
    rows = redis_client.zrange(key, 0, -1, withscores=True)
    min_idx = None
    score_at_min = None
    for member, score in rows or ():
        try:
            idx = int(member)
        except (TypeError, ValueError):
            continue
        if idx < era_floor:
            continue
        if min_idx is None or idx < min_idx:
            min_idx = idx
            score_at_min = float(score)
    return score_at_min


def media_score_depth_seconds(
    redis_client, scores_key, discontinuities_key, head, starts_key=None
):
    """Stream-time seconds from the oldest media in the current era to ``head``.

    End scores are the last PTS in each chunk. Start scores are the first PTS.
    Depth is head end minus the oldest start, so one chunk that spans 6 seconds
    counts as 6 seconds. Without a start score, that chunk's end score is used
    instead. Returns None when no scored chunk exists in the era.
    """
    if not redis_client or not scores_key:
        return None
    try:
        head = int(head)
    except (TypeError, ValueError):
        return None
    if head <= 0:
        return None

    era_floor = 1
    if discontinuities_key:
        discs = redis_client.zrevrangebyscore(
            discontinuities_key, head, "-inf", start=0, num=1
        )
        if discs:
            era_floor = max(era_floor, int(discs[0]))

    head_score = redis_client.zscore(scores_key, str(head))
    if head_score is None:
        low = max(era_floor, head - HEAD_SCORE_LOOKBACK)
        for i in range(head - 1, low - 1, -1):
            head_score = redis_client.zscore(scores_key, str(i))
            if head_score is not None:
                break
    if head_score is None:
        return None

    oldest = _earliest_score_in_era(redis_client, starts_key, era_floor)
    if oldest is None:
        oldest = _earliest_score_in_era(redis_client, scores_key, era_floor)
    if oldest is None:
        return None
    return max(0.0, float(head_score) - oldest)


def media_score_min_index(chunk_index, chunk_ttl):
    """Lowest chunk index still worth keeping in a media-score zset.

    Writers drop exactly one member per chunk (``min_index - 1``), so pruning
    is O(log N) with no scan of the set.
    """
    keep = max(MEDIA_SCORE_MIN_KEEP, int(chunk_ttl) * MEDIA_SCORE_CHUNKS_PER_TTL_SECOND)
    return max(0, int(chunk_index) - keep)


def behind_head_from_lua_result(result):
    """Map behind-head Lua return to ``(last_consumed, target_media)``.

    ``target_media`` is set when the script returned the join clock (stream-time
    trim). Error codes and legacy scalar returns yield ``(None, None)`` /
    ``(last_consumed, None)``.
    """
    if result is None:
        return None, None
    target = None
    if isinstance(result, (list, tuple)):
        if not result:
            return None, None
        code = int(result[0])
        if len(result) > 1 and result[1] is not None:
            target = float(result[1])
    else:
        code = int(result)
    if code == -2 or code == -1:
        return None, None
    return max(0, code - 1), target


def eval_behind_head_join(
    script,
    scores_key,
    index_key,
    disc_key,
    seconds_behind,
    *,
    use_discontinuity=False,
):
    """Run the behind-head Lua script; return ``(last_consumed, target_media)``.

    ``disc_key`` may be None when discontinuity eras are unused; the script
    still needs a placeholder key, so ``index_key`` is passed in that case.
    """
    if script is None or not scores_key or not index_key:
        return None, None
    result = script(
        keys=[scores_key, index_key, disc_key or index_key],
        args=[
            seconds_behind,
            HEAD_SCORE_LOOKBACK,
            1 if use_discontinuity and disc_key else 0,
        ],
    )
    return behind_head_from_lua_result(result)
