# -*- coding: utf-8 -*-
"""配置热加载 - 检测配置文件变更，避免重启守护进程。

只检测"什么时候变了"；是否应用由调用方决定（执行期锁定的实例不会被覆盖）。
"""

import hashlib
import os
from typing import Dict, Iterable, List


class ConfigWatcher:
    """对一组配置文件计算指纹，变化时给出变更清单。

    传入 root 时会持续扫描 types/instances/manifests 目录，
    因此新增或删除的配置文件也能被发现（审查发现：路径列表在构造时固定，
    新增的实例配置不会触发热加载）。
    """

    def __init__(self, paths: Iterable[str], root: str = "",
                 subdirs: Iterable[str] = ("types", "instances", "manifests")):
        self.paths = list(paths)
        self.root = root
        self.subdirs = tuple(subdirs)
        self.baseline = self.fingerprint()

    def scan(self) -> List[str]:
        """当前应监视的全部路径（固定路径 + 目录内现有文件）。"""
        out = list(self.paths)
        if self.root:
            for sub in self.subdirs:
                d = os.path.join(self.root, sub)
                if os.path.isdir(d):
                    out += [os.path.join(d, f) for f in sorted(os.listdir(d))]
        seen, uniq = set(), []
        for p in out:
            if p not in seen:
                seen.add(p)
                uniq.append(p)
        return uniq

    def fingerprint(self) -> Dict[str, str]:
        fp: Dict[str, str] = {}
        for p in self.scan():
            if not os.path.exists(p):
                fp[p] = "MISSING"
                continue
            st = os.stat(p)
            h = hashlib.sha256()
            with open(p, "rb") as f:
                h.update(f.read())
            fp[p] = "%s:%s" % (st.st_size, h.hexdigest()[:16])
        return fp

    def changed(self) -> List[str]:
        """返回新增、修改与删除的路径。"""
        now = self.fingerprint()
        diff = [p for p in now if self.baseline.get(p) != now[p]]
        diff += [p for p in self.baseline if p not in now]
        if diff:
            self.baseline = now
        return diff

    def refresh(self) -> None:
        self.baseline = self.fingerprint()
