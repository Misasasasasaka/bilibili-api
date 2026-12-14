"""Run a bounded, serial Bilibili smoke batch from this checkout."""

import argparse
import asyncio
import json
import logging
import os
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import bilibili_api as bili
from bilibili_api import article, bangumi, comment, dynamic, favorite_list
from bilibili_api import homepage, hot, live, opus, rank, search, user, video
from bilibili_api.utils import network


HOSTS = {"api.bilibili.com", "api.live.bilibili.com", "api.vc.bilibili.com"}
RISK_CODES = {"-352", "-412", "-509"}
TIMEOUT = 8.0

@dataclass(frozen=True)
class Resource:
    create: tuple[str, str]
    delete: tuple[str, str]
    response_ids: tuple[str, ...]
    delete_id: str


DYNAMIC = Resource(
    ("api.bilibili.com", "/x/dynamic/feed/create/dyn"),
    ("api.vc.bilibili.com", "/dynamic_svr/v1/dynamic_svr/rm_dynamic"),
    ("dyn_id_str", "dyn_id"), "dynamic_id",
)
FAVORITE = Resource(
    ("api.bilibili.com", "/x/v3/fav/folder/add"),
    ("api.bilibili.com", "/x/v3/fav/folder/del"),
    ("id", "media_id"), "media_ids",
)
COMMENT = Resource(
    ("api.bilibili.com", "/x/v2/reply/add"),
    ("api.bilibili.com", "/x/v2/reply/del"),
    ("rpid_str", "rpid"), "rpid",
)
WRITE_BATCHES = {
    "write-dynamic": (DYNAMIC,),
    "write-favorite": (FAVORITE,),
    "write-comment": (DYNAMIC, COMMENT),
}


class StopSmoke(Exception):
    """Stop the batch and prevent any further requests."""


def has_challenge(payload: Any) -> bool:
    if isinstance(payload, list):
        return any(has_challenge(value) for value in payload)
    if not isinstance(payload, dict):
        return False
    if payload.get("v_voucher") or payload.get("geetest") or payload.get("need_captcha") is True:
        return True
    if payload.get("gt") and payload.get("challenge"):
        return True
    return any(has_challenge(value) for value in payload.values())


class RequestGate:
    def __init__(self, limit: int, writes: tuple[Resource, ...] = ()):
        self.limit = limit
        self.sent = 0
        self.reason = None
        self.step = None
        self.writes = writes
        self.started = set()
        self.rejected = set()
        self.created = {}
        self.removed = set()
        self.comment_target = None

    def stop(self, reason: str):
        self.reason = reason
        raise StopSmoke(reason)

    async def before(self, request):
        if self.reason:
            raise StopSmoke(self.reason)
        if (
            request.url.scheme != "https"
            or request.url.host not in HOSTS
            or request.url.port not in (None, 443)
        ):
            self.stop("请求超出该批次许可范围")
        route = request.url.host, request.url.path
        if request.method != "GET":
            self.check_write(request, route)
        if self.sent >= self.limit:
            self.stop("请求预算耗尽")
        if self.sent:
            delay = (4.0, 8.0) if self.writes else (1.5, 3.0)
            await asyncio.sleep(random.uniform(*delay))
        for resource in self.writes:
            if route == resource.create:
                self.started.add(resource)
        self.sent += 1

    def check_write(self, request, route):
        if not self.writes or request.method != "POST":
            self.stop("本批次禁止该写请求")
        form = parse_qs(request.content.decode())
        if route in (COMMENT.create, COMMENT.delete):
            target = self.comment_target
            if not target or form.get("oid") != [str(target[0])] or form.get("type") != [str(target[1].value)]:
                self.stop("评论目标未匹配本次新建动态")
        if route == FAVORITE.create and form.get("privacy") != ["1"]:
            self.stop("仅允许新建私有收藏夹")
        for resource in self.writes:
            if route == resource.create and resource not in self.started:
                reserve = 5 if resource == COMMENT else 3
                if self.limit - self.sent < reserve:
                    self.stop("清理预算不足")
                return
            if route == resource.delete and resource in self.created and resource not in self.removed:
                if form.get(resource.delete_id) == [self.created[resource]]:
                    return
        self.stop("写请求超出范围或未匹配本次创建 ID")

    async def after(self, response):
        if response.status_code in {412, 429, 509}:
            self.stop(f"HTTP {response.status_code}")
        content = await response.aread()
        if not content.lstrip().startswith(b"{"):
            if b"geetest" in content.lower() or b"v_voucher" in content:
                self.stop("检测到验证码")
            return
        try:
            payload = response.json()
        except ValueError:
            return
        code = payload.get("code")
        if str(code) in RISK_CODES:
            self.stop(f"业务码 {code}")
        if has_challenge(payload):
            self.stop("检测到验证码")
        route = response.request.url.host, response.request.url.path
        for resource in self.writes:
            if route == resource.create and resource in self.started:
                if code == 0:
                    created = returned_id(payload.get("data"), resource.response_ids)
                    if created is not None:
                        self.created[resource] = created
                elif isinstance(code, int):
                    self.rejected.add(resource)
            if route == resource.delete and code == 0:
                self.removed.add(resource)


def read_credential(path: str) -> bili.Credential:
    cookies = json.loads(Path(path).read_text(encoding="utf-8"))
    cookies = {key.lower(): value for key, value in cookies.items()}
    if not all(isinstance(cookies.get(key), str) and cookies[key] for key in ("sessdata", "bili_jct")):
        raise ValueError("凭证缺少登录字段")
    return bili.Credential(**{
        key: cookies[key]
        for key in ("sessdata", "bili_jct", "buvid3", "buvid4", "dedeuserid")
        if isinstance(cookies.get(key), str) and cookies[key]
    })


async def probe(label, action, gate):
    gate.step = label
    try:
        result = await asyncio.wait_for(action(), timeout=30)
    except StopSmoke:
        raise
    except bili.ResponseCodeException as exc:
        print(f"{label} FAIL 业务码 {exc.code}", flush=True)
    except bili.NetworkException as exc:
        print(f"{label} FAIL HTTP {exc.status}", flush=True)
    except Exception as exc:
        print(f"{label} FAIL {type(exc).__name__}", flush=True)
    else:
        if gate.reason:
            raise StopSmoke(gate.reason)
        print(f"{label} OK", flush=True)
        return True, result
    if gate.reason:
        raise StopSmoke(gate.reason)
    return False, None


def returned_id(result, fields):
    if not isinstance(result, dict):
        return None
    ids = {str(result[key]) for key in fields if result.get(key)}
    if len(ids) == 1:
        value = ids.pop()
        if value.isascii() and value.isdecimal() and int(value) > 0:
            return value
    return None


async def smoke_comment_write(item, credential, gate):
    ok, detail = await probe("dynamic.get_info", item.get_info, gate)
    if not ok:
        return False
    basic = detail["item"].get("basic") or {}
    rid = returned_id(basic, ("rid_str", "rid"))
    if not rid or str(basic.get("comment_type")) not in ("11", "17"):
        print("新动态未提供可确认的评论区类型或 ID。", flush=True)
        return False
    oid = int(rid)
    resource_type = comment.CommentResourceType(int(basic["comment_type"]))
    gate.comment_target = oid, resource_type
    try:
        await probe("comment.send_comment", lambda: comment.send_comment(
            "接口测试", oid, resource_type, credential=credential,
        ), gate)
    finally:
        if COMMENT in gate.created and not gate.reason:
            reply = comment.Comment(oid, resource_type, int(gate.created[COMMENT]), credential)
            await probe("comment.delete", reply.delete, gate)
    if COMMENT not in gate.removed:
        return False
    try:
        gate.step = "comment.check_deleted"
        await asyncio.wait_for(reply.get_sub_comments(), timeout=30)
    except bili.ResponseCodeException as exc:
        if exc.code in {-404, 12006}:
            print("评论定向删除及回查确认。", flush=True)
            return True
        print(f"评论删除回执成功，回查业务码 {exc.code}。", flush=True)
    except StopSmoke:
        raise
    except Exception as exc:
        print(f"评论删除回执成功，回查 {type(exc).__name__}。", flush=True)
    return False


async def smoke_dynamic_write(credential, gate, post_comment=False):
    comment_verified = not post_comment
    try:
        create_ok, _ = await probe(
            "dynamic.send_dynamic",
            lambda: dynamic.send_dynamic(dynamic.BuildDynamic().add_plain_text("接口测试"), credential),
            gate,
        )
        if post_comment and DYNAMIC in gate.created:
            item = dynamic.Dynamic(int(gate.created[DYNAMIC]), credential=credential)
            comment_verified = await smoke_comment_write(item, credential, gate)
    finally:
        if DYNAMIC in gate.created and not gate.reason:
            item = dynamic.Dynamic(int(gate.created[DYNAMIC]), credential=credential)
            await probe("dynamic.delete", item.delete, gate)
    if DYNAMIC not in gate.removed:
        return 1
    detail = network.Api(**dynamic.API["info"]["detail"], credential=credential)
    detail.update_params(id=gate.created[DYNAMIC], timezone_offset=-480)
    ok, payload = await probe("dynamic.check_deleted", lambda: detail.request(raw=True), gate)
    if ok and isinstance(payload, dict):
        data = payload.get("data")
        if payload.get("code") in {-404, 4101152} or (
            payload.get("code") == 0 and isinstance(data, dict) and not data.get("item")
        ):
            print("动态定向删除及回查确认。", flush=True)
            return 0 if create_ok and comment_verified else 1
    code = payload.get("code") if isinstance(payload, dict) else None
    if isinstance(code, int):
        print(f"动态删除回执成功，回查业务码 {code}。", flush=True)
    return 1


async def smoke_favorite_write(credential, gate):
    if not credential.dedeuserid or not credential.dedeuserid.isdecimal():
        print("缺少用于收藏夹回查的用户字段。", flush=True)
        return 1
    try:
        await probe("favorite_list.create", lambda: favorite_list.create_video_favorite_list(
            "接口测试", private=True, credential=credential,
        ), gate)
    finally:
        if FAVORITE in gate.created and not gate.reason:
            await probe("favorite_list.delete", lambda: favorite_list.delete_video_favorite_list(
                [int(gate.created[FAVORITE])], credential,
            ), gate)
    if FAVORITE not in gate.removed:
        return 1
    ok, data = await probe("favorite_list.check_deleted", lambda: favorite_list.get_video_favorite_list(
        int(credential.dedeuserid), credential=credential,
    ), gate)
    folders = data.get("list") if isinstance(data, dict) else None
    if ok and isinstance(folders, list) and all(
        isinstance(folder, dict) and folder.get("id") is not None for folder in folders
    ) and all(str(folder["id"]) != gate.created[FAVORITE] for folder in folders):
        print("私有收藏夹定向删除及回查确认。", flush=True)
        return 0
    return 1


async def video_streams(target):
    payload = await target.get_download_url(0)
    if not any(video.VideoDownloadURLDataDetecter(payload).detect_best_streams()):
        raise ValueError("播放响应没有可解析的流")


async def article_markdown(credential):
    item = article.Article(17973349, credential=credential)
    await item.fetch_content()
    return item.markdown()


async def run(batch, credential):
    writes = WRITE_BATCHES.get(batch, ())
    gate = RequestGate(10 if writes else 14, writes)
    network.select_client("httpx")
    network.request_settings.set_trust_env(False)
    network.request_settings.set_timeout(TIMEOUT)
    network.request_settings.set_wbi_retry_times(1)
    network.request_settings.set_enable_auto_buvid(False)
    network.request_settings.set_enable_bili_ticket(False)
    network.request_log.set_on(False)
    session = network.get_session()
    session.max_redirects = 0
    session.event_hooks["request"].append(gate.before)
    session.event_hooks["response"].append(gate.after)
    try:
        ok, logged_in = await probe("credential.check_valid", credential.check_valid, gate)
        if not (ok and logged_in is True):
            print("登录态未确认，结束批次。", flush=True)
            return 1
        if batch in {"write-dynamic", "write-comment"}:
            return await smoke_dynamic_write(credential, gate, post_comment=batch == "write-comment")
        if batch == "write-favorite":
            return await smoke_favorite_write(credential, gate)
        if batch == "core":
            target = video.Video(bvid="BV1uv411q7Mv", credential=credential)
            dynamic_id = 959229822831165446  # Public sample from the legacy tests.
            checks = [
                ("video.get_info", target.get_info),
                ("video.detect_best_streams", lambda: video_streams(target)),
                ("video.get_subtitle", lambda: subtitle(target)),
                ("video.get_danmaku_view", lambda: target.get_danmaku_view(page_index=0)),
                ("user.get_self_info", lambda: user.get_self_info(credential)),
                ("dynamic.get_info", dynamic.Dynamic(dynamic_id, credential).get_info),
                ("opus.markdown", opus.Opus(492064593401566298, credential).markdown),
                ("comment.get_comments_lazy", lambda: comment.get_comments_lazy(
                    target.get_aid(), comment.CommentResourceType.VIDEO, credential=credential
                )),
                ("search.search", lambda: search.search("Python")),
            ]
        elif batch == "catalog":
            target = video.Video(bvid="BV1uv411q7Mv", credential=credential)
            checks = [
                ("video.get_danmaku_view", lambda: target.get_danmaku_view(page_index=0)),
                ("opus.markdown", opus.Opus(492064593401566298, credential).markdown),
                ("favorite_list.get_video_favorite_list", lambda: favorite_list.get_video_favorite_list(
                    int(credential.dedeuserid), credential=credential
                )),
                ("homepage.get_videos", lambda: homepage.get_videos(credential)),
                ("hot.get_hot_videos", hot.get_hot_videos),
                ("rank.get_rank", rank.get_rank),
                ("live.get_self_info", lambda: live.get_self_info(credential)),
                ("bangumi.get_timeline", lambda: bangumi.get_timeline(bangumi.BangumiType.BANGUMI)),
                ("article.get_article_rank", article.get_article_rank),
            ]
        else:
            target = video.Video(bvid="BV1uv411q7Mv", credential=credential)
            checks = [
                ("video.detect_best_streams", lambda: video_streams(target)),
                ("opus.markdown", opus.Opus(492064593401566298, credential).markdown),
                ("article.markdown", lambda: article_markdown(credential)),
                ("dynamic.get_dynamic_page_info", lambda: dynamic.get_dynamic_page_info(credential)),
            ]
        success = True
        for label, action in checks:
            ok, _ = await probe(label, action, gate)
            success &= ok
        return 0 if success else 1
    except StopSmoke as exc:
        print(f"{gate.step} 熔断 {exc}", flush=True)
        return 2
    finally:
        await session.aclose()
        for resource in gate.started - gate.rejected - gate.removed:
            print(f"{resource.create[1]} 写入或清理状态未确认。", flush=True)
        print(f"请求总数 {gate.sent}", flush=True)


async def subtitle(target):
    return await target.get_subtitle(cid=await target.get_cid(0))


def main():
    if os.getenv("BILIBILI_SMOKE") != "1":
        raise SystemExit("请显式设置 BILIBILI_SMOKE=1。")
    expected = Path(__file__).resolve().parents[1] / "bilibili_api" / "__init__.py"
    if Path(bili.__file__).resolve() != expected:
        raise SystemExit("加载的 bilibili_api 不属于本工作树。")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", choices=("core", "catalog", "rendering", *WRITE_BATCHES))
    args = parser.parse_args()
    if args.batch in WRITE_BATCHES and os.getenv("BILIBILI_SMOKE_WRITE") != "1":
        raise SystemExit("写操作还需要显式设置 BILIBILI_SMOKE_WRITE=1。")
    logging.disable(logging.CRITICAL)
    path = os.getenv("BILIBILI_SMOKE_COOKIE_FILE")
    if not path:
        raise SystemExit("请将 BILIBILI_SMOKE_COOKIE_FILE 指向一份现有凭证文件。")
    try:
        credential = read_credential(path)
    except (OSError, ValueError, AttributeError):
        raise SystemExit("无法读取指定的凭证 JSON。") from None
    raise SystemExit(asyncio.run(run(args.batch, credential)))


if __name__ == "__main__":
    main()
