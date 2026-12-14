"""
bilibili_api.clients.aiohttp

AioHTTPClient 实现
"""

from ..utils.network import (
    BiliAPIClient,
    BiliAPIFile,
    BiliAPIResponse,
    BiliWsMsgType,
    request_log,
)
import aiohttp # pylint: disable=E0401
from typing import Optional, Dict, Union, Tuple
import asyncio
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit

from ..exceptions import NetworkException


class AioHTTPClient(BiliAPIClient):
    """
    aiohttp 模块请求客户端
    """

    def __init__(
        self,
        proxy="",
        timeout=0,
        verify_ssl=True,
        trust_env=True,
        session: Optional[aiohttp.ClientSession] = None,
    ):
        self.__args: dict = {
            "proxy": proxy,
            "timeout": timeout,
            "verify_ssl": verify_ssl,
            "trust_env": trust_env,
        }
        self.__use_args: bool = True
        self.__need_update_session: bool = False
        self.__session: aiohttp.ClientSession
        if session:
            self.__use_args = False
            self.__session = session
        else:
            self.__session = aiohttp.ClientSession(
                loop=asyncio.get_event_loop(),
                trust_env=self.__args["trust_env"],
                connector=aiohttp.TCPConnector(ssl=self.__args["verify_ssl"]),
            )
        self.__wss: Dict[int, aiohttp.ClientWebSocketResponse] = {}
        self.__ws_cnt: int = 0
        self.__downloads: Dict[int, aiohttp.ClientResponse] = {}
        self.__download_cnt: int = 0

    def get_wrapped_session(self) -> aiohttp.ClientSession:
        return self.__session

    def set_proxy(self, proxy: str = "") -> None:
        self.__use_args = True
        self.__args["proxy"] = proxy

    def set_timeout(self, timeout: float = 0) -> None:
        self.__use_args = True
        self.__args["timeout"] = timeout

    def set_verify_ssl(self, verify_ssl: bool = True) -> None:
        self.__use_args = True
        self.__args["verify_ssl"] = verify_ssl
        self.__need_update_session = True

    def set_trust_env(self, trust_env: bool = True) -> None:
        self.__use_args = True
        self.__args["trust_env"] = trust_env
        self.__need_update_session = True

    async def __update_session(self) -> None:
        if self.__need_update_session:
            previous = self.__session
            self.__session = aiohttp.ClientSession(
                trust_env=self.__args["trust_env"],
                connector=aiohttp.TCPConnector(ssl=self.__args["verify_ssl"]),
                cookie_jar=previous.cookie_jar,
            )
            self.__need_update_session = False
            await previous.close()

    def __request_options(self) -> dict:
        if not self.__use_args:
            return {}
        return {
            "proxy": self.__args["proxy"] or None,
            "timeout": aiohttp.ClientTimeout(total=self.__args["timeout"] or None),
        }

    async def request(
        self,
        method: str = "",
        url: str = "",
        params: dict = {},
        data: Union[dict, str, bytes] = {},
        files: Dict[str, BiliAPIFile] = {},
        headers: dict = {},
        cookies: dict = {},
        allow_redirects: bool = True,
    ) -> BiliAPIResponse:
        request_log.dispatch(
            "REQUEST",
            "发起请求",
            {
                "method": method,
                "url": url,
                "params": params,
                "data": data,
                "files": files,
                "headers": headers,
                "cookies": cookies,
                "allow_redirects": allow_redirects,
            },
        )
        await self.__update_session()
        if files:
            if not isinstance(data, dict):
                raise TypeError("Multipart requests require form fields in a dict")
            form = aiohttp.FormData()
            for key, value in data.items():
                values = value if isinstance(value, (list, tuple)) else [value]
                for field in values:
                    form.add_field(key, field if isinstance(field, str) else str(field))
            for key, value in files.items():
                path = Path(value.path)
                form.add_field(
                    name=key, value=path.read_bytes(),
                    content_type=value.mime_type, filename=path.name,
                )
            data = form
        scoped_cookies = SimpleCookie(cookies)
        for cookie in scoped_cookies.values():
            cookie["domain"] = urlsplit(url).hostname or ""
        try:
            async with self.__session.request(
                method=method, url=url, params=params, data=data,
                headers=headers, cookies=scoped_cookies, allow_redirects=allow_redirects,
                **self.__request_options(),
            ) as resp:
                resp_cookies = {}
                for response in (*resp.history, resp):
                    resp_cookies.update({key: item.value for key, item in response.cookies.items()})
                bili_api_resp = BiliAPIResponse(
                    code=resp.status,
                    headers={key.lower(): value for key, value in resp.headers.items()},
                    cookies=resp_cookies,
                    raw=await resp.read(),
                    url=str(resp.url),
                )
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise NetworkException(-1, type(exc).__name__) from exc
        request_log.dispatch(
            "RESPONSE",
            "获得响应",
            {
                "code": bili_api_resp.code,
                "headers": bili_api_resp.headers,
                "cookies": bili_api_resp.cookies,
                "data": bili_api_resp.raw,
                "url": bili_api_resp.url,
            },
        )
        return bili_api_resp

    async def download_create(
        self,
        url: str = "",
        headers: dict = {},
    ) -> int:
        await self.__update_session()
        self.__download_cnt += 1
        request_log.dispatch(
            "DWN_CREATE",
            "开始下载",
            {
                "id": self.__download_cnt,
                "url": url,
                "headers": headers,
            },
        )
        self.__downloads[self.__download_cnt] = await self.__session.get(
            url=url, headers=headers, **self.__request_options()
        )
        return self.__download_cnt

    async def download_chunk(self, cnt: int) -> bytes:
        resp = self.__downloads[cnt]
        data = await anext(resp.content.iter_chunked(4096))
        request_log.dispatch(
            "DWN_PART",
            "收到部分下载数据",
            {"id": cnt, "data": data},
        )
        return data

    def download_content_length(self, cnt: int) -> int:
        resp = self.__downloads[cnt]
        return int(resp.headers.get("content-length", "0"))

    async def download_close(self, cnt: int) -> None:
        resp = self.__downloads[cnt]
        resp.release()
        await resp.wait_for_close()
        del self.__downloads[cnt]
        request_log.dispatch(
            "DWN_CLOSE",
            "结束下载",
            {"id": cnt},
        )

    async def ws_create(
        self, url: str = "", params: dict = {}, headers: dict = {}
    ) -> int:
        await self.__update_session()
        self.__ws_cnt += 1
        request_log.dispatch(
            "WS_CREATE",
            "开始 WebSocket 连接",
            {
                "id": self.__ws_cnt,
                "url": url,
                "params": params,
                "headers": headers,
            },
        )
        self.__wss[self.__ws_cnt] = await self.__session.ws_connect(
            url=url, params=params, headers=headers,
            **({"proxy": self.__args["proxy"] or None} if self.__use_args else {}),
        )
        return self.__ws_cnt

    async def ws_recv(self, cnt: int) -> Tuple[bytes, BiliWsMsgType]:
        msg = await self.__wss[cnt].receive()
        request_log.dispatch(
            "WS_RECV",
            "收到 WebSocket 数据",
            {"id": cnt, "data": msg.data, "flags": msg.type.value},
        )
        return msg.data, BiliWsMsgType(msg.type.value)

    async def ws_send(self, cnt: int, data: bytes) -> None:
        request_log.dispatch(
            "WS_SEND",
            "发送 WebSocket 数据",
            {"id": cnt, "data": data},
        )
        return await self.__wss[cnt].send_bytes(data)

    async def ws_close(self, cnt: int) -> None:
        request_log.dispatch(
            "WS_CLOSE",
            "关闭 WebSocket 请求",
            {"id": cnt},
        )
        return await self.__wss[cnt].close()

    async def close(self):
        await self.__session.close()

    __init__.__doc__ = BiliAPIClient.__init__.__doc__
    get_wrapped_session.__doc__ = BiliAPIClient.get_wrapped_session.__doc__
    set_proxy.__doc__ = BiliAPIClient.set_proxy.__doc__
    set_timeout.__doc__ = BiliAPIClient.set_timeout.__doc__
    set_verify_ssl.__doc__ = BiliAPIClient.set_verify_ssl.__doc__
    set_trust_env.__doc__ = BiliAPIClient.set_trust_env.__doc__
    request.__doc__ = BiliAPIClient.request.__doc__
    download_create.__doc__ = BiliAPIClient.download_create.__doc__
    download_chunk.__doc__ = BiliAPIClient.download_chunk.__doc__
    download_content_length.__doc__ = BiliAPIClient.download_content_length.__doc__
    ws_create.__doc__ = BiliAPIClient.ws_create.__doc__
    ws_recv.__doc__ = BiliAPIClient.ws_recv.__doc__
    ws_send.__doc__ = BiliAPIClient.ws_send.__doc__
    ws_close.__doc__ = BiliAPIClient.ws_close.__doc__
    close.__doc__ = BiliAPIClient.close.__doc__
