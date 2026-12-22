"""C 线检索校准集：标注查询的期望排序（中文同义/实体/时效/强弱匹配）。

权重经 memory.search_weights 可配置；本集在默认权重下校准全过。
改权重或分词后先跑本文件，排序回归会在这里暴露。
"""

from __future__ import annotations

import json

import pytest

from markbot.memory.store import MemoryStore


@pytest.fixture(scope="module")
def calibrated(tmp_path_factory):
    learned = tmp_path_factory.mktemp("calibration") / "learned"
    store = MemoryStore(learned)
    store.remember("用户偏好：回复用中文，简洁直接", lifespan="permanent")
    pages = [
        ("部署指南", "蓝绿发布流程：部署前备份数据库，部署失败自动回滚", "durable"),
        ("缓存策略", "写后删缓存，热点数据预热，失效时间三十分钟", "durable"),
        ("飞书渠道", "发送失败重试两次，仍失败告警到运维群", "durable"),
        ("数据库备份", "每天凌晨全量备份，保留十四天，异地存档一份", "durable"),
        ("电脑配置", "计算机内存三十二GB，硬盘两TB", "durable"),
        ("联系方式", "移动电话尾号八八八八，邮箱 user@example.com", "durable"),
        ("会议安排", "每周一例会十点开始，提前发议程", "durable"),
        ("密码管理", "口令每九十天轮换一次，不复用", "durable"),
        ("图片处理", "照片压缩到一兆以内再上传", "durable"),
        ("people/张三", "张三负责后端开发，熟悉数据库与接口", "durable"),
        ("people/李四", "李四负责前端开发，熟悉界面设计", "durable"),
        ("projects/markbot2", "项目使用 Python 开发，记忆模块在 memory 目录", "durable"),
        ("日志排查", "错误日志在 logs 目录，先看 runtime 输出", "durable"),
        ("API限流", "rate limit 每分钟六十次，超限返回 429", "durable"),
        ("明日天气", "杭州明天晴，最高二十五度", "ephemeral"),
        ("杂记", "部署指南里提到过这件事，仅此一句", "durable"),
    ]
    for topic, fact, lifespan in pages:
        receipt = store.remember(fact, target="wiki", topic=topic, lifespan=lifespan)
        assert receipt.ok, (topic, receipt.message)
    return store


# (查询, 期望第一名应包含的文本) —— 覆盖同义/实体/强弱/英文/数字
CASES = [
    ("中文回复", "回复用中文"),
    ("简洁直接", "简洁直接"),
    ("答复中文", "回复用中文"),          # 同义：答复->回复
    ("喜好中文", "回复用中文"),          # 同义：喜好->偏好
    ("部署回滚", "蓝绿发布"),
    ("蓝绿发布", "蓝绿发布"),
    ("发布回滚", "蓝绿发布"),            # 同义：发布->部署
    ("部署指南", "部署指南"),            # 标题强匹配压正文提及（杂记）
    ("数据库备份", "数据库备份"),
    ("备份保留十四天", "保留十四天"),
    ("存档十四天", "保留十四天"),        # 同义：存档->备份
    ("缓存失效", "写后删缓存"),
    ("热点预热", "热点数据预热"),
    ("删除缓存", "写后删缓存"),
    ("飞书重试", "重试两次"),
    ("发送失败告警", "告警到运维群"),
    ("电脑内存", "计算机内存"),          # 同义：电脑->计算机
    ("计算机硬盘", "硬盘两TB"),
    ("移动电话", "尾号八八八八"),
    ("手机尾号", "尾号八八八八"),        # 同义：手机->移动电话
    ("邮件", "邮箱"),                    # 同义：邮件->邮箱
    ("例会十点", "例会十点"),
    ("会议议程", "提前发议程"),          # 同义：会议->例会
    ("密码轮换", "口令每九十天轮换"),    # 同义：密码->口令
    ("图片压缩", "照片压缩"),            # 同义：图片->照片
    ("照片一兆", "一兆以内"),
    ("张三后端", "张三负责后端"),
    ("people 张三", "张三负责后端"),     # 实体归组
    ("张三数据库", "张三负责后端"),
    ("李四前端", "李四负责前端"),
    ("界面设计", "界面设计"),
    ("前端开发", "李四负责前端"),
    ("markbot2 记忆模块", "记忆模块"),
    ("projects markbot2", "Python"),     # 实体归组
    ("故障记录", "错误日志"),            # 同义：故障->错误，记录->日志
    ("错误日志", "错误日志"),
    ("rate limit", "rate limit"),
    ("429", "429"),
    ("杭州天气", "杭州明天晴"),
    ("最高二十五度", "最高二十五度"),
]


@pytest.mark.parametrize("query,expected", CASES)
def test_calibration_top_hit(calibrated, query, expected):
    hits = calibrated.search(query, limit=5)
    assert hits, query
    top = hits[0]
    assert expected in top["text"] or expected in top["title"], (
        query, [(hit["title"], hit["text"], hit["score"]) for hit in hits]
    )


def test_calibration_stale_and_lifespan_ordering(tmp_path):
    store = MemoryStore(tmp_path / "learned")
    store.remember("缓存失效策略：写后删缓存", target="wiki", topic="缓存甲",
                   lifespan="permanent")
    store.remember("缓存失效策略：写后删缓存", target="wiki", topic="缓存乙",
                   lifespan="ephemeral")
    index = json.loads(store.index_path.read_text(encoding="utf-8"))
    for entry in index["entries"].values():
        if entry["title"] == "缓存乙":
            entry["review_after"] = "2020-01-01"
            entry["updated_at"] = "2020-01-01"
    store.index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    titles = [hit["title"] for hit in store.search("缓存失效")]
    assert titles.index("缓存甲") < titles.index("缓存乙")


def test_calibration_weights_configurable(tmp_path):
    learned = tmp_path / "learned"
    MemoryStore(learned).remember("部署指南正文提到回滚", target="wiki", topic="杂记")
    MemoryStore(learned).remember("无关内容填充", target="wiki", topic="部署指南")
    default_hits = MemoryStore(learned).search("部署指南")
    assert default_hits[0]["title"] == "部署指南"  # 标题权重默认生效
    # 把标题/短语权重压到 0 后，正文命中的页面应反超
    weighted = MemoryStore(
        learned,
        config={"memory": {"search_weights": {
            "title_weight": 0.01, "phrase_title": 0.0, "phrase_body": 0.0,
        }}},
    )
    hits = weighted.search("部署指南")
    assert hits[0]["title"] == "杂记"
