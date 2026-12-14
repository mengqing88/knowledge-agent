"""Atomic, conservative 60-second RPM/estimated-TPM reservations in Redis."""
import hashlib
import math
from functools import lru_cache
from uuid import uuid4

import redis

from app.core.errors import ProviderError

# Redis TIME is shared by workers; admission and expiry are one atomic script.
# Reservations are not refunded: a lost response may still have consumed tokens.
ADMIT = """
local stamp = redis.call('TIME')
local now = tonumber(stamp[1]) * 1000 + math.floor(tonumber(stamp[2]) / 1000)
local until_ms = tonumber(redis.call('HGET', KEYS[4], 'until_ms') or 0)
if until_ms > now then return {0, 0, 0, until_ms - now, 'cooldown'} end
redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', now)
local ceiling = tonumber(ARGV[5])
local cap = math.min(ceiling, tonumber(redis.call('HGET', KEYS[4], 'cap') or ceiling))
local pressure = tonumber(redis.call('HGET', KEYS[4], 'pressure') or 0)
local active = redis.call('ZCARD', KEYS[3])
if active >= cap then return {0, 0, 0, 500, 'concurrency'} end
local expired = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', now - 60000)
for _, id in ipairs(expired) do redis.call('HDEL', KEYS[2], id) end
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - 60000)
local count = redis.call('ZCARD', KEYS[1])
local used = 0
for _, value in ipairs(redis.call('HVALS', KEYS[2])) do used = used + tonumber(value) end
local rpm, tpm, requested = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
if count + 1 > rpm or used + requested > tpm then
  local remaining_count, remaining_tokens = count, used
  local reservations = redis.call('ZRANGE', KEYS[1], 0, -1, 'WITHSCORES')
  for i = 1, #reservations, 2 do
    remaining_count = remaining_count - 1
    remaining_tokens = remaining_tokens - tonumber(redis.call('HGET', KEYS[2], reservations[i]) or 0)
    if remaining_count + 1 <= rpm and remaining_tokens + requested <= tpm then
      return {0, count, used, tonumber(reservations[i + 1]) + 60000 - now}
    end
  end
  return {0, count, used, 60000}
end
redis.call('ZADD', KEYS[1], now, ARGV[4])
redis.call('HSET', KEYS[2], ARGV[4], ARGV[3])
redis.call('PEXPIRE', KEYS[1], 61000)
redis.call('PEXPIRE', KEYS[2], 61000)
redis.call('ZADD', KEYS[3], now + tonumber(ARGV[6]), ARGV[4])
if redis.call('PTTL', KEYS[3]) < tonumber(ARGV[6]) then
  redis.call('PEXPIRE', KEYS[3], ARGV[6])
end
return {1, count + 1, used + requested, 0, cap, active + 1, pressure}
"""

# Only the holder of a live slot can report feedback, once. Stale completions
# cannot erase a newer cooldown. RPM/TPM reservations are never refunded.
FINISH = """
local stamp = redis.call('TIME')
local now = tonumber(stamp[1]) * 1000 + math.floor(tonumber(stamp[2]) / 1000)
local expiry = tonumber(redis.call('ZSCORE', KEYS[1], ARGV[1]) or 0)
if redis.call('ZREM', KEYS[1], ARGV[1]) == 0 or expiry <= now then return {} end
local ceiling = tonumber(ARGV[2])
local cap = math.min(ceiling, tonumber(redis.call('HGET', KEYS[2], 'cap') or ceiling))
local pressure = tonumber(redis.call('HGET', KEYS[2], 'pressure') or 0)
local wins = tonumber(redis.call('HGET', KEYS[2], 'wins') or 0)
local until_ms = tonumber(redis.call('HGET', KEYS[2], 'until_ms') or 0)
if ARGV[3] == 'limited' then
  if now >= until_ms then
    cap = math.max(1, math.floor(cap / 2))
    pressure = math.min(8, pressure + 1)
  end
  until_ms = math.max(until_ms, now + tonumber(ARGV[4]))
  wins = 0
elseif ARGV[3] == 'ok' and now >= until_ms and tonumber(ARGV[5]) == pressure then
  wins = wins + 1
  if wins >= math.max(2, cap) then
    cap = math.min(ceiling, cap + 1)
    pressure = math.max(0, pressure - 1)
    wins = 0
  end
else
  return {}
end
redis.call('HSET', KEYS[2], 'cap', cap, 'pressure', pressure, 'wins', wins, 'until_ms', until_ms)
redis.call('PEXPIRE', KEYS[2], math.max(0, until_ms-now) + 300000)
return {cap, pressure}
"""


class ProviderQuotaExceeded(ProviderError):
    def __init__(self, retry_after_ms, reason="quota"):
        super().__init__("等待模型共享配额超出可用时间，请重试", "provider_quota_exceeded", True)
        self.retry_after_seconds = retry_after_ms / 1000
        self.reason = reason


@lru_cache(maxsize=8)
def client_for(url):
    return redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2, decode_responses=True)


def reserve(settings, base_url, api_key, estimated_tokens):
    if not settings.provider_quota_enabled:
        return None
    if estimated_tokens > settings.provider_quota_tpm:
        raise ProviderError("请求估算 Token 超过共享配额上限，未发送请求", "provider_quota_request")
    # A credential and base URL share a pool across roles, models and inference endpoints.
    identity = hashlib.sha256(f"{base_url.rstrip('/')}:{api_key}".encode()).hexdigest()
    prefix = f"{settings.provider_quota_namespace}:{{{identity}}}"
    try:
        slot = uuid4().hex
        admitted, requests, tokens, retry_after_ms, *details = client_for(settings.provider_quota_redis_url).eval(
            ADMIT, 4, f"{prefix}:requests", f"{prefix}:tokens", f"{prefix}:active", f"{prefix}:pressure",
            settings.provider_quota_rpm, settings.provider_quota_tpm, estimated_tokens, slot,
            settings.provider_max_inflight, (settings.model_timeout_seconds + 5) * 1000)
    except redis.RedisError:
        raise ProviderError("共享配额服务不可用，未发送模型请求", "provider_quota_unavailable") from None
    if not admitted:
        raise ProviderQuotaExceeded(retry_after_ms, *details)
    cap, active, pressure = details
    return {"pool": identity, "requests_in_window": requests, "reserved_tokens_in_window": tokens,
            "inflight_limit": cap, "inflight": active, "pressure": pressure, "_slot": slot}


def finish_reservation(settings, quota, outcome, delay=0.):
    if not quota or "_slot" not in quota:
        return
    prefix = f"{settings.provider_quota_namespace}:{{{quota['pool']}}}"
    try:
        # Protect Redis integer expiry from pathological upstream values.
        client_for(settings.provider_quota_redis_url).eval(
            FINISH, 2, f"{prefix}:active", f"{prefix}:pressure", quota["_slot"],
            settings.provider_max_inflight, outcome, math.ceil(min(delay, 86400 * 365) * 1000), quota["pressure"])
    except redis.RedisError:
        # The HTTP call may already have succeeded. Don't replay it if only
        # accounting failed. Admission still fails closed and slots expire.
        return False
    return True
