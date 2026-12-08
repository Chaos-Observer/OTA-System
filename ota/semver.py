# -*- coding: utf-8 -*-
"""语义版本解析 - 引擎与版本集服务共用，避免两处实现漂移。

支持 1.2.3 / 1.2 / 1 / 1.2.3-rc.1 / 1.2.3+build.5。
预发布版本低于同主版本号的正式版（1.0.0-rc.1 < 1.0.0）。
无法解析的版本退化为 (0, 0, 0, 0)，保证比较不抛异常。
"""

from typing import Tuple

Ver = Tuple[int, int, int, int]


def parse_ver(v: str) -> Ver:
    s = (v or "").strip()
    if "+" in s:                       # 构建元数据不参与比较
        s = s.split("+", 1)[0]
    pre = ""
    if "-" in s:                       # 预发布标记
        s, pre = s.split("-", 1)
    nums = []
    for part in s.split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        nums.append(int(digits) if digits else 0)
    while len(nums) < 3:
        nums.append(0)
    # 第 4 位：正式版 1 > 预发布 0，使 1.0.0-rc.1 < 1.0.0
    return (nums[0], nums[1], nums[2], 0 if pre else 1)


def is_upgrade(target: str, current: str) -> bool:
    """target 是否不低于 current（相等也算升级方向，用于判定是否降级）。"""
    return parse_ver(target) >= parse_ver(current)
