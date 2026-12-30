"""Redis 6.2.20 model-control Lua scripts (TASK-006).

所有脚本只通过显式 KEYS 访问 Redis；key 由 `muad_contracts.model_control` 构造并在客户端
校验同租户/同 slot。脚本内禁止动态拼 key；时间一律 `redis.call('TIME')`；每个写/租约脚本先
读取 `INFO server` 比对 `meta.server_run_id` / `schema` / `control_state`，异常时置
`AUTO_RECOVERING` 并返回可重试 `CONTROL_RECOVERING`；不执行 `WAIT`。
"""

from __future__ import annotations

_COMMON = r"""
local function now_ms()
  if redis.replicate_commands then redis.replicate_commands() end
  local t = redis.call('TIME')
  return tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end

local function hgetall_map(key)
  local vals = redis.call('HGETALL', key)
  local out = {}
  for i = 1, #vals, 2 do out[vals[i]] = vals[i + 1] end
  return out
end

local function reply(t)
  return cjson.encode(t)
end

local function err(code, extra)
  local t = {ok = false, code = code}
  if extra then
    for k, v in pairs(extra) do t[k] = v end
  end
  return reply(t)
end

local function present(v)
  return v ~= nil and v ~= cjson.null
end

local function s_or_empty(v)
  if present(v) then return tostring(v) end
  return ''
end

local function leader_ok(leader_key, owner)
  return owner ~= nil and owner ~= cjson.null and redis.call('GET', leader_key) == owner
end

local function recovery_guard(meta_key, leader_key, p)
  local meta = hgetall_map(meta_key)
  local gen = tonumber(meta['gen'] or '0') or 0
  if meta['schema'] ~= 'v1' or meta['control_state'] ~= 'AUTO_RECOVERING'
      or meta['recovery_id'] ~= p.recovery_id or gen ~= p.gen
      or not leader_ok(leader_key, p.owner) then
    return nil, gen
  end
  return meta, gen
end

local function guard(meta_key)
  local now = now_ms()
  local info = redis.call('INFO', 'server')
  local run_id = string.match(info, 'run_id:([0-9a-f]+)') or ''
  local meta = hgetall_map(meta_key)
  local gen = tonumber(meta['gen'] or '0') or 0
  if (not meta['server_run_id']) or meta['server_run_id'] ~= run_id or meta['schema'] ~= 'v1' then
    gen = gen + 1
    redis.call(
      'HSET', meta_key, 'server_run_id', run_id, 'schema', 'v1',
      'gen', tostring(gen), 'control_state', 'AUTO_RECOVERING',
      'recovery_started_ms', tostring(now)
    )
    return now, nil, gen
  end
  if meta['control_state'] ~= 'READY' then
    return now, nil, gen
  end
  return now, meta, gen
end
"""

RESERVE = _COMMON + r"""
local p = cjson.decode(ARGV[1])
local now, meta, gen = guard(KEYS[p.ki.meta])
if not meta then return err('CONTROL_RECOVERING') end
local lease_key = KEYS[p.ki.lease]
local lease = hgetall_map(lease_key)

if lease['state'] == 'ACTIVE' then
  local actor = s_or_empty(p.task_actor_user_id)
  if lease['deadline_ms'] ~= tostring(p.deadline_ms)
      or lease['owner_type'] ~= p.owner_type
      or lease['owner_id'] ~= p.owner_id
      or lease['lease_owner'] ~= p.lease_owner
      or lease['workload'] ~= p.workload
      or lease['task_actor_user_id'] ~= actor
      or tonumber(lease['reserved_tokens'] or '0') ~= p.reserved_tokens then
    return err('MODEL_CALL_LEASE_LOST')
  end
  if tonumber(lease['deadline_ms']) <= now then return err('MODEL_WAIT_TIMEOUT') end
  if tonumber(lease['lease_until_ms'] or '0') <= now then return err('MODEL_CALL_LEASE_LOST') end
  return reply({
    ok = true, code = 'REUSED', reuse = true,
    reservation_id = lease['reservation_id'], epoch = tonumber(lease['epoch']),
    lease_owner = lease['lease_owner'], state = lease['state'],
    issued_ms = tonumber(lease['issued_ms']), lease_until_ms = tonumber(lease['lease_until_ms']),
    deadline_ms = tonumber(lease['deadline_ms']), reserved_tokens = tonumber(lease['reserved_tokens']),
    deployment_id = lease['deployment_id'], credential_id = lease['credential_id'],
    credential_revision = tonumber(lease['credential_revision']),
    key_resource_id = lease['key_resource_id'],
    quota_group_id = lease['quota_group_id'] ~= '' and lease['quota_group_id'] or cjson.null,
    routing = redis.call('GET', KEYS[p.ki.reservation]) or ''
  })
end
if next(lease) ~= nil then return err('MODEL_CALL_LEASE_LOST') end
if p.unknown_limit ~= nil and p.unknown_limit ~= cjson.null
    and redis.call('ZCARD', KEYS[p.ki.unknown_index]) >= p.unknown_limit then
  return err('MODEL_CAPACITY_UNAVAILABLE', {reason = 'UNKNOWN_BACKLOG'})
end
if p.max_retained_attempts ~= nil and p.max_retained_attempts ~= cjson.null then
  local retained = redis.call('ZCARD', KEYS[p.ki.settled_index])
    + redis.call('ZCARD', KEYS[p.ki.active])
    + redis.call('ZCARD', KEYS[p.ki.unknown_index])
  if retained >= p.max_retained_attempts then
    return err('MODEL_CAPACITY_UNAVAILABLE', {reason = 'CONTROL_BACKLOG'})
  end
end
if p.deadline_ms <= now then return err('MODEL_WAIT_TIMEOUT') end
local lease_until = math.min(now + p.lease_ttl_ms, p.deadline_ms)
if lease_until <= now then return err('MODEL_WAIT_TIMEOUT') end

local window_ms = p.window_ms or 60000
local span_ms = window_ms * 2
local bucket = math.floor(now / window_ms) * window_ms
local dispatch_key = KEYS[p.ki.dispatch]
local epoch_sec = p.dispatch_epoch_sec or 60
local epoch_number = math.floor(now / (epoch_sec * 1000))

local function cap_load(cap_idx, max_inflight, rpm, tpm, busy)
  if not present(cap_idx) then return nil, 0, 1 end
  if present(tpm) and tpm and p.reserved_tokens > tpm then return 'REQUEST_TOO_LARGE' end
  if not present(max_inflight) or not max_inflight or max_inflight <= 0 then return busy end
  local h = hgetall_map(KEYS[cap_idx])
  local inflight = tonumber(h['inflight'] or '0') or 0
  local req = tonumber(h['req'] or '0') or 0
  local tokens = tonumber(h['tokens'] or '0') or 0
  local win = tonumber(h['win_start_ms'] or '0') or 0
  if bucket - win >= span_ms then
    win = bucket; req = 0; tokens = 0
  end
  if inflight + 1 > max_inflight then return busy end
  if (present(rpm) and rpm and req + 1 > rpm)
      or (present(tpm) and tpm and tokens + p.reserved_tokens > tpm) then
    return busy == 'GROUP_BUSY' and 'GROUP_WINDOW' or busy
  end
  return nil, inflight, max_inflight
end

local best = nil
local best_score = nil
local best_ratio = nil
local best_last = nil
local best_dep = nil
local denial = nil
local enabled_count = 0
for i, cand in ipairs(p.candidates) do
  if cand.enabled then
    enabled_count = enabled_count + 1
    local reason, group_inflight, group_max = cap_load(
      cand.group_cap_idx, cand.group_max_inflight, cand.group_rpm, cand.group_tpm, 'GROUP_BUSY'
    )
    local key_inflight, key_max
    if not reason then
      reason, key_inflight, key_max = cap_load(
        cand.key_cap_idx, cand.key_max_inflight, cand.key_rpm, cand.key_tpm, 'KEY_BUSY'
      )
    end
    if reason then
      denial = denial and denial ~= reason and 'POOL_BUSY' or reason
    else
      local field = 'd:' .. cand.deployment_id
      local stored_epoch = tonumber(redis.call('HGET', dispatch_key, field .. ':epoch') or '0') or 0
      local count = 0
      if stored_epoch == epoch_number then
        count = tonumber(redis.call('HGET', dispatch_key, field .. ':count') or '0') or 0
      end
      local last_ms = tonumber(redis.call('HGET', dispatch_key, field .. ':last_picked_ms') or '0') or 0
      local weight = tonumber(cand.weight) or 1
      if weight <= 0 then weight = 1 end
      local ratio = key_inflight / key_max
      if present(cand.group_cap_idx) and group_max > 0 and group_max < key_max then
        ratio = group_inflight / group_max
      end
      local score = count / weight
      local better = false
      if best == nil then
        better = true
      elseif score ~= best_score then
        better = score < best_score
      elseif ratio ~= best_ratio then
        better = ratio < best_ratio
      elseif last_ms ~= best_last then
        better = last_ms < best_last
      else
        better = cand.deployment_id < best_dep
      end
      if better then
        best = i
        best_score = score
        best_ratio = ratio
        best_last = last_ms
        best_dep = cand.deployment_id
      end
    end
  end
end
if enabled_count == 0 then return err('MODEL_DISABLED') end
if best == nil then return err('MODEL_CAPACITY_UNAVAILABLE', {reason = denial}) end
if p.workload == 'BACKGROUND' and p.wait_since_ms ~= nil and p.wait_since_ms ~= cjson.null then
  local interactive, background = 0, 0
  for _, cand in ipairs(p.candidates) do
    interactive = interactive + redis.call('ZCOUNT', KEYS[cand.interactive_idx], '(' .. tostring(now), '+inf')
    background = background + redis.call('ZCOUNT', KEYS[cand.background_idx], '(' .. tostring(now), '+inf')
  end
  local aging_ms = (p.aging_interval_sec or 30) * 1000
  local aged = p.wait_since_ms ~= nil and p.wait_since_ms ~= cjson.null
      and (now - p.wait_since_ms) >= aging_ms
  if not aged and (interactive + background) > 0 then
    local iw = p.interactive_weight or 8
    local bw = p.background_weight or 1
    if (background + 1) * iw > (interactive + 1) * bw then
      return err('MODEL_CAPACITY_UNAVAILABLE', {reason = 'WORKLOAD_SHARE'})
    end
  end
end
local chosen = p.candidates[best]

local function admit(cap_idx, max_inflight, rpm, tpm)
  if not present(cap_idx) then return end
  local key = KEYS[cap_idx]
  local h = hgetall_map(key)
  local inflight = tonumber(h['inflight'] or '0') or 0
  local req = tonumber(h['req'] or '0') or 0
  local tokens = tonumber(h['tokens'] or '0') or 0
  local win = tonumber(h['win_start_ms'] or '0') or 0
  if bucket - win >= span_ms then
    win = bucket; req = 0; tokens = 0
  end
  redis.call(
    'HSET', key, 'inflight', tostring(inflight + 1), 'req', tostring(req + 1),
    'tokens', tostring(tokens + p.reserved_tokens), 'win_start_ms', tostring(win),
    'gen', tostring(gen)
  )
end
admit(chosen.key_cap_idx, chosen.key_max_inflight, chosen.key_rpm, chosen.key_tpm)
admit(chosen.group_cap_idx, chosen.group_max_inflight, chosen.group_rpm, chosen.group_tpm)

local field = 'd:' .. chosen.deployment_id
local stored_epoch = tonumber(redis.call('HGET', dispatch_key, field .. ':epoch') or '0') or 0
local old_count = 0
if stored_epoch == epoch_number then
  old_count = tonumber(redis.call('HGET', dispatch_key, field .. ':count') or '0') or 0
end
local new_count = old_count + 1
redis.call(
  'HSET', dispatch_key, field .. ':epoch', tostring(epoch_number),
  field .. ':count', tostring(new_count), field .. ':last_picked_ms', tostring(now)
)

local routing = {
  schema_version = 1,
  call_attempt_id = p.attempt_id,
  reservation_id = p.reservation_id,
  owner_type = p.owner_type,
  owner_id = p.owner_id,
  workload = p.workload,
  model_id = p.model_id,
  policy_hash = p.policy_hash,
  deployment_id = chosen.deployment_id,
  credential_id = chosen.credential_id,
  credential_revision = chosen.credential_revision,
  key_resource_id = chosen.key_resource_id,
  quota_group_id = cjson.null,
  task_actor_user_id = cjson.null,
  task_execution_id = cjson.null,
}
if present(chosen.quota_group_id) then
  routing.quota_group_id = chosen.quota_group_id
end
if p.owner_type == 'TASK' then
  routing.task_actor_user_id = p.task_actor_user_id
  routing.task_execution_id = p.owner_id
elseif present(p.task_actor_user_id) then
  routing.task_actor_user_id = cjson.null
end
local routing_json = cjson.encode(routing)
redis.call('SET', KEYS[p.ki.reservation], routing_json)
local qg = ''
if present(chosen.quota_group_id) then qg = chosen.quota_group_id end
redis.call(
  'HSET', lease_key,
  'state', 'ACTIVE', 'epoch', '1', 'owner_type', p.owner_type, 'owner_id', p.owner_id,
  'task_actor_user_id', s_or_empty(p.task_actor_user_id), 'workload', p.workload,
  'reservation_id', p.reservation_id, 'deployment_id', chosen.deployment_id,
  'credential_id', chosen.credential_id,
  'credential_revision', tostring(chosen.credential_revision),
  'key_resource_id', chosen.key_resource_id, 'quota_group_id', qg,
  'reserved_tokens', tostring(p.reserved_tokens), 'issued_ms', tostring(now),
  'lease_until_ms', tostring(lease_until), 'deadline_ms', tostring(p.deadline_ms),
  'lease_owner', p.lease_owner, 'gen', tostring(gen),
  'task_execution_id', (p.owner_type == 'TASK' and p.owner_id or '')
)
redis.call('ZADD', KEYS[p.ki.active], lease_until, p.attempt_id)
redis.call('ZADD', KEYS[chosen.workload_idx], lease_until, p.attempt_id)
redis.call('SADD', KEYS[chosen.live_cred_idx], p.attempt_id)
if present(chosen.live_group_idx) then redis.call('SADD', KEYS[chosen.live_group_idx], p.attempt_id) end
return reply({
  ok = true, code = 'OK', reuse = false,
  reservation_id = p.reservation_id, epoch = 1, lease_owner = p.lease_owner,
  state = 'ACTIVE', issued_ms = now, lease_until_ms = lease_until,
  deadline_ms = p.deadline_ms, reserved_tokens = p.reserved_tokens,
  deployment_id = chosen.deployment_id, credential_id = chosen.credential_id,
  credential_revision = chosen.credential_revision, key_resource_id = chosen.key_resource_id,
  quota_group_id = chosen.quota_group_id, routing = routing_json,
  dispatch_epoch = epoch_number, dispatch_count = new_count
})
"""

RENEW = _COMMON + r"""
local p = cjson.decode(ARGV[1])
local now, meta, gen = guard(KEYS[p.ki.meta])
if not meta then return err('CONTROL_RECOVERING') end
local lease_key = KEYS[p.ki.lease]
local lease = hgetall_map(lease_key)
if next(lease) == nil then return err('MODEL_CALL_LEASE_LOST') end
if lease['state'] ~= 'ACTIVE' then return err('MODEL_CALL_LEASE_LOST') end
if tonumber(lease['epoch']) ~= p.epoch
    or lease['lease_owner'] ~= p.lease_owner
    or lease['owner_type'] ~= p.owner_type
    or lease['owner_id'] ~= p.owner_id
    or lease['task_actor_user_id'] ~= s_or_empty(p.task_actor_user_id) then
  return err('MODEL_CALL_LEASE_LOST')
end
local old_until = tonumber(lease['lease_until_ms']) or 0
local deadline = tonumber(lease['deadline_ms']) or 0
if old_until <= now or deadline <= now then return err('MODEL_CALL_LEASE_LOST') end
if p.requested_deadline_ms ~= nil and p.requested_deadline_ms ~= cjson.null then
  if p.requested_deadline_ms <= now then return err('MODEL_WAIT_TIMEOUT') end
  if p.requested_deadline_ms < deadline then deadline = p.requested_deadline_ms end
end
local new_until = math.max(old_until, math.min(now + p.lease_ttl_ms, deadline))
redis.call('HSET', lease_key, 'lease_until_ms', tostring(new_until), 'gen', tostring(gen))
redis.call('ZADD', KEYS[p.ki.active], new_until, p.attempt_id)
redis.call('ZADD', KEYS[p.ki.workload], new_until, p.attempt_id)
return reply({
  ok = true, code = 'OK', state = 'ACTIVE', reservation_id = lease['reservation_id'],
  epoch = tonumber(lease['epoch']), lease_owner = lease['lease_owner'],
  lease_until_ms = new_until, deadline_ms = deadline
})
"""

SETTLE = _COMMON + r"""
local p = cjson.decode(ARGV[1])
local now, meta, gen = guard(KEYS[p.ki.meta])
if not meta then return err('CONTROL_RECOVERING') end
local lease_key = KEYS[p.ki.lease]
local lease = hgetall_map(lease_key)
if next(lease) == nil then return err('MODEL_CALL_LEASE_LOST') end
if lease['state'] == 'SETTLED' then
  if tonumber(lease['epoch']) ~= p.epoch then return err('MODEL_CALL_LEASE_LOST') end
  return reply({
    ok = true, code = 'OK', state = 'SETTLED', released = false,
    outcome = lease['outcome'] or cjson.null,
    retention_until_ms = tonumber(lease['retention_until_ms'] or '0') or 0,
    idempotent = true
  })
end
if tonumber(lease['epoch']) ~= p.epoch
    or lease['lease_owner'] ~= p.lease_owner
    or lease['owner_type'] ~= p.owner_type
    or lease['owner_id'] ~= p.owner_id
    or lease['task_actor_user_id'] ~= s_or_empty(p.task_actor_user_id) then
  return err('MODEL_CALL_LEASE_LOST')
end
if p.outcome == 'UNKNOWN' then
  if lease['state'] == 'UNKNOWN' then
    return reply({ok = true, code = 'OK', state = 'UNKNOWN', released = false})
  end
  if lease['state'] ~= 'ACTIVE' then return err('MODEL_CALL_LEASE_LOST') end
  redis.call('HSET', lease_key, 'state', 'UNKNOWN', 'gen', tostring(gen))
  redis.call('ZREM', KEYS[p.ki.active], p.attempt_id)
  redis.call('ZREM', KEYS[p.ki.workload], p.attempt_id)
  redis.call('ZADD', KEYS[p.ki.unknown_index], now, p.attempt_id)
  return reply({
    ok = true, code = 'OK', state = 'UNKNOWN', released = false,
    reservation_id = lease['reservation_id'], epoch = tonumber(lease['epoch'])
  })
end
if lease['state'] == 'UNKNOWN' and p.outcome == 'NOT_SENT' and not p.trusted_evidence then
  return err('MODEL_CALL_OUTCOME_UNKNOWN')
end
if lease['state'] ~= 'ACTIVE' and lease['state'] ~= 'UNKNOWN' then
  return err('MODEL_CALL_LEASE_LOST')
end
local has_usage = present(p.usage_input) and present(p.usage_output)
local usage_total = nil
if has_usage then usage_total = p.usage_input + p.usage_output end
local reserved = tonumber(lease['reserved_tokens']) or 0
local issued_ms = tonumber(lease['issued_ms']) or 0
local release_request = false
local release_tokens = 0
if p.outcome == 'NOT_SENT' then
  release_request = true
  release_tokens = reserved
elseif p.outcome == 'ADMIN_SETTLED' then
  release_request = true
  if usage_total ~= nil then release_tokens = math.max(0, reserved - usage_total)
  else release_tokens = reserved end
else
  if usage_total ~= nil then release_tokens = math.max(0, reserved - usage_total) end
end
local function release_cap(cap_idx)
  if not present(cap_idx) then return end
  local key = KEYS[cap_idx]
  if redis.call('EXISTS', key) == 0 then return end
  local h = hgetall_map(key)
  local inflight = tonumber(h['inflight'] or '0') or 0
  local req = tonumber(h['req'] or '0') or 0
  local tokens = tonumber(h['tokens'] or '0') or 0
  local win = tonumber(h['win_start_ms'] or '0') or 0
  if issued_ms >= win then
    if release_request then req = math.max(0, req - 1) end
    if release_tokens > 0 then tokens = math.max(0, tokens - release_tokens) end
  end
  inflight = math.max(0, inflight - 1)
  redis.call(
    'HSET', key, 'inflight', tostring(inflight), 'req', tostring(req),
    'tokens', tostring(tokens), 'gen', tostring(gen)
  )
end
release_cap(p.ki.key_cap)
release_cap(p.ki.group_cap)
redis.call('ZREM', KEYS[p.ki.active], p.attempt_id)
redis.call('ZREM', KEYS[p.ki.workload], p.attempt_id)
redis.call('SREM', KEYS[p.ki.live_cred], p.attempt_id)
if present(p.ki.live_group) then redis.call('SREM', KEYS[p.ki.live_group], p.attempt_id) end
redis.call('ZREM', KEYS[p.ki.unknown_index], p.attempt_id)
local retention = tonumber(p.retention_until_ms or now) or now
redis.call('DEL', lease_key)
redis.call(
  'HSET', lease_key,
  'state', 'SETTLED', 'epoch', lease['epoch'], 'reservation_id', lease['reservation_id'],
  'outcome', p.outcome, 'released', '1', 'settled_at_ms', tostring(now),
  'deadline_ms', lease['deadline_ms'], 'retention_until_ms', tostring(retention),
  'gen', tostring(gen)
)
redis.call('ZADD', KEYS[p.ki.settled_index], retention, p.attempt_id)
return reply({
  ok = true, code = 'OK', state = 'SETTLED', released = true, outcome = p.outcome,
  settled_at_ms = now, retention_until_ms = retention,
  usage_input = p.usage_input, usage_output = p.usage_output
})
"""

SWEEP_EXPIRED = _COMMON + r"""
local p = cjson.decode(ARGV[1])
local now, meta, gen = guard(KEYS[p.ki.meta])
if not meta then return err('CONTROL_RECOVERING') end
local limit = p.limit or 50
local expired = redis.call(
  'ZRANGEBYSCORE', KEYS[p.ki.active], '-inf', now, 'LIMIT', 0, limit
)
local unknown_ids = {}
local unknown_scores = {}
local last_score = nil
local last_id = nil
local start_rank = 0
if p.unknown_cursor ~= nil and p.unknown_cursor ~= cjson.null then
  if p.unknown_cursor_id ~= nil and p.unknown_cursor_id ~= cjson.null then
    local rank = redis.call('ZRANK', KEYS[p.ki.unknown_index], p.unknown_cursor_id)
    if rank then
      start_rank = rank + 1
    else
      start_rank = redis.call(
        'ZCOUNT', KEYS[p.ki.unknown_index], '-inf', '(' .. tostring(p.unknown_cursor)
      )
    end
  else
    start_rank = redis.call(
      'ZCOUNT', KEYS[p.ki.unknown_index], '-inf', '(' .. tostring(p.unknown_cursor)
    )
  end
end
local unknown_raw = redis.call(
  'ZRANGE', KEYS[p.ki.unknown_index], start_rank, start_rank + limit - 1, 'WITHSCORES'
)
for i = 1, #unknown_raw, 2 do
  unknown_ids[#unknown_ids + 1] = unknown_raw[i]
  local score = tonumber(unknown_raw[i + 1])
  unknown_scores[#unknown_scores + 1] = score
  last_score = score
  last_id = unknown_raw[i]
end
local cleaned = {}
if p.cleanup then
  for _, item in ipairs(p.cleanup) do
    local lease = hgetall_map(KEYS[item.lease_idx])
    local retention = tonumber(lease['retention_until_ms'] or '0') or 0
    if lease['state'] == 'SETTLED' and retention <= now then
      redis.call('DEL', KEYS[item.lease_idx])
      redis.call('DEL', KEYS[item.reservation_idx])
      redis.call('ZREM', KEYS[p.ki.settled_index], item.attempt_id)
      cleaned[#cleaned + 1] = item.attempt_id
    end
  end
end
return reply({
  ok = true, code = 'OK', expired_active = expired,
  unknown = unknown_ids, unknown_scores = unknown_scores,
  unknown_next_cursor = last_score, unknown_next_cursor_id = last_id,
  cleaned = cleaned
})
"""

DUE_TOMBSTONES = _COMMON + r"""
local p = cjson.decode(ARGV[1])
local now, meta, gen = guard(KEYS[p.ki.meta])
if not meta then return err('CONTROL_RECOVERING') end
local key = KEYS[p.ki.settled_index]
local limit = p.limit or 128
local ids = {}
local scores = {}
local raw = {}
local rank = nil
if p.cursor_id ~= nil and p.cursor_id ~= cjson.null then
  rank = redis.call('ZRANK', key, p.cursor_id)
end
if rank then
  -- 锚点仍在：按 rank 直接做有界 ZRANGE，避免 ZRANGEBYSCORE 深 offset 线性跳过。
  raw = redis.call(
    'ZRANGE', key, rank, rank + limit - 1, 'WITHSCORES'
  )
  for i = 1, #raw, 2 do
    local score = tonumber(raw[i + 1]) or 0
    if score <= now then
      ids[#ids + 1] = raw[i]
      scores[#scores + 1] = score
    end
  end
  return reply({ok = true, code = 'OK', due = ids, due_scores = scores})
end
local min_score = '-inf'
if p.cursor_id ~= nil and p.cursor_id ~= cjson.null
    and p.cursor_score ~= nil and p.cursor_score ~= cjson.null then
  -- 锚点被外部删除时退回同 score 起点，仍由 LIMIT 保持有界，禁止无界同 score 扫描。
  min_score = tostring(p.cursor_score)
end
raw = redis.call(
  'ZRANGEBYSCORE', key, min_score, now, 'WITHSCORES', 'LIMIT', 0, limit
)
for i = 1, #raw, 2 do
  ids[#ids + 1] = raw[i]
  scores[#scores + 1] = tonumber(raw[i + 1])
end
return reply({ok = true, code = 'OK', due = ids, due_scores = scores})
"""

CLEANUP_SETTLED = _COMMON + r"""
local p = cjson.decode(ARGV[1])
local now, meta, gen = guard(KEYS[p.ki.meta])
if not meta then return err('CONTROL_RECOVERING') end
local cleaned = {}
for _, item in ipairs(p.cleanup or {}) do
  local lease_key = KEYS[item.lease_idx]
  local vals = redis.call(
    'HMGET', lease_key, 'state', 'retention_until_ms', 'reservation_id', 'gen'
  )
  local lease_state = vals[1]
  local retention = tonumber(vals[2] or '0') or 0
  local reservation_id = vals[3]
  local lease_gen = vals[4]
  if lease_state == 'SETTLED'
      and retention <= now
      and reservation_id == item.reservation_id
      and (lease_gen == false or lease_gen == nil or lease_gen == tostring(gen)) then
    redis.call('DEL', lease_key)
    redis.call('DEL', KEYS[item.reservation_idx])
    redis.call('ZREM', KEYS[p.ki.settled_index], item.attempt_id)
    cleaned[#cleaned + 1] = item.attempt_id
  end
end
return reply({ok = true, code = 'OK', cleaned = cleaned})
"""

REBUILD_BEGIN = _COMMON + r"""
local p = cjson.decode(ARGV[1])
if not leader_ok(KEYS[2], p.owner) then return err('RECOVERY_LEADER_LOST') end
redis.replicate_commands()
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local info = redis.call('INFO', 'server')
local run_id = string.match(info, 'run_id:([0-9a-f]+)') or ''
local meta_key = KEYS[1]
local meta = hgetall_map(meta_key)
local gen = tonumber(meta['gen'] or '0') or 0
if meta['server_run_id'] == run_id and meta['schema'] == 'v1'
    and meta['control_state'] == 'AUTO_RECOVERING'
    and meta['recovery_id'] == p.recovery_id then
  redis.call('HSET', meta_key, 'seed_batch_seq', '0', 'seed_count', '0', 'caps_count', '0')
  return reply({ok = true, code = 'OK', gen = gen, recovery_id = p.recovery_id, state = 'AUTO_RECOVERING'})
end
gen = gen + 1
redis.call(
  'HSET', meta_key, 'server_run_id', run_id, 'schema', 'v1',
  'gen', tostring(gen), 'control_state', 'AUTO_RECOVERING',
  'recovery_id', p.recovery_id, 'recovery_started_ms', tostring(now),
  'seed_batch_seq', '0', 'seed_count', '0', 'caps_count', '0'
)
return reply({ok = true, code = 'OK', gen = gen, recovery_id = p.recovery_id, state = 'AUTO_RECOVERING'})
"""

CLEAR_STALE = _COMMON + r"""
local p = cjson.decode(ARGV[1])
local meta, gen = recovery_guard(KEYS[1], KEYS[2], p)
if not meta then return err('CONTROL_RECOVERING') end
local cleared = 0
for i = 3, #KEYS do
  local key = KEYS[i]
  if key ~= KEYS[1] and key ~= KEYS[2] then
    cleared = cleared + redis.call('DEL', key)
  end
end
return reply({ok = true, code = 'OK', cleared = cleared})
"""

REBUILD_SEED = _COMMON + r"""
local p = cjson.decode(ARGV[1])
local meta, gen = recovery_guard(KEYS[1], KEYS[2], p)
if not meta then return err('CONTROL_RECOVERING') end
local seed_time = tonumber(p.seed_time_ms or '0') or 0
if seed_time <= 0 then return err('CONTROL_RECOVERING') end
local last_seq = tonumber(meta['seed_batch_seq'] or '0') or 0
if p.batch_seq == last_seq then
  return reply({ok = true, code = 'OK', applied = #p.seeds, gen = gen})
end
if p.batch_seq ~= last_seq + 1 then return err('CONTROL_RECOVERING') end
local applied = 0
for _, seed in ipairs(p.seeds) do
  local lease_key = KEYS[seed.lease_idx]
  if seed.kind == 'ACTIVE' or seed.kind == 'UNKNOWN' then
    redis.call('DEL', lease_key)
    local fields = {}
    for k, v in pairs(seed.lease) do
      fields[#fields + 1] = tostring(k)
      fields[#fields + 1] = tostring(v)
    end
    redis.call('HSET', lease_key, unpack(fields))
    redis.call('HSET', lease_key, 'gen', tostring(gen))
    redis.call('SET', KEYS[seed.reservation_idx], seed.routing)
    if seed.kind == 'ACTIVE' then
      redis.call('ZADD', KEYS[seed.active_idx], seed.lease_until_ms, seed.attempt_id)
      redis.call('ZADD', KEYS[seed.workload_idx], seed.lease_until_ms, seed.attempt_id)
      redis.call('SADD', KEYS[seed.live_cred_idx], seed.attempt_id)
      if present(seed.live_group_idx) then redis.call('SADD', KEYS[seed.live_group_idx], seed.attempt_id) end
    else
      redis.call('HSET', lease_key, 'state', 'UNKNOWN')
      redis.call('ZADD', KEYS[seed.unknown_idx], seed_time, seed.attempt_id)
      redis.call('SADD', KEYS[seed.live_cred_idx], seed.attempt_id)
      if present(seed.live_group_idx) then redis.call('SADD', KEYS[seed.live_group_idx], seed.attempt_id) end
    end
  elseif seed.kind == 'SETTLED_REPLAY' then
    redis.call('DEL', lease_key)
    local fields = {}
    for k, v in pairs(seed.lease) do
      fields[#fields + 1] = tostring(k)
      fields[#fields + 1] = tostring(v)
    end
    redis.call('HSET', lease_key, unpack(fields))
    redis.call('HSET', lease_key, 'state', 'SETTLED', 'gen', tostring(gen))
    redis.call('SET', KEYS[seed.reservation_idx], seed.routing)
    redis.call('ZADD', KEYS[seed.settled_idx], seed.retention_until_ms, seed.attempt_id)
  end
  applied = applied + 1
end
local count = tonumber(redis.call('HGET', KEYS[1], 'seed_count') or '0') or 0
redis.call(
  'HSET', KEYS[1], 'seed_batch_seq', tostring(p.batch_seq),
  'seed_count', tostring(count + applied)
)
return reply({ok = true, code = 'OK', applied = applied, gen = gen})
"""

REBUILD_CAPS = _COMMON + r"""
local p = cjson.decode(ARGV[1])
local meta, gen = recovery_guard(KEYS[1], KEYS[2], p)
if not meta then return err('CONTROL_RECOVERING') end
for _, cap in ipairs(p.updates or {}) do
  local key = KEYS[cap.idx]
  redis.call(
    'HSET', key,
    'inflight', tostring(cap.inflight or 0),
    'req', tostring(cap.req or 0),
    'tokens', tostring(cap.tokens or 0),
    'win_start_ms', tostring(cap.win_start_ms or 0),
    'gen', tostring(gen)
  )
end
local count = #(p.updates or {})
redis.call('HSET', KEYS[1], 'caps_count', tostring(count))
return reply({ok = true, code = 'OK', caps = count, gen = gen})
"""

REBUILD_FINISH = _COMMON + r"""
local p = cjson.decode(ARGV[1])
local meta, gen = recovery_guard(KEYS[1], KEYS[2], p)
if not meta then return err('CONTROL_RECOVERING') end
local expected_seeds = tonumber(p.expected_seeds or '0') or 0
local expected_batches = tonumber(p.expected_batches or '0') or 0
local expected_caps = tonumber(p.expected_caps or '0') or 0
if tonumber(meta['seed_count'] or '0') ~= expected_seeds
    or tonumber(meta['seed_batch_seq'] or '0') ~= expected_batches
    or tonumber(meta['caps_count'] or '0') ~= expected_caps then
  return err('CONTROL_RECOVERING')
end
local now = now_ms()
redis.call(
  'HSET', KEYS[1], 'control_state', 'READY', 'initialized_at_ms', tostring(now)
)
return reply({ok = true, code = 'OK', state = 'READY', gen = gen})
"""

SERVER_RUN_ID = _COMMON + r"""
local info = redis.call('INFO', 'server')
local run_id = string.match(info, 'run_id:([0-9a-f]+)') or ''
if run_id == '' then return err('invalid_redis_info') end
return reply({ok = true, code = 'OK', run_id = run_id})
"""

LEADER_ACQUIRE = _COMMON + r"""
local owner = ARGV[1]
local ttl_ms = tonumber(ARGV[2])
local acquired = redis.call('SET', KEYS[1], owner, 'NX', 'PX', ttl_ms)
if acquired then
  return reply({ok = true, code = 'OK', acquired = true})
end
return reply({ok = true, code = 'OK', acquired = false})
"""

LEADER_RENEW = _COMMON + r"""
local owner = ARGV[1]
local ttl_ms = tonumber(ARGV[2])
local current = redis.call('GET', KEYS[1])
if current == owner then
  redis.call('PEXPIRE', KEYS[1], ttl_ms)
  return reply({ok = true, code = 'OK', renewed = true})
end
return reply({ok = true, code = 'OK', renewed = false})
"""

LEADER_RELEASE = _COMMON + r"""
local owner = ARGV[1]
local current = redis.call('GET', KEYS[1])
if current == owner then
  redis.call('DEL', KEYS[1])
  return reply({ok = true, code = 'OK', released = true})
end
return reply({ok = true, code = 'OK', released = false})
"""

SCRIPTS: dict[str, str] = {
    "RESERVE": RESERVE,
    "RENEW": RENEW,
    "SETTLE": SETTLE,
    "SWEEP_EXPIRED": SWEEP_EXPIRED,
    "DUE_TOMBSTONES": DUE_TOMBSTONES,
    "CLEANUP_SETTLED": CLEANUP_SETTLED,
    "REBUILD_BEGIN": REBUILD_BEGIN,
    "CLEAR_STALE": CLEAR_STALE,
    "REBUILD_SEED": REBUILD_SEED,
    "REBUILD_CAPS": REBUILD_CAPS,
    "REBUILD_FINISH": REBUILD_FINISH,
    "SERVER_RUN_ID": SERVER_RUN_ID,
    "LEADER_ACQUIRE": LEADER_ACQUIRE,
    "LEADER_RENEW": LEADER_RENEW,
    "LEADER_RELEASE": LEADER_RELEASE,
}

__all__ = ["SCRIPTS"]
