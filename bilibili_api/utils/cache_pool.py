article2dynamic: dict = {}
dynamic2article: dict = {}
article_is_note: dict = {}
dynamic_is_article: dict = {}
dynamic_is_opus: dict = {}


def remember_dynamic_article(dynamic_id: int, basic: dict) -> None:
    if str(basic.get("comment_type")) == "12":
        try:
            article_id = int(basic.get("rid_str") or basic.get("rid") or 0)
        except (TypeError, ValueError):
            article_id = 0
        if article_id > 0:
            dynamic2article[dynamic_id] = article_id
            article2dynamic[article_id] = dynamic_id
    dynamic_is_article[dynamic_id] = dynamic_id in dynamic2article
