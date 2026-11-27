"""单进程写调度：按接单顺序串行处理赛务写入，同秒记罚合用一次提交。

停表后两台终端可能同时登记同一比赛秒的小罚。本模块把所有写请求排进一个
FIFO 队列，由“先到者担任排水工（leader-drainer）”就地处理：

* 严格按接单（入队）顺序处理；单笔轮到就办，不设等待窗口、不人为拖延；
* 处理到一笔记罚单时，把已经排在一起等候处理的连续同秒记罚一并取出，
  合用一个 ``BEGIN IMMEDIATE`` … ``COMMIT``（一次 SQLite 提交）；
* 队列里夹在记罚之间的进球或其他写入会打断合批，各自分开提交；
* 同批记罚在同一事务里依次落库，每笔在提交前就各自记下自己的罚单号、
  版本和“记到该笔时”的名单，整组提交后分头发回；
* 任一笔写库失败 → 整组回滚，组内每笔都收到同一个失败，调度器继续
  办理后续请求；
* 查询经 ``store.read_lock()`` 与写事务互斥，只能看到整组写入前或
  提交后的完整状态。
"""
from __future__ import annotations

import threading
from collections import deque
from typing import Any, Callable

#: 记罚合批的组名；同组且同键（比赛秒）且相邻的写单才合批。
#: 其余写入 group=None，永不参与合批。
PENALTY_GROUP = "penalty"

#: 单批最多合并的记罚笔数上限，防止极端突发下单个事务过大。
MAX_BATCH = 50


class WriteOp:
    """一条待处理的写请求。

    ``run(store)`` 由调度器在写事务里调用，返回该请求的响应体；
    合批时同组同键的多张写单共享一次事务，各自拿到各自的返回值。
    """

    __slots__ = ("group", "key", "run", "event", "result", "error")

    def __init__(self, group: str | None, key: Any,
                 run: Callable[[Any], Any]) -> None:
        self.group = group
        self.key = key
        self.run = run
        self.event = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None

    def succeed(self, result: Any) -> None:
        self.result = result
        self.event.set()

    def fail(self, error: BaseException) -> None:
        self.error = error
        self.event.set()


class WriteDispatcher:
    """FIFO 写队列 + 就地排水：合批、串行提交、整组回滚。"""

    def __init__(self, store: Any, max_batch: int = MAX_BATCH) -> None:
        self.store = store
        self.max_batch = max_batch
        self._lock = threading.Lock()
        self._queue: deque[WriteOp] = deque()
        self._draining = False

    def pending(self) -> int:
        """仍在队列里等候处理的写单数（主要供自测观察合批）。"""
        with self._lock:
            return len(self._queue)

    def submit(self, op: WriteOp) -> Any:
        """投递写单并等待轮到它办理；批内失败则以异常形式上报。"""
        with self._lock:
            self._queue.append(op)
            if self._draining:
                leader = False
            else:
                # 队列空闲，当前线程就地担任排水工。
                self._draining = True
                leader = True
        if leader:
            self._drain()
        op.event.wait()
        if op.error is not None:
            raise op.error
        return op.result

    # ---- 内部 ----------------------------------------------------------

    def _drain(self) -> None:
        try:
            while True:
                with self._lock:
                    if not self._queue:
                        self._draining = False
                        return
                # 先拿存储锁再组批：组批瞬间队列里“已经排在一起”的同秒
                # 记罚全部并入本批；事务期间新到的单子只能等下一批。
                with self.store.read_lock():
                    with self._lock:
                        if not self._queue:
                            continue
                        first = self._queue.popleft()
                        batch = [first]
                        if first.group is not None:
                            while (len(batch) < self.max_batch
                                   and self._queue
                                   and self._queue[0].group == first.group
                                   and self._queue[0].key == first.key):
                                batch.append(self._queue.popleft())
                    self._run_batch(batch)
        except BaseException as exc:  # 兜底：绝不让队列里的单子挂死
            with self._lock:
                self._draining = False
                leftover = list(self._queue)
                self._queue.clear()
            for op in leftover:
                op.fail(exc)

    def _run_batch(self, batch: list[WriteOp]) -> None:
        """整批一个事务：全部成功才提交；任一失败整组回滚、每笔报失败。"""
        try:
            with self.store.write_lock():  # BEGIN IMMEDIATE … COMMIT（一次）
                results = [op.run(self.store) for op in batch]
        except Exception as exc:
            for op in batch:
                op.fail(exc)
            return
        for op, result in zip(batch, results):
            op.succeed(result)
