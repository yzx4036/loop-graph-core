"""节点共享运行时：线程根、应用目录、时钟与交互适配器。

`Runtime` 是节点拿到的唯一宿主接口；业务需要的其他依赖（如 RNG、LLM）
由下游用 `functools.partial` / 闭包另行注入，不塞进本 dataclass。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .clock import Clock
from .interaction import Interaction
from .store import DEFAULT_APP_DIR


@dataclass(frozen=True)
class Runtime:
    """节点共享依赖（不可变）：`home` 线程根、`clock` 确定性时间、`interaction` 宿主隔离。

    `app_dir` 必须与线程创建时使用的一致（缺省 `.loop-graph-core`）：gate 节点
    据此找到自己的线程目录。
    """

    home: Path
    clock: Clock
    interaction: Interaction
    app_dir: str = DEFAULT_APP_DIR
