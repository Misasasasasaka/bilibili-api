"""
bilibili_api.clients.httpx

HTTPXClient 实现
"""

from ..utils.network import (
    BiliAPIClient,
    BiliAPIFile,
    BiliAPIResponse,
    request_log,
)
from ..exceptions import ApiException, NetworkException
from contextlib import ExitStack
from pathlib import Path
import httpx  # pylint: disable=E0401
from typing import AsyncGenerator, Optional, Dict, Union


class HTTPXClient(BiliAPIClient):
    """
    httpx 模块请求客户端
    """

    def __init__(
        self,
        proxy: str = "",
        timeout: float = 0.0,
        verify_ssl: bool = True,
        trust_env: bool = True,
        http2: bool = False,
        session: Optional[httpx.AsyncClient] = None,
    ) -> None:
        """
        Args:
            proxy (str, optional): 代理地址. Defaults to "".
            timeout (float, optional): 请求超时时间. Defaults to 0.0.
            verify_ssl (bool, optional): 是否验证 SSL. Defaults to True.
            trust_env (bool, optional): `trust_env`. Defaults to True.
            http2 (bool, optional): 是否使用 HTTP2. Defaults to False.
            session (object, optional): 会话对象. Defaults to None.

        Note: 仅当用户只提供 `session` 参数且用户中途未调用 `set_xxx` 函数才使用用户提供的 `session`。
        """
        self.__proxy = proxy
        self.__timeout = timeout
        self.__verify_ssl = verify_ssl
        self.__trust_env = trust_env
        self.__http2 = http2
        self.__session_changed = False
        self.__retired_sessions = []
        self.__active_requests = 0
        if session:
            self.__session = session
        else:
            self.__session = httpx.AsyncClient(
                timeout=self.__timeout or None,
                proxy=self.__proxy if self.__proxy != "" else None,
                verify=self.__verify_ssl,
                trust_env=self.__trust_env,
                http2=self.__http2,
            )
        self.__downloads: Dict[int, httpx.Response] = {}
        self.__download_iter: Dict[int, AsyncGenerator] = {}
        self.__download_cnt: int = 0

    def get_wrapped_session(self) -> httpx.AsyncClient:
        if self.__session_changed:
            previous = self.__session
            self.__session = httpx.AsyncClient(
                timeout=self.__timeout or None,
                proxy=self.__proxy or None,
                verify=self.__verify_ssl,
                trust_env=self.__trust_env,
                http2=self.__http2,
                cookies=previous.cookies.jar,
                event_hooks=previous.event_hooks,
            )
            self.__retired_sessions.append(previous)
            self.__session_changed = False
        return self.__session

    async def __close_retired_sessions(self) -> None:
        if self.__active_requests or self.__downloads:
            return
        retired, self.__retired_sessions = self.__retired_sessions, []
        for session in retired:
            await session.aclose()

    def set_proxy(self, proxy: str = "") -> None:
        self.__proxy = proxy
        self.__session_changed = True

    def set_timeout(self, timeout: float = 0.0) -> None:
        self.__timeout = timeout
        self.__session.timeout = timeout or None

    def set_verify_ssl(self, verify_ssl: bool = True) -> None:
        self.__verify_ssl = verify_ssl
        self.__session_changed = True

    def set_trust_env(self, trust_env: bool = True) -> None:
        self.__trust_env = trust_env
        self.__session_changed = True

    def set_http2(self, http2: bool = False) -> None:
        """
        设置是否使用 http2.

        Args:
            impersonate (str, optional): 是否使用 http2. Defaults to False.
        """
        self.__http2 = http2
        self.__session_changed = True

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
        if files and not isinstance(data, dict):
            raise TypeError("Multipart requests require form fields in a dict")
        session = self.get_wrapped_session()
        self.__active_requests += 1
        try:
            with ExitStack() as opened_files:
                attachments = {
                    key: (
                        Path(item.path).name,
                        opened_files.enter_context(open(item.path, "rb")),
                        item.mime_type,
                    )
                    for key, item in files.items()
                }
                req = session.build_request(
                    method, url, params=params, headers=headers, cookies=cookies or None,
                    data=data if isinstance(data, dict) else None,
                    content=data if isinstance(data, (str, bytes)) else None,
                    files=attachments or None,
                )
                resp = await session.send(req, follow_redirects=allow_redirects)
        except httpx.RequestError as exc:
            raise NetworkException(-1, type(exc).__name__) from exc
        finally:
            self.__active_requests -= 1
            await self.__close_retired_sessions()
        resp_header_items = resp.headers.multi_items()
        resp_headers = {}
        for item in resp_header_items:
            resp_headers[item[0]] = item[1]
        resp_cookies = {}
        for response in (*resp.history, resp):
            for cookie in response.cookies.jar:
                resp_cookies[cookie.name] = cookie.value
        bili_api_resp = BiliAPIResponse(
            code=resp.status_code,
            headers=resp_headers,
            cookies=resp_cookies,
            raw=resp.content,
            url=str(resp.url),
        )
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
        self.__download_cnt += 1
        download_id = self.__download_cnt
        request_log.dispatch(
            "DWN_CREATE",
            "开始下载",
            {
                "id": self.__download_cnt,
                "url": url,
                "headers": headers,
            },
        )
        session = self.get_wrapped_session()
        self.__active_requests += 1
        try:
            req = session.build_request(method="GET", url=url, headers=headers)
            response = await session.send(req, stream=True, follow_redirects=True)
            self.__downloads[download_id] = response
            self.__download_iter[download_id] = response.aiter_bytes(4096)
        except httpx.RequestError as exc:
            raise NetworkException(-1, type(exc).__name__) from exc
        finally:
            self.__active_requests -= 1
            await self.__close_retired_sessions()
        return download_id

    async def download_chunk(self, cnt: int) -> bytes:
        iter = self.__download_iter[cnt]
        data = await anext(iter)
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
        await resp.aclose()
        del self.__downloads[cnt]
        del self.__download_iter[cnt]
        await self.__close_retired_sessions()
        request_log.dispatch(
            "DWN_CLOSE",
            "结束下载",
            {"id": cnt},
        )

    async def ws_create(self, *args, **kwargs) -> None:
        """
        httpx 库暂未实现 WebSocket。相关讨论：<https://github.com/encode/httpx/issues/304>
        """
        raise ApiException(
            "httpx 库暂未实现 WebSocket。相关讨论：<https://github.com/encode/httpx/issues/304>"
        )

    async def ws_send(self, *args, **kwargs) -> None:
        """
        httpx 库暂未实现 WebSocket。相关讨论：<https://github.com/encode/httpx/issues/304>
        """
        raise ApiException(
            "httpx 库暂未实现 WebSocket。相关讨论：<https://github.com/encode/httpx/issues/304>"
        )

    async def ws_recv(self, *args, **kwargs) -> None:
        """
        httpx 库暂未实现 WebSocket。相关讨论：<https://github.com/encode/httpx/issues/304>
        """
        raise ApiException(
            "httpx 库暂未实现 WebSocket。相关讨论：<https://github.com/encode/httpx/issues/304>"
        )

    async def ws_close(self, *args, **kwargs) -> None:
        """
        httpx 库暂未实现 WebSocket。相关讨论：<https://github.com/encode/httpx/issues/304>
        """
        raise ApiException(
            "httpx 库暂未实现 WebSocket。相关讨论：<https://github.com/encode/httpx/issues/304>"
        )

    async def close(self) -> None:
        for download in list(self.__downloads):
            await self.download_close(download)
        await self.__close_retired_sessions()
        await self.__session.aclose()

    get_wrapped_session.__doc__ = BiliAPIClient.get_wrapped_session.__doc__
    set_proxy.__doc__ = BiliAPIClient.set_proxy.__doc__
    set_timeout.__doc__ = BiliAPIClient.set_timeout.__doc__
    set_verify_ssl.__doc__ = BiliAPIClient.set_verify_ssl.__doc__
    set_trust_env.__doc__ = BiliAPIClient.set_trust_env.__doc__
    request.__doc__ = BiliAPIClient.request.__doc__
    download_create.__doc__ = BiliAPIClient.download_create.__doc__
    download_chunk.__doc__ = BiliAPIClient.download_chunk.__doc__
    download_content_length.__doc__ = BiliAPIClient.download_content_length.__doc__
    close.__doc__ = BiliAPIClient.close.__doc__
