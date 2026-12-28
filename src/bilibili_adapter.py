"""Thin, lazily loaded bilibili-api-python 17.4.2 adapter.

This community provider is optional; it is isolated from the agent and GUI.
"""
from __future__ import annotations

import hashlib
import hmac
import importlib.metadata
import json
import logging
import os
from pathlib import Path
import time
from bilibili_credentials import SECRET_FIELDS, load_credentials, save_credentials

logger = logging.getLogger(__name__)


class BilibiliPreSubmitError(RuntimeError):
    """Definite pre-submit rejection with a pre-sanitized safe message (no cookies/URLs)."""


def _extract_dynamic_id(result) -> str:
    if not isinstance(result, dict):
        return ""
    candidates = [result]
    data = result.get("data")
    if isinstance(data, dict):
        candidates.append(data)
    for payload in candidates:
        for key in ("dyn_id_str", "dynamic_id_str", "id_str", "dynamic_id", "dyn_id", "id"):
            val = payload.get(key)
            if val is None:
                continue
            text = str(val).strip()
            if text and text not in ("0", "None"):
                return text
    return ""


SDK_VERSION = "17.4.2"
_ticket_cache = {"value": "", "expires": 0.0}


def _patch_bili_ticket():
    from bilibili_api.utils import network
    if getattr(network, "_qqbot_bili_ticket_patched", False):
        return

    async def _safe_get_bili_ticket(credential=None) -> str:
        cred = credential if credential else network.Credential()
        client = network.get_client()
        api = network.API["info"]["ticket"]

        async def _request_ticket(csrf_token: str, cookies: dict) -> str:
            ts = int(time.time())
            hexsign = hmac.new(b"XgwSnGZ1p", f"ts{ts}".encode("utf-8"), hashlib.sha256).digest().hex()
            params = {"key_id": "ec02", "hexsign": hexsign, "context[ts]": str(ts), "csrf": csrf_token}
            resp = await client.request(
                method="POST",
                url=api["url"],
                params=params,
                headers=network.HEADERS.copy(),
                cookies=cookies,
            )
            body = resp.json()
            if isinstance(body, dict):
                data = body.get("data")
                if isinstance(data, dict) and data.get("ticket"):
                    return str(data["ticket"])
            return ""

        csrf = str(getattr(cred, "bili_jct", "") or "")
        ticket = await _request_ticket(csrf, cred.get_cookies())
        if not ticket and csrf:
            ticket = await _request_ticket("", {})
        return ticket

    async def _safe_get_bili_ticket_cached(credential=None):
        now = time.time()
        if now >= _ticket_cache["expires"] or not _ticket_cache["value"]:
            _ticket_cache["value"] = ""
            _ticket_cache["expires"] = 0.0
            try:
                ticket = await _safe_get_bili_ticket(credential)
            except Exception:
                return "", "0"
            if ticket:
                _ticket_cache["value"] = ticket
                _ticket_cache["expires"] = now + 3 * 86400
                return ticket, str(int(_ticket_cache["expires"]))
            return "", "0"
        return _ticket_cache["value"], str(int(_ticket_cache["expires"]))

    network._get_bili_ticket = _safe_get_bili_ticket
    network.get_bili_ticket = _safe_get_bili_ticket_cached
    network._qqbot_bili_ticket_patched = True


def _configure_client():
    try:
        from bilibili_api import request_settings
        _patch_bili_ticket()
        request_settings.set_enable_auto_buvid(True)
        request_settings.set_enable_bili_ticket(True)
        request_settings.set_wbi_retry_times(3)
    except Exception as exc:
        logger.debug("bilibili_api 全局请求设置失败: %s", exc)


class BilibiliAdapter:
    def __init__(self, credentials_file):
        self.credentials_file = Path(credentials_file)
        self.listener = None
        _configure_client()

    def credentials(self):
        data = load_credentials(self.credentials_file)
        return {key: os.environ.get("BILIBILI_" + key.upper()) or data.get(key) or None for key in SECRET_FIELDS}

    def status(self):
        try:
            version = importlib.metadata.version("bilibili-api-python")
        except importlib.metadata.PackageNotFoundError:
            version = ""
        secrets = self.credentials()
        return {"sdk_version": version, "sdk_expected": SDK_VERSION, "sdk_ready": bool(version),
                "credentials_present": bool(secrets.get("sessdata") and secrets.get("bili_jct")),
                "provider": "bilibili-api-python",
                "credentials_source": "environment" if os.environ.get("BILIBILI_SESSDATA") else "local_file" if self.credentials_file.is_file() else "missing"}

    def credential(self, *, required=True):
        if not self.status()["sdk_ready"]:
            raise RuntimeError("请安装 bilibili-api-python>=" + SDK_VERSION + "；使用独立的运营依赖清单。")
        from bilibili_api import Credential
        data = self.credentials()
        if required and not (data.get("sessdata") and data.get("bili_jct")):
            raise ValueError("尚未配置 B 站本机凭据（SESSDATA / bili_jct）。")
        return Credential(**data)

    async def fresh_credential(self, *, required=True):
        cred = self.credential(required=required)
        if not getattr(cred, "ac_time_value", None) or os.environ.get("BILIBILI_SESSDATA"):
            return cred
        try:
            if hasattr(cred, "check_refresh") and await cred.check_refresh():
                await cred.refresh()
                updated = {key: getattr(cred, key, None) for key in SECRET_FIELDS}
                if updated.get("sessdata") and updated.get("bili_jct"):
                    save_credentials(self.credentials_file, updated)
        except Exception as exc:
            # Refresh failures should not block operations while current cookies still work.
            logger.debug("B站凭据自动刷新失败（保留现有 Cookie）: %s", exc)
        return cred

    async def account(self):
        credential = await self.fresh_credential()
        from bilibili_api import user
        info = await user.get_self_info(credential)
        return {key: info[key] for key in ("mid", "name", "uname", "face", "level") if key in info}

    @staticmethod
    def video_summary(item):
        import html
        import re
        owner = item.get("owner") or {}
        return {"bvid": str(item.get("bvid", "")), "aid": int(item.get("aid") or item.get("id") or 0),
                "title": html.unescape(re.sub(r"<[^>]+>", "", str(item.get("title", ""))))[:300],
                "description": str(item.get("desc", item.get("description", "")))[:4000],
                "author": str(owner.get("name", item.get("author", "")))[:100],
                "url": "https://www.bilibili.com/video/" + str(item.get("bvid") or "av" + str(item.get("aid", 0)))}

    async def feed(self, limit=10):
        from bilibili_api import homepage
        data = await homepage.get_videos(credential=await self.fresh_credential()) or {}
        return {"videos": [self.video_summary(row) for row in (data.get("item") or [])[:limit]], "source": "recommendations"}

    async def search(self, query, page=1, limit=10):
        from bilibili_api import search
        await self.fresh_credential()
        data = await search.search_by_type(query, search_type=search.SearchObjectType.VIDEO,
                                          page=page, page_size=min(20, limit)) or {}
        return {"videos": [self.video_summary(row) for row in (data.get("result") or [])[:limit]],
                "page": page, "total": data.get("numResults", 0)}

    async def video_info(self, bvid):
        from bilibili_api import video
        item = video.Video(bvid=bvid, credential=await self.fresh_credential())
        data = await item.get_info()
        result = {**self.video_summary(data), "cid": data.get("cid"), "duration": data.get("duration"),
                  "statistics": {key: data.get("stat", {}).get(key, 0) for key in ("view", "like", "reply", "favorite")},
                  "subtitle_text": "", "subtitle_status": "unavailable", "content_basis": "metadata"}
        # Only fetch the subtitle URL supplied by the SDK, without account cookies.
        try:
            import aiohttp
            from urllib.parse import urlsplit
            subtitles = await item.get_subtitle(cid=data.get("cid")) or {}
            entries = subtitles.get("subtitles", [])
            if entries:
                url = str(entries[0].get("subtitle_url", ""))
                if url.startswith("//"):
                    url = "https:" + url
                parsed = urlsplit(url)
                host = (parsed.hostname or "").lower()
                allowed = any(host == domain or host.endswith("." + domain) for domain in ("hdslb.com", "bilibili.com"))
                if parsed.scheme == "https" and allowed and not parsed.username and not parsed.password and parsed.port in (None, 443):
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), trust_env=False) as session:
                        async with session.get(url, allow_redirects=False) as response:
                            response.raise_for_status()
                            raw = await response.content.read(1048577)
                            if len(raw) <= 1048576:
                                body = json.loads(raw).get("body", [])
                                result["subtitle_text"] = "\n".join(str(row.get("content", "")) for row in body)[:12000]
                                result["subtitle_status"] = "available"
                                result["content_basis"] = "metadata_and_subtitles"
        except Exception as exc:
            logger.debug("获取视频字幕失败（保留元数据）: %s", exc)  # Metadata remains usable; never pretend to have watched missing content.
        return result

    async def comments(self, oid, resource_type="video", page=1, limit=10, root=0):
        from bilibili_api import comment
        kind = comment.CommentResourceType.VIDEO if resource_type == "video" else comment.CommentResourceType.DYNAMIC
        credential = await self.fresh_credential()
        if root:
            data = await comment.Comment(oid, kind, root, credential=credential).get_sub_comments(page_index=page, page_size=limit) or {}
        else:
            data = await comment.get_comments(oid, kind, page_index=page, credential=credential) or {}
        def row(item):
            member = item.get("member") or {}
            return {"rpid": int(item.get("rpid") or 0), "root": int(item.get("root") or 0),
                    "parent": int(item.get("parent") or 0), "uid": str(member.get("mid", "")),
                    "name": str(member.get("uname", ""))[:100], "text": str((item.get("content") or {}).get("message", ""))[:3000],
                    "likes": item.get("like", 0), "replies": [row(child) for child in (item.get("replies") or [])[:3]]}
        return {"oid": oid, "resource_type": resource_type, "root": root, "page": page,
                "comments": [row(item) for item in (data.get("replies") or [])[:limit]]}

    async def notifications(self, limit=10):
        from bilibili_api import session
        credential = await self.fresh_credential()
        replies = await session.get_replies(credential) or {}
        mentions = await session.get_at(credential) or {}
        def summary(row):
            item = row.get("item") or {}
            user = row.get("user") or {}
            return {"id": str(row.get("id", "")), "uid": str(user.get("mid", "")),
                    "name": str(user.get("nickname", ""))[:100], "text": str(item.get("source_content", item.get("title", "")))[:3000],
                    "oid": int(item.get("subject_id") or 0), "root": int(item.get("root_id") or 0),
                    "parent": int(item.get("target_id") or item.get("source_id") or 0),
                    "resource_type": "video" if item.get("business_id") == 1 else "dynamic" if item.get("business_id") == 17 else "unsupported",
                    "url": str(item.get("uri", ""))[:1000]}
        return {"replies": [summary(row) for row in (replies.get("items") or [])[:limit]],
                "mentions": [summary(row) for row in (mentions.get("items") or [])[:limit]]}

    async def send_comment(self, oid, text, *, resource_type="video", root=0, parent=0):
        from bilibili_api import comment
        kind = comment.CommentResourceType.VIDEO if resource_type == "video" else comment.CommentResourceType.DYNAMIC
        res = await comment.send_comment(text, oid, kind, root=root or None, parent=parent or None, credential=await self.fresh_credential())
        rpid = (res.get("reply") or {}).get("rpid") or res.get("rpid")
        if not rpid:
            raise RuntimeError("平台未返回评论 ID。")
        return {"oid": oid, "rpid": str(rpid), "resource_type": resource_type, "root": root, "parent": parent}

    async def delete_comment(self, oid, rpid, *, resource_type="video"):
        from bilibili_api import comment
        kind = comment.CommentResourceType.VIDEO if resource_type == "video" else comment.CommentResourceType.DYNAMIC
        await comment.Comment(oid, kind, rpid, credential=await self.fresh_credential()).delete()
        return {"oid": oid, "resource_type": resource_type, "rpid": rpid, "deleted": True}

    async def dynamic_list(self, limit=10):
        from bilibili_api import user
        cred = await self.fresh_credential()
        info = await user.get_self_info(cred)
        data = await user.User(info["mid"], credential=cred).get_dynamics_new() or {}
        items = (data.get("items") or [])[:limit]
        out = []
        for it in items:
            dyn_id = str(it.get("id_str") or it.get("id") or "")
            major = ((it.get("modules") or {}).get("module_dynamic") or {}).get("desc") or {}
            out.append({
                "dynamic_id": dyn_id,
                "type": it.get("type", ""),
                "text": str(major.get("text") or "")[:500],
                "url": f"https://t.bilibili.com/{dyn_id}" if dyn_id else "",
            })
        return {"dynamics": out}

    async def delete_dynamic(self, dynamic_id):
        from bilibili_api import dynamic
        dyn = dynamic.Dynamic(int(str(dynamic_id).strip()), await self.fresh_credential())
        await dyn.delete()
        return {"dynamic_id": str(dynamic_id).strip(), "deleted": True}

    async def dm_sessions(self, limit=20):
        from bilibili_api import session
        data = await session.get_session_list(await self.fresh_credential()) or {}
        rows = (data.get("session_list") or [])[:limit]
        return {"sessions": [
            {
                "talker_id": r.get("talker_id"),
                "unread_count": r.get("unread_count", 0),
                "last_msg": str((r.get("last_msg") or {}).get("content", ""))[:300],
            }
            for r in rows
        ]}

    async def dm_send(self, receiver_id, text):
        from bilibili_api import session
        res = await session.send_msg(await self.fresh_credential(), int(receiver_id), session.EventType.TEXT, str(text))
        return {"receiver_id": int(receiver_id), "result": res or {}}

    async def send_video_danmaku(self, bvid, text, *, cid=0, progress_ms=0):
        from bilibili_api import Danmaku, video
        cred = await self.fresh_credential()
        v = video.Video(bvid=bvid, credential=cred)
        if not cid:
            info = await v.get_info()
            cid = int(info.get("cid") or 0)
        await v.send_danmaku(0, Danmaku(str(text), dm_time=max(0.0, float(progress_ms) / 1000.0)))
        return {"bvid": bvid, "cid": cid, "text": str(text), "progress_ms": int(progress_ms)}

    async def share_video(self, bvid):
        from bilibili_api import video
        v = video.Video(bvid=bvid, credential=await self.fresh_credential())
        await v.add_share()
        return {"bvid": bvid, "url": f"https://www.bilibili.com/video/{bvid}", "shared": True}

    async def video_list_mine(self, page=1, limit=20):
        from bilibili_api.utils.network import Api
        cred = await self.fresh_credential()
        api = {"url": "https://member.bilibili.com/x/web/archives", "method": "GET", "verify": True}
        data = await Api(**api, credential=cred).update_params(status="is_pubing,pubed,not_pubed", pn=page, ps=limit).result
        return {"archives": data.get("arc_audits") or [], "page": data.get("page") or {}}

    async def delete_video(self, aid):
        from bilibili_api.utils.network import Api
        cred = await self.fresh_credential()
        api = {"url": "https://member.bilibili.com/x/vu/web/delete", "method": "POST", "verify": True}
        await Api(**api, credential=cred).update_data(aid=int(aid)).result
        return {"aid": int(aid), "deleted": True}

    async def like_video(self, bvid, active=True):
        from bilibili_api import video
        await video.Video(bvid=bvid, credential=await self.fresh_credential()).like(status=active)
        return {"bvid": bvid, "liked": active}

    async def update_signature(self, text):
        from bilibili_api import user
        credential = await self.fresh_credential()
        info = await user.get_self_info(credential)
        await user.edit_self_info(info.get("birthday", ""), info.get("sex", "保密"),
                                  info.get("name", info.get("uname", "")), text, credential)
        return {"signature": text, "mid": info.get("mid")}

    def room(self, room_id, *, credential=None):
        credential = credential or self.credential()
        from bilibili_api import live
        if not room_id:
            raise ValueError("请先填写直播间号。")
        return live.LiveRoom(room_id, credential=credential)

    async def room_info(self, room_id):
        cred = await self.fresh_credential()
        info = await self.room(room_id, credential=cred).get_room_info()
        room = info.get("room_info", info)
        return {key: room[key] for key in ("room_id", "uid", "title", "live_status", "area_id", "parent_area_id", "area_name", "live_start_time") if key in room}

    async def start_live(self, room_id, area_id):
        if not area_id:
            raise ValueError("开播需要填写 B 站分区 ID。")
        cred = await self.fresh_credential()
        # The response may contain an RTMP secret; keep it outside all receipts.
        result = await self.room(room_id, credential=cred).start(area_id)
        return {"platform": "bilibili", "room_id": room_id, "changed": result.get("change"), "live_key_present": bool(result.get("rtmp"))}

    async def stop_live(self, room_id):
        cred = await self.fresh_credential()
        result = await self.room(room_id, credential=cred).stop()
        return {"platform": "bilibili", "room_id": room_id, "changed": result.get("change")}

    async def send_danmaku(self, room_id, text):
        from bilibili_api import Danmaku
        cred = await self.fresh_credential()
        await self.room(room_id, credential=cred).send_danmaku(Danmaku(text))
        return {"platform": "bilibili", "room_id": room_id, "text": text}

    async def publish_dynamic(self, body):
        from bilibili_api import dynamic
        text = str(body["text"])
        topic = str(body.get("topic") or "").strip().strip("#")
        if topic and f"#{topic}#" not in text:
            text = f"#{topic}# {text}"
        info = dynamic.BuildDynamic().add_text(text)
        images = body.get("images") or []
        if images:
            from bilibili_api.utils.picture import Picture
            pics = [Picture.from_file(p) for p in images[:9]]
            info.add_image(pics)
        result = await dynamic.send_dynamic(info, await self.fresh_credential())
        dynamic_id = _extract_dynamic_id(result)
        if not dynamic_id:
            raise RuntimeError("平台未返回动态 ID，发布结果需人工核对。")
        return {"dynamic_id": dynamic_id, "url": "https://t.bilibili.com/" + dynamic_id, "image_count": len(images)}

    async def publish_video(self, body):
        from bilibili_api import video_uploader
        page = video_uploader.VideoUploaderPage(body["video_path"], title=body["title"], description=body["text"])
        original = body.get("copyright", 1) == 1
        meta = video_uploader.VideoMeta(tid=body["category_id"], title=body["title"], desc=body["text"],
                                        cover=body["cover_path"], tags=body["tags"], original=original,
                                        source=None if original else body.get("source", ""))
        uploader = video_uploader.VideoUploader([page], meta, await self.fresh_credential())
        stage = "init"
        submitted = False
        events_enum = getattr(video_uploader, "VideoUploaderEvents", None)
        if hasattr(uploader, "on") and events_enum is not None:
            def _make_handler(new_stage, mark_submitted=False):
                async def _on_event(_data=None):
                    nonlocal stage, submitted
                    stage = new_stage
                    if mark_submitted:
                        submitted = True
                return _on_event
            for attr, new_stage, mark_submitted in (
                ("PREUPLOAD", "preupload", False),
                ("PRE_PAGE", "upload_chunks", False),
                ("PRE_COVER", "upload_cover", False),
                ("PRE_SUBMIT", "submit", True),
                ("AFTER_SUBMIT", "after_submit", True),
            ):
                ev = getattr(events_enum, attr, None)
                if ev is None:
                    continue
                try:
                    uploader.on(ev.value)(_make_handler(new_stage, mark_submitted))
                except Exception:
                    pass
        try:
            result = await uploader.start()
        except Exception as exc:
            if not submitted:
                status = getattr(exc, "status", None)
                code = getattr(exc, "code", None)
                if status in (403, 406, 412) or code == 601:
                    raise BilibiliPreSubmitError(
                        f"B 站视频上传预检触发风控或人机校验（HTTP {status or code}），视频未上传也未提交。"
                        "请先在浏览器打开 B 站创作中心（member.bilibili.com）完成验证或稍后重试，"
                        "也可使用已准备好的视频与封面手动投稿。"
                    ) from None
                code_note = f"，状态码 {status}" if status is not None else (f"，错误码 {code}" if code is not None else "")
                raise BilibiliPreSubmitError(
                    f"B 站视频上传在提交前失败（阶段：{stage}，错误类型：{type(exc).__name__}{code_note}），视频未提交至平台。"
                ) from None
            raise
        bvid, aid = None, None
        if isinstance(result, dict):
            data = result.get("data") if isinstance(result.get("data"), dict) else {}
            bvid = result.get("bvid") or data.get("bvid")
            aid = result.get("aid") or data.get("aid")
        if not bvid and not aid:
            raise RuntimeError("平台未返回稿件 ID，发布结果需人工核对。")
        return {"bvid": bvid, "aid": aid, "url": "https://www.bilibili.com/video/" + str(bvid or "av" + str(aid))}

    async def listen(self, room_id, on_event):
        from bilibili_api import live
        self.listener = live.LiveDanmaku(room_id, credential=await self.fresh_credential(), max_retry=5)
        for event_name in ("DANMU_MSG", "SEND_GIFT", "GUARD_BUY", "SUPER_CHAT_MESSAGE", "INTERACT_WORD"):
            self.listener.on(event_name)(on_event)
        try:
            await self.listener.connect()
        finally:
            self.listener = None

    async def disconnect(self):
        if self.listener:
            try:
                await self.listener.disconnect()
            except Exception as exc:
                logger.debug("断开弹幕监听器异常已忽略: %s", exc)  # Disconnected/connecting SDK clients have no active socket to close.
