"""Tests for subagent free control/multi-spawn/4h routing, avatar library, and Bilibili video/dynamic studio."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from agent_mailbox import AgentMailbox
from antigravity_client import normalize_model_name
from avatar_library import AvatarLibrary
from bilibili_studio import compose_video
from broadcast_service import BroadcastService, DraftBody
from config import AntigravityConfig, AppConfig
from console_tools.broker import ConsoleBroker


def _issue_ctx(broker: ConsoleBroker, tmp_path: Path, *, scope: str, msg_id: str = "m1"):
    return broker.issue_context(
        {
            "namespace": "ns1",
            "scope": scope,
            "session_key": "shared_main",
            "generation": 1,
            "sender_id": "master_1",
            "is_group": True,
            "conversation_id": scope.rsplit(":", 1)[-1],
            "main_agent": True,
            "turn_managed": True,
            "is_master": True,
            "self_activity_config": {"enabled": True},
            "work_permissions": {"access": "all", "allowlist": []},
            "output_dir": str(tmp_path / "out"),
        },
        tmp_path / "ctx",
    )


def test_cross_scope_subagent_control_and_post_reply_dispatch(tmp_path: Path):
    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    ctx_a = _issue_ctx(broker, tmp_path, scope="onebot:acc:group:1001", msg_id="m1")
    ctx_b = _issue_ctx(broker, tmp_path, scope="onebot:acc:group:2002", msg_id="m2")
    _, token_a = ConsoleBroker.from_context(ctx_a)
    _, token_b = ConsoleBroker.from_context(ctx_b)
    mailbox = AgentMailbox(broker)

    # Create subagent from group 1001 and simulate reply committed
    created = mailbox.operate(token_a, "create", name="资料搭档", task_type="search", text="第一份任务")
    aid = created["id"]
    broker.reply(token_a, ["好的"], finish=True)

    # Even after reply committed AND from a different shared scope (group 2002), main agent can freely inspect/stop/start/send/close
    listed = mailbox.operate(token_b, "list")["agents"]
    assert len(listed) == 1 and listed[0]["id"] == aid
    assert mailbox.operate(token_b, "status", agent_id=aid)["id"] == aid
    assert mailbox.operate(token_b, "stop", agent_id=aid)["state"] == "paused"
    restarted = mailbox.operate(token_b, "start", agent_id=aid, model="4h", text="跨群补充任务")
    assert restarted["state"] == "queued"
    closed = mailbox.operate(token_b, "close", agent_id=aid)
    assert closed["state"] == "closing"
    # Reopening a closed subagent via create or start works cleanly without error
    reopened = mailbox.operate(token_b, "create", name="资料搭档", task_type="search", text="重新激活继续干")
    assert reopened["id"] == aid
    assert reopened["state"] == "queued"


def test_multi_spawn_and_default_4h_model(tmp_path: Path):
    assert normalize_model_name("4h") == "gemini-4-hydrogen-medium"
    assert normalize_model_name("gemini-4-hydrogen") == "gemini-4-hydrogen-medium"
    assert normalize_model_name("4n") == "gemini-4-neon-medium"
    assert normalize_model_name("auto") == "auto"
    assert AntigravityConfig().subagent_model == "gemini-4-hydrogen-medium"

    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    ctx = _issue_ctx(broker, tmp_path, scope="onebot:acc:group:1001")
    _, token = ConsoleBroker.from_context(ctx)
    mailbox = AgentMailbox(broker)

    w1 = mailbox.operate(token, "create", name="并发组", text="任务A")
    w2 = mailbox.operate(token, "create", name="并发组", spawn_new=True, text="任务B")
    w3 = mailbox.operate(token, "create", text="匿名任务")
    assert len({w1["id"], w2["id"], w3["id"]}) == 3
    assert w2["name"] == "并发组-2"
    assert w3["name"].startswith("worker-")


def test_avatar_library_folder_import_chroma_and_cutout(tmp_path: Path):
    folder = tmp_path / "raw_avatars"
    folder.mkdir()
    # Green-screen expression image
    green = Image.new("RGB", (120, 160), (0, 220, 0))
    for y in range(40, 120):
        for x in range(40, 80):
            green.putpixel((x, y), (255, 180, 200))
    green.save(folder / "开心.jpg")
    # Normal pink-gradient outfit image
    outfit = Image.new("RGB", (120, 160), (255, 220, 235))
    outfit.save(folder / "女仆.jpg")

    lib = AvatarLibrary(tmp_path / "avatars")
    res = lib.import_folder(folder, persona_id="p_sakura")
    assert res["count"] == 2

    happy = lib.search("开心", persona_id="p_sakura", limit=1)
    assert len(happy) == 1
    assert happy[0]["category"] == "expression"
    assert happy[0]["chroma_key"] is True

    maid = lib.search("女仆", persona_id="p_sakura", limit=1)
    assert len(maid) == 1
    assert maid[0]["category"] == "outfit"
    assert maid[0]["chroma_key"] is False

    cutout_path = lib.export_cutout(happy[0]["id"], tmp_path / "cutout.png")
    assert cutout_path.is_file()
    with Image.open(cutout_path) as out_img:
        assert out_img.mode == "RGBA"
        # Corner green pixel should now be transparent
        assert out_img.getpixel((2, 2))[3] == 0
        # Center subject pixel remains opaque
        assert out_img.getpixel((60, 80))[3] == 255


def test_compose_video_and_dynamic_image_draft(tmp_path: Path):
    cfg_path = tmp_path / "config.yaml"
    AppConfig().save(cfg_path)

    folder = tmp_path / "raw_avatars"
    folder.mkdir()
    green = Image.new("RGB", (160, 200), (0, 210, 0))
    for y in range(40, 160):
        for x in range(40, 120):
            green.putpixel((x, y), (255, 190, 210))
    green.save(folder / "开心.jpg")
    lib = AvatarLibrary(tmp_path / "data" / "avatars")
    lib.import_folder(folder)

    result = compose_video(
        cfg_path,
        title="今天和大家打个招呼",
        scenes=[
            {"text": "哈喽呀，今天心情超好！", "emotion": "happy", "avatar_tag": "开心", "duration": 1.6},
            {"text": "新视频马上就好啦～", "emotion": "neutral", "avatar_tag": "开心", "duration": 1.6},
        ],
        resolution="640x360",
        fps=15,
        cover_avatar_tag="开心",
        cover_subtitle="樱吹雪的日常",
    )
    assert Path(result["video_path"]).is_file()
    assert Path(result["cover_path"]).is_file()
    assert result["scene_count"] == 2
    assert result["duration_seconds"] >= 3.0

    # Dynamic draft with avatar image + topic validates cleanly through BroadcastService
    svc = BroadcastService(cfg_path)
    av_path = lib.list(limit=1)[0]["path"]
    body = svc.validate_body("dynamic", {"text": "今天穿了新衣服拍了一小段视频～", "images": [av_path], "topic": "日常分享"})
    assert body["images"] == [str(Path(av_path).resolve())]
    assert len(body["images_sha256"]) == 1
    assert DraftBody.model_validate(body).topic == "日常分享"


def test_bilibili_adapter_fresh_credential_and_dynamic_publish(tmp_path: Path, monkeypatch):
    import asyncio
    from bilibili_adapter import BilibiliAdapter
    from bilibili_credentials import load_credentials, save_credentials

    cred_path = tmp_path / "bili.cred.json"
    save_credentials(cred_path, {
        "sessdata": "old_sess",
        "bili_jct": "old_jct",
        "buvid3": "b3",
        "dedeuserid": "12345",
        "ac_time_value": "old_ac",
    })
    adapter = BilibiliAdapter(cred_path)

    async def fake_check_refresh(self):
        return True

    async def fake_refresh(self):
        self.sessdata = "new_sess"
        self.bili_jct = "new_jct"
        self.ac_time_value = "new_ac"

    from bilibili_api import Credential, dynamic
    monkeypatch.setattr(Credential, "check_refresh", fake_check_refresh)
    monkeypatch.setattr(Credential, "refresh", fake_refresh)

    refreshed = asyncio.run(adapter.fresh_credential())
    assert refreshed.sessdata == "new_sess"
    persisted = load_credentials(cred_path)
    assert persisted["sessdata"] == "new_sess"
    assert persisted["bili_jct"] == "new_jct"
    assert persisted["ac_time_value"] == "new_ac"

    # Publish dynamic with image + topic
    img_path = tmp_path / "post.png"
    Image.new("RGB", (64, 64), (255, 200, 220)).save(img_path)
    captured = {}

    async def fake_send_dynamic(info, credential):
        captured["contents"] = info._BuildDynamic__text if hasattr(info, "_BuildDynamic__text") else None
        captured["pics"] = list(info.get_pics())
        captured["text_items"] = await info.get_contents(credential=credential)
        return {"id_str": "9988776655"}

    monkeypatch.setattr(dynamic, "send_dynamic", fake_send_dynamic)
    monkeypatch.setattr(Credential, "check_refresh", lambda self: asyncio.sleep(0, result=False))

    res = asyncio.run(adapter.publish_dynamic({"text": "新视频来啦", "topic": "樱吹雪日常", "images": [str(img_path)]}))
    assert res["dynamic_id"] == "9988776655"
    assert res["image_count"] == 1
    assert len(captured["pics"]) == 1
    assert any("#樱吹雪日常#" in str(x) for x in captured["text_items"])


def test_resolve_model_real_server_configs_and_aliases():
    from agent_transport import resolve_model

    server_data = {
        "defaultOverrideModelConfig": {"modelOrAlias": {"model": "MODEL_PLACEHOLDER_M532"}},
        "clientModelConfigs": [
            {"label": "Gemini 4 Neon (High)", "modelId": "gemini-4-neon-high", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M532"}},
            {"label": "Gemini 4 Hydrogen (Medium)", "modelId": "gemini-4-hydrogen-medium", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M526"}},
            {"label": "Gemini 4 Hydrogen (High)", "modelId": "gemini-4-hydrogen-high", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M525"}},
            {"label": "Gemini 3.8 Flash (Medium)", "modelId": "gemini-3.8-flash-medium", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M319"}},
        ],
    }
    assert resolve_model(server_data, "4h") == {"model": "MODEL_PLACEHOLDER_M526"}
    assert resolve_model(server_data, "gemini-4-hydrogen") == {"model": "MODEL_PLACEHOLDER_M526"}
    assert resolve_model(server_data, "gemini-4-hydrogen-high") == {"model": "MODEL_PLACEHOLDER_M525"}
    assert resolve_model(server_data, "4n-high") == {"model": "MODEL_PLACEHOLDER_M532"}
    assert resolve_model(server_data, "auto") == {"model": "MODEL_PLACEHOLDER_M532"}
    assert resolve_model(server_data, "flash") == {"model": "MODEL_PLACEHOLDER_M319"}


def test_prepare_video_pack_outputs_editing_assets_and_respects_ui_dropdown(tmp_path: Path):
    from bilibili_studio import prepare_video_pack

    cfg = AppConfig.model_validate({"video_voice": {"enabled": False, "default_language": "ja", "subtitle_language": "bilingual"}})
    cfg_path = tmp_path / "config.yaml"
    cfg.save(str(cfg_path))

    av_img = tmp_path / "happy.jpg"
    Image.new("RGB", (120, 160), (0, 220, 0)).save(av_img)
    AvatarLibrary(tmp_path / "data" / "avatars").import_file(av_img, ["开心"])

    res = prepare_video_pack(
        cfg_path,
        title="联手做视频企划",
        script_notes="主代理负责文案/配音/字幕/立绘，主人剪辑合片。",
        scenes=[
            {
                "text": "第一段台词",
                "spoken_text": "こんにちは。",
                "subtitle_ja": "こんにちは、今日は一緒に企画を作ります。",
                "subtitle_zh": "你好，今天我们一起来做视频企划。",
                "emotion": "happy",
                "avatar_tag": "开心",
                "note": "开场用快节奏 BGM 切入",
                "duration": 1.2,
            },
            {
                "text": "第二段收尾",
                "subtitle_ja": "またね！",
                "subtitle_zh": "下期再见！",
                "emotion": "neutral",
                "duration": 1.0,
            },
        ],
    )
    pack_dir = Path(res["pack_dir"])
    assert pack_dir.is_dir()
    assert Path(res["script_path"]).is_file()
    assert Path(res["subtitle_path"]).is_file()
    assert Path(res["full_audio_path"]).is_file()
    assert Path(res["cover_path"]).is_file()
    assert Path(res["timeline_path"]).is_file()
    assert len(res["audio_clips"]) == 2
    assert len(res["avatar_files"]) == 2
    assert res["audio_language"] == "ja"
    assert res["subtitle_language"] == "bilingual"

    srt_text = Path(res["subtitle_path"]).read_text(encoding="utf-8")
    assert "こんにちは、今日は一緒に企画を作ります。" in srt_text
    assert "你好，今天我们一起来做视频企划。" in srt_text
    script_text = Path(res["script_path"]).read_text(encoding="utf-8")
    assert "开场用快节奏 BGM 切入" in script_text
