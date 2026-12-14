"""
bilibili_api.opus

图文相关
"""

import asyncio
import yaml
from typing import Dict, List, Optional
from . import article
from . import dynamic
from .utils.network import Api, Credential
from .utils.utils import get_api, img_auto_scheme
from .utils import cache_pool
from .utils.picture import Picture
from .exceptions import ArgsException, ResponseCodeException
import html


API = get_api("opus")


class Opus:
    """
    图文类。

    Attributes:
        credential (Credential): 凭据类
    """

    def __init__(self, opus_id: int, credential: Optional[Credential] = None):
        self.__id = opus_id
        self.__info = None
        self.credential: Credential = credential if credential else Credential()

    def get_opus_id(self) -> int:
        """
        获取图文 id

        Returns:
            int: 图文 idd
        """
        return self.__id

    async def is_article(self) -> bool:
        """
        获取图文是否同时为专栏

        如果是，则专栏/图文/动态数据共享，可以投币

        Returns:
            bool: 是否同时为专栏
        """
        if cache_pool.dynamic_is_article.get(self.__id) is None:
            await self.get_info()
        return cache_pool.dynamic_is_article[self.__id]

    async def turn_to_article(self) -> "article.Article":
        """
        对专栏图文，转换为专栏（评论、点赞等数据专栏/动态/图文共享）

        如图文无对应专栏将报错。

        Returns:
            article.Article: 专栏类
        """
        # 此处建议先阅读 dynamic.turn_to_article 注释再尝试理解
        if cache_pool.dynamic2article.get(self.__id) is None:
            await self.get_info()
            if not await self.is_article():
                raise ArgsException("提供的动态无对应专栏")
        return article.Article(
            cvid=cache_pool.dynamic2article[self.__id], credential=self.credential
        )

    def turn_to_dynamic(self) -> "dynamic.Dynamic":
        """
        转为动态

        图文完全包含于动态，且图文与专栏 id 数值上一致，因此此函数绝对成功。

        Returns:
            dynamic.Dynamic: 对应的动态类
        """
        return dynamic.Dynamic(dynamic_id=self.__id, credential=self.credential)

    async def get_info(self):
        """
        获取图文基本信息

        Returns:
            dict: 调用 API 返回的结果
        """
        if self.__info is None:
            api = API["info"]["detail"]
            params = {
                "timezone_offset": -480,
                "id": self.__id,
                "features": "onlyfansVote,onlyfansAssetsV2,decorationCard,htmlNewStyle,ugcDelete,editable,opusPrivateVisible",
            }
            info = (
                await Api(**api, credential=self.credential)
                .update_params(**params)
                .result
            )
            if isinstance(info, dict) and info.get("fallback"):
                raise ArgsException("传入的 opus_id 不正确")
            item = info.get("item") if isinstance(info, dict) else None
            if not isinstance(item, dict):
                raise ResponseCodeException(-1, "图文详情响应缺少 item")
            if isinstance(item.get("basic"), dict):
                cache_pool.remember_dynamic_article(self.__id, item["basic"])
            else:
                cache_pool.dynamic_is_article.setdefault(self.__id, False)
            cache_pool.dynamic_is_opus[self.__id] = True
            self.__info = info
        return self.__info

    async def markdown(self) -> str:
        """
        将图文转为 markdown

        Returns:
            str: markdown 内容
        """
        await self.get_info()

        title, paragraphs = self.__content()
        markdown = f"# {title}\n\n"
        for para in paragraphs:
            if not isinstance(para, dict):
                continue
            para_raw = ""
            if para.get("para_type") == 1:
                for node in (para.get("text") or {}).get("nodes") or []:
                    if not isinstance(node, dict):
                        continue
                    rich = node.get("rich")
                    word = node.get("word")
                    if isinstance(rich, dict):
                        emoji = rich.get("emoji") or {}
                        url = emoji.get("icon_url") or rich.get("jump_url") or ""
                        if url.startswith("//"):
                            url = "https:" + url
                        if emoji:
                            raw = f"<img width=50px height=50px src={url}> "
                        else:
                            text = rich.get("text") or ""
                            raw = f"[{text}]({url})" if url else text
                    elif isinstance(word, dict):
                        raw = word.get("words") or ""
                        if (word.get("style") or {}).get("bold"):
                            raw = f"**{raw}**"
                    else:
                        continue
                    para_raw += raw + " "
            elif para.get("para_type") == 2:
                para_raw = "".join(f'![]({pic["url"]}) \n' for pic in self.__images(para))
            elif para.get("para_type") == 7:
                code = para.get("code") or {}
                lang = (code.get("lang") or "").removeprefix("language-")
                content = html.unescape(code.get("content") or "")
                para_raw = f"``` {lang}\n{content}\n```\n\n"
            if para.get("align") == 1:
                para_raw = f"<center>\n\n{para_raw}\n\n</center>"
            markdown += f"{para_raw}\n\n"

        meta_yaml = yaml.safe_dump(self.__info, allow_unicode=True)
        content = f"---\n{meta_yaml}\n---\n\n{markdown}"
        return content

    async def get_images_raw_info(self) -> List[Dict]:
        """
        获取图文所有图片原始信息

        Returns:
            list: 图片信息
        """
        await self.get_info()

        _, paragraphs = self.__content()
        return [pic for para in paragraphs if isinstance(para, dict) for pic in self.__images(para)]

    def __content(self) -> tuple[str, list]:
        title, paragraphs = "", []
        modules = self.__info["item"].get("modules") or []
        if isinstance(modules, dict):
            modules = [modules]
        for module in modules:
            if not isinstance(module, dict):
                continue
            if isinstance(module.get("module_title"), dict):
                title = module["module_title"].get("text") or ""
            if isinstance(module.get("module_content"), dict):
                paragraphs = module["module_content"].get("paragraphs") or []
        return title, paragraphs

    @staticmethod
    def __images(paragraph: dict) -> list[dict]:
        if paragraph.get("para_type") != 2:
            return []
        return [
            pic for pic in (paragraph.get("pic") or {}).get("pics") or []
            if isinstance(pic, dict) and pic.get("url")
        ]

    async def get_images(self) -> List["Picture"]:
        """
        获取图文所有图片并转为 Picture 类

        Returns:
            list: 图片信息
        """
        result = []
        images_raw_info = await self.get_images_raw_info()
        for image in images_raw_info:
            result.append(await Picture().load_url(url=img_auto_scheme(image["url"])))
        return result

    async def set_like(self, status: bool) -> dict:
        """
        设置图文点赞状态

        Args:
            status (bool, optional): 点赞状态. Defaults to True.

        Returns:
            dict: 调用 API 返回的结果
        """
        return await self.turn_to_dynamic().set_like(status)

    async def set_favorite(self, status: bool = True) -> dict:
        """
        设置图文收藏状态

        Args:
            status (bool, optional): 收藏状态. Defaults to True

        Returns:
            dict: 调用 API 返回的结果
        """
        return await self.turn_to_dynamic().set_favorite(status)

    async def add_coins(self) -> dict:
        """
        给专栏投币，目前只能投一个

        Returns:
            dict: 调用 API 返回的结果
        """
        return await (await self.turn_to_article()).add_coins()

    async def get_reaction(self, offset: str = "") -> dict:
        """
        获取点赞、转发

        Args:
            offset (str, optional): 偏移值（下一页的第一个动态 ID，为该请求结果中的 offset 键对应的值），类似单向链表. Defaults to ""

        Returns:
            dict: 调用 API 返回的结果
        """
        return await self.turn_to_dynamic().get_reaction(offset=offset)

    async def get_rid(self) -> int:
        """
        获取 rid，以传入 `comment.get_comments_lazy` 等函数 oid 参数对评论区进行操作

        Returns:
            int: rid
        """
        return int((await self.get_info())["item"]["basic"]["rid_str"])
