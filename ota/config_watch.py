# -*- coding: utf-8 -*-
"""配置热加载 - 检测配置文件变更，避免重启守护进程。

只检测"什么时候变了"；是否应用由调用方决定（执行期锁定的实例不会被覆盖）。
"""

import hashlib
import os
from typing import Dict, Iterable, List


class ConfigWatcher:
    """对一组配置文件计算指纹，变化时给出变更清单。"""

    def __init__(self, paths: Iterable[str]):
        self.paths = list(paths)
        self.baseline = self.fingerprint()

    def fingerprint(self) -> Dict[str, str]:
        fp: Dict[str, str] = {}
        for p in self.paths:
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
        now = self.fingerprint()
        diff = [p for p in now if self.baseline.get(p) != now[p]]
        if diff:
            self.baseline = now
        return diff

    def refresh(self) -> None:
        self.baseline = self.fingerprint()
