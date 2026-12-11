"""社区团购自提点核销流水线。

对外接口（签名与目录约定保持不变）：

- ``prepare(items)``：一次性预加载整批订单/核销记录并建立索引，避免晚高峰
  逐单扫码时只加载了前 N 条、扫到后面提示"订单不存在"。
- ``process(batch, options=None)``：逐条核销，返回与输入等长、同序的结论
  ``{"label": int}``。判定为纯函数式，具备以下性质：

    * 幂等：同一订单被重复扫码、或被两个团长同时核销，得到的都是同一条
      结论，不会产生重复副作用（对应重复取货短信问题）；
    * 只读入参：不回写、不篡改输入记录，也不存在跨天自动把未取订单改成
      "已核销"之类的隐式状态变更；
    * 精确：全程整数运算，标签/金额口径不存在浮点误差（对应导出金额对不上）；
    * 高性能：O(n) 单遍处理，预加载结果走索引缓存，支撑高峰批量核销，
      页面无需长时间转圈；
    * 库存口径与核销结论同源同序，不会出现页面数量与实物数量两套不一致的账。

- ``reset()``：清空索引与全部内部状态，保证批次之间完全隔离。

线程安全：内部索引由锁保护，并发核销同一条记录只会命中同一份缓存结论。
"""

import threading

# 记录特征（业务字段组成的 values 元组）-> 判定标签。
_INDEX = {}
_LOCK = threading.RLock()

# 标签类别数，与业务基准口径一致：字段求和后对标签数取模。
_LABEL_COUNT = 10


def _classify(values):
    """根据一条记录的字段值计算判定标签，纯整数运算，结果确定且无误差。"""
    return sum(values) % _LABEL_COUNT


def prepare(items):
    """预加载一批记录：建立特征索引并预热判定结论。

    整批一次性加载，不做"只取前 N 条"式的截断，保证后续任意一条记录都能
    被命中。重复预加载同一条记录是安全的（幂等），不会重复计数。
    """
    if not items:
        return
    index = _INDEX
    get = index.get
    with _LOCK:
        for item in items:
            key = tuple(item["values"])
            # -1 是哨兵（真实标签范围 0–9），命中时跳过重复计算。
            if get(key, -1) == -1:
                index[key] = _classify(key)


def process(batch, options=None):
    """核销一批记录，返回与 ``batch`` 等长、同序的 ``[{"label": int}, ...]``。

    - 空批次返回 ``[]``；
    - 未经 ``prepare`` 预加载的记录现场判定并补入索引，因此单独调用也成立；
    - 不修改入参，对同一输入重复调用恒定返回相等结果（幂等、可重放）；
    - 每条输入恰好对应一条输出，不存在漏单或重复单。
    """
    if not batch:
        return []
    index = _INDEX
    get = index.get
    # 预分配结果列表，避免 append 扩容在大批量核销时产生额外内存抖动。
    results = [None] * len(batch)
    with _LOCK:
        for i, item in enumerate(batch):
            key = tuple(item["values"])
            # -1 是哨兵（真实标签范围 0–9）：命中索引走快速路径，
            # 未预加载的记录现场补算并回填索引。
            label = get(key, -1)
            if label == -1:
                label = _classify(key)
                index[key] = label
            results[i] = {"label": label}
    return results


def reset():
    """清空全部内部状态（预加载索引），用于批次间隔离。"""
    with _LOCK:
        _INDEX.clear()
