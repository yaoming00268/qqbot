"""Configured AgentAPI requests over the local language server's JSON RPC."""
from __future__ import annotations

from copy import deepcopy
import json
import time

import aiohttp


async def configured_command(client, args, config, *, timeout, env, on_created=None):
    """Never fall back to an unrestricted invocation if policy setup fails."""
    from antigravity_errors import AgentAPIConnectionRefusedError, ContentBlockedError, InvalidMediaError
    address, token = env.get("ANTIGRAVITY_LS_ADDRESS"), env.get("ANTIGRAVITY_CSRF_TOKEN")
    if not address or not token:
        raise RuntimeError("受限主会话缺少本地 Language Server 连接。")
    endpoint = f"http://{address}/exa.language_server_pb.LanguageServerService/"
    budget = aiohttp.ClientTimeout(total=timeout if timeout and timeout > 0 else None)
    async with aiohttp.ClientSession(trust_env=False, timeout=budget,
            headers={"X-Codeium-Csrf-Token": token}) as http:
        async def rpc(method, body):
            try:
                async with http.post(endpoint + method, json=body, allow_redirects=False) as response:
                    raw = await response.text()
                    try:
                        data = json.loads(raw)
                    except ValueError:
                        raise RuntimeError(f"{method} 返回无效 JSON（HTTP {response.status}）。") from None
                    if response.status >= 300 or isinstance(data, dict) and data.get("error"):
                        detail = str(data.get("message") or data.get("error") or data)
                        if client._content_is_blocked(detail):
                            raise ContentBlockedError(detail)
                        if client._invalid_media(detail):
                            raise InvalidMediaError(detail)
                        raise RuntimeError(f"{method} HTTP {response.status}: {detail}")
                    return data
            except aiohttp.ClientConnectorError as error:
                if getattr(error.os_error, "errno", None) in (61, 111, 10061) or getattr(error.os_error, "winerror", None) == 10061:
                    raise AgentAPIConnectionRefusedError("Language Server 初始连接被拒绝。") from error
                raise

        policy = deepcopy(config)
        if args[0] == "new-conversation":
            tier = next((arg.partition("=")[2] for arg in args[1:-1] if arg.startswith("--model=")), "flash")
            raw_overrides = getattr(client, "tier_overrides", None)
            if not isinstance(raw_overrides, dict):
                raw_overrides = getattr(getattr(getattr(client, "app_config", None), "antigravity", None), "tier_overrides", None) or {}
            tier_overrides = {
                str(k).strip().lower(): str(v).strip()
                for k, v in raw_overrides.items()
                if str(k).strip() and str(v).strip()
            } if isinstance(raw_overrides, dict) else {}
            cache = getattr(client, "_configured_models", {})
            key = (address, client._connection_generation, tier, tuple(sorted(tier_overrides.items())))
            entry = cache.get(key)
            if not entry or time.monotonic() - entry[0] > 300:
                models = await rpc("GetCascadeModelConfigData", {})
                selected = resolve_model(models, tier, tier_overrides=tier_overrides or None)
                cache[key] = (time.monotonic(), selected)
                client._configured_models = cache
            else:
                selected = entry[1]
            policy["plannerConfig"]["requestedModel"] = selected
            started = await rpc("StartCascade", {"source": "CORTEX_TRAJECTORY_SOURCE_AGENT_API",
                "projectEnvConfig": {"projectId": env.get("ANTIGRAVITY_PROJECT_ID", "")}})
            cid = started.get("cascadeId")
            if not cid:
                raise RuntimeError("受限主会话未返回 cascadeId。")
            try:
                if on_created is not None:
                    on_created(cid)
                await rpc("SendUserCascadeMessage", {"cascadeId": cid, "items": [{"text": args[-1]}],
                    "cascadeConfig": policy, "blocking": False})
            except BaseException:
                await client._cancel_native_conversation(cid)
                raise
            return {"response": {"newConversation": {"conversationId": cid}}}
        if args[0] == "send-message":
            await rpc("SendUserCascadeMessage", {"cascadeId": args[1], "items": [{"text": args[-1]}],
                "cascadeConfig": policy, "blocking": False})
            return {"response": {}}
        raise ValueError("受限会话只支持新建与追加消息。")


def resolve_model(data, tier, *, tier_overrides=None):
    """Use the server's advertised model IDs; resolve aliases, tiers & Gemini 4+ families cleanly."""
    from antigravity_errors import normalize_model_name

    available = [row for row in data.get("clientModelConfigs", []) if not row.get("disabled") and row.get("modelOrAlias")]
    preferred = (data.get("defaultOverrideModelConfig") or {}).get("modelOrAlias")
    raw = str(tier or "").strip()
    lower = raw.lower()
    if isinstance(tier_overrides, dict) and lower in tier_overrides and str(tier_overrides[lower]).strip():
        raw = str(tier_overrides[lower]).strip()
        lower = raw.lower()
    canonical = normalize_model_name(raw)

    if lower in ("", "auto", "default") or canonical == "auto":
        if preferred:
            return preferred
        for row in available:
            if str(row.get("modelId") or "").lower() == "gemini-4-hydrogen-medium":
                return row["modelOrAlias"]
        if available:
            return available[0]["modelOrAlias"]
        raise RuntimeError(f"本地服务未提供所选模型 {tier}；未改用其他模型或放宽主会话权限。")

    def pick(candidates):
        if not candidates:
            return None
        for row in candidates:
            if row["modelOrAlias"] == preferred:
                return row["modelOrAlias"]
        return candidates[0]["modelOrAlias"]

    # 1. Exact match on raw or normalized modelId / modelOrAlias.model / label
    for needle in dict.fromkeys([lower, canonical.lower()]):
        exact = [
            row for row in available
            if str(row.get("modelId") or "").strip().lower() == needle
            or str((row.get("modelOrAlias") or {}).get("model") or "").strip().lower() == needle
            or str(row.get("label") or "").strip().lower() == needle
        ]
        chosen = pick(exact)
        if chosen is not None:
            return chosen

    # 2. Tier matching (flash / flash_lite / pro)
    if lower in ("flash", "flash_lite", "pro"):
        def tier_matches(row):
            label = (str(row.get("modelId", "")) + " " + str(row.get("label", ""))).lower()
            if lower == "flash":
                return "gemini" in label and "flash" in label and "lite" not in label
            if lower == "flash_lite":
                return "gemini" in label and "flash" in label and "lite" in label
            return "gemini" in label and "pro" in label

        rows = [row for row in available if tier_matches(row)]
        if not rows and lower == "flash_lite":
            rows = [
                row for row in available
                if "gemini" in (str(row.get("modelId", "")) + " " + str(row.get("label", ""))).lower()
                and "flash" in (str(row.get("modelId", "")) + " " + str(row.get("label", ""))).lower()
                and "low" in (str(row.get("modelId", "")) + " " + str(row.get("label", ""))).lower()
            ]
        chosen = pick(rows)
        if chosen is not None:
            return chosen

        # 2b. Gemini 4+ catalog fallback: when the server advertises NO legacy
        # flash/pro tier models at all (e.g. only gemini-4-neon/carbon/hydrogen),
        # map logical tiers to the closest available Gemini 4 model instead of failing.
        has_legacy_tier = any(
            ("flash" in (str(r.get("modelId", "")) + " " + str(r.get("label", ""))).lower()
             or "pro" in (str(r.get("modelId", "")) + " " + str(r.get("label", ""))).lower())
            for r in available
        )
        if available and not has_legacy_tier:
            tier_prefs = {
                "flash_lite": ("gemini-4-carbon-low", "gemini-4-hydrogen-low", "gemini-4-neon-low", "gemini-4-carbon-medium"),
                "flash": ("gemini-4-hydrogen-medium", "gemini-4-carbon-medium", "gemini-4-neon-medium"),
                "pro": ("gemini-4-neon-high", "gemini-4-neon-xhigh", "gemini-4-hydrogen-high", "gemini-4-carbon-high"),
            }
            for pref_id in tier_prefs[lower]:
                matched = [r for r in available if str(r.get("modelId") or "").strip().lower() == pref_id]
                if matched:
                    return matched[0]["modelOrAlias"]
            if lower == "flash" and preferred:
                return preferred
            suffix_pref = {"flash_lite": ("-low", "-medium"), "flash": ("-medium", "-low"), "pro": ("-high", "-xhigh", "-medium")}[lower]
            for sfx in suffix_pref:
                matched = [r for r in available if str(r.get("modelId") or "").strip().lower().endswith(sfx)]
                if matched:
                    return pick(matched)

    # 3. Family prefix match (e.g. "gemini-4-hydrogen" -> "gemini-4-hydrogen-medium")
    for stem in dict.fromkeys([raw.lower().removesuffix("-medium"), canonical.lower().removesuffix("-medium")]):
        if stem:
            family = [row for row in available if str(row.get("modelId") or "").strip().lower().startswith(stem + "-")]
            if family:
                for row in family:
                    if str(row.get("modelId") or "").strip().lower() == stem + "-medium":
                        return row["modelOrAlias"]
                chosen = pick(family)
                if chosen is not None:
                    return chosen

    advertised = [str(row.get("modelId") or "") for row in available if row.get("modelId")]
    hint = ("；当前可用模型: " + ", ".join(advertised[:10])) if advertised else ""
    raise RuntimeError(f"本地服务未提供所选模型 {tier}{hint}；未改用其他模型或放宽主会话权限。")
