import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bilibili_api import Credential, ResponseCodeException, article, comment, dynamic, favorite_list, opus, session, video
from bilibili_api.utils import network, picture


@pytest.fixture
def wire(monkeypatch):
    client = SimpleNamespace(request=AsyncMock())
    monkeypatch.setattr(network, "get_client", lambda: client)
    monkeypatch.setattr(network, "get_wbi_mixin_key", AsyncMock(return_value="fixture-key"))
    monkeypatch.setattr(network.request_settings, "get_enable_auto_buvid", lambda: False)
    monkeypatch.setattr(network.request_settings, "get_enable_bili_ticket", lambda: False)
    return client.request


def reply(code=0, data=None):
    return network.BiliAPIResponse(
        200, {}, {}, json.dumps({"code": code, "data": data}).encode(), "https://api.bilibili.com/fixture",
    )


async def test_dynamic_create_delete_and_missing_readback_contract(wire):
    credential = Credential(sessdata="fixture", bili_jct="csrf-fixture")
    wire.side_effect = [reply(data={"dyn_id_str": "123"}), reply(data={}), reply(4101152)]
    result = await dynamic.send_dynamic(dynamic.BuildDynamic().add_plain_text("fixture"), credential)
    create = wire.call_args.kwargs
    assert create["url"].endswith("/feed/create/dyn")
    assert create["params"]["csrf"] == "csrf-fixture"
    assert create["headers"]["Content-Type"] == "application/json"
    contents = json.loads(create["data"])["dyn_req"]["content"]["contents"]
    assert contents == [{"raw_text": "fixture", "type": 1, "biz_id": ""}]
    item = dynamic.Dynamic(int(result["dyn_id_str"]), credential=credential)
    await item.delete()
    remove = wire.call_args.kwargs
    assert remove["url"].endswith("/rm_dynamic")
    assert remove["data"]["dynamic_id"] == 123
    with pytest.raises(ResponseCodeException) as exc:
        await item.get_info()
    assert exc.value.code == 4101152
    assert wire.call_args.kwargs["params"]["id"] == 123


async def test_dynamic_optional_modules_and_opus_unknown_nodes(wire):
    detail = {"item": {"basic": None, "modules": {"module_dynamic": None}}}
    document = {"item": {"basic": {"comment_type": 12, "rid_str": None}, "modules": [
        None, {"module_title": {"text": "Fixture title"}},
        {"module_content": {"paragraphs": [
            {"para_type": 1, "text": {"nodes": [None, {"other": {}}, {"word": {"words": "hello"}}]}},
            {"para_type": 1, "text": None},
            {"para_type": 2, "pic": {"pics": [None, {"url": None}, {"url": "https://example.test/img"}]}},
            {"para_type": 7, "code": {"lang": "language-python", "content": "a &lt; b"}},
        ]}},
    ]}}
    wire.side_effect = [reply(data=detail), reply(data=document)]
    item = dynamic.Dynamic(1234)
    assert await item.get_info() == detail
    assert not await item.is_opus()
    content = opus.Opus(1235)
    markdown = await content.markdown()
    assert "Fixture title" in markdown and "hello" in markdown
    assert "![](https://example.test/img)" in markdown
    assert "``` python\na < b" in markdown
    assert await content.get_images_raw_info() == [{"url": "https://example.test/img"}]


async def test_comment_statistics_is_json_in_form_and_cursor_is_escaped(wire):
    credential = Credential(sessdata="fixture", bili_jct="csrf-fixture")
    wire.side_effect = [reply(data={"rpid": 23}), reply(data={}), reply(data={"replies": []})]
    kind = comment.CommentResourceType.DYNAMIC
    created = await comment.send_comment("fixture", 123, kind, credential=credential)
    post = wire.call_args.kwargs
    assert json.loads(post["data"]["statistics"]) == {"appId": 100, "platform": 5}
    assert post["data"]["csrf"] == "csrf-fixture"
    assert "Content-Type" not in post["headers"]
    await comment.Comment(123, kind, created["rpid"], credential).delete()
    assert wire.call_args.kwargs["data"]["rpid"] == 23
    offset = '{"key":"line\\nwith-\\\\-slash"}'
    await comment.get_comments_lazy(123, kind, offset=offset, credential=credential)
    assert json.loads(wire.call_args.kwargs["params"]["pagination_str"]) == {"offset": offset}


def test_stream_selection_accepts_nullable_dash_fields_and_unknown_quality():
    data = {"video_info": {"durl": None, "dash": {
        "video": [
            None,
            {"id": 999, "base_url": "https://example.test/unknown"},
            {"id": 80, "base_url": "https://example.test/avc", "codecs": "avc1", "frame_rate": None},
            {"id": "80", "baseUrl": "https://example.test/av1", "codecs": "av01",
             "frameRate": "30000/1001", "backup_url": None, "sar": None,
             "SegmentBase": {"Initialization": "0-3", "indexRange": "4-8"}},
        ],
        "audio": None,
        "flac": {"audio": {"id": 30251, "baseUrl": "https://example.test/flac"}},
        "dolby": {"audio": [None, {}]},
    }}}
    parser = video.VideoDownloadURLDataDetecter(data)
    preferred, audio = parser.detect_best_streams()
    assert preferred.url.endswith("/av1")
    assert preferred.frame_rate == pytest.approx(30000 / 1001)
    assert preferred.backup_url == []
    assert preferred.sar == (1, 1)
    assert preferred.segment_base_index_range == "4-8"
    assert audio.audio_quality is video.AudioQuality.HI_RES
    assert parser.detect_best_streams(no_hires=True)[1] is None
    assert video.VideoDownloadURLDataDetecter({"dash": None}).detect_best_streams() == [None, None]
    assert video.VideoDownloadURLDataDetecter({"durl": [None, {"url": "mp4"}], "format": None}).detect_all() == [
        video.MP4StreamDownloadURL("mp4"),
    ]


async def test_video_interaction_form_contracts_without_account_mutations(wire):
    wire.return_value = reply(data={})
    target = video.Video(aid=12345, credential=Credential(sessdata="fixture", bili_jct="csrf-fixture"))
    await target.like(True)
    assert wire.call_args.kwargs["data"]["like"] == 1
    await target.like(False)
    assert wire.call_args.kwargs["data"]["like"] == 2
    await target.add_to_toview()
    assert wire.call_args.kwargs["data"]["aid"] == 12345
    await target.delete_from_toview()
    assert wire.call_args.kwargs["data"]["viewed"] == "false"
    await target.pay_coin(num=1)
    assert wire.call_args.kwargs["data"]["multiply"] == 1


async def test_private_favorite_create_and_single_folder_delete_form(wire):
    credential = Credential(sessdata="fixture", bili_jct="csrf-fixture")
    wire.side_effect = [reply(data={"id": 123}), reply(data={})]
    folder = await favorite_list.create_video_favorite_list("fixture", private=True, credential=credential)
    assert wire.call_args.kwargs["data"]["privacy"] == 1
    await favorite_list.delete_video_favorite_list([folder["id"]], credential)
    assert wire.call_args.kwargs["data"]["media_ids"] == "123"


async def test_article_renders_an_image_without_a_class(monkeypatch):
    item = article.Article(123)
    read_info = {"content": '<img data-src="https://example.test/img.png">'}
    monkeypatch.setattr(item, "get_all", AsyncMock(return_value={"readInfo": read_info}))
    await item.fetch_content()
    assert "https://example.test/img.png" in item.markdown()


async def test_picture_scheme_and_pillow_metadata(monkeypatch, tmp_path):
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a3ngAAAAASUVORK5CYII="
    )
    request = AsyncMock(return_value=reply())
    request.return_value.raw = png
    monkeypatch.setattr(picture, "get_client", lambda: SimpleNamespace(request=request))
    monkeypatch.setattr(picture, "tempfile", SimpleNamespace(gettempdir=lambda: str(tmp_path)))
    image = await picture.Picture.load_url("//example.test/fixture.png")
    assert request.call_args.kwargs["url"] == "https://example.test/fixture.png"
    assert (image.width, image.height, image.imageType) == (1, 1, "png")


async def test_session_scheduler_starts_and_shuts_down():
    scheduler = session.Session(Credential()).sched
    scheduler.start(paused=True)
    try:
        assert scheduler.running
        assert str(scheduler.timezone) == "Asia/Shanghai"
    finally:
        scheduler.shutdown()
        await asyncio.sleep(0)
    assert not scheduler.running
