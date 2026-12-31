"""模块级别名机制：让快照测试 patch 的名字在拆分后的模块间共享绑定。

app.main 重构后进程级状态迁移到 app.runtime；monitor 拆分出 health_probes /
target_scans_notes 等 mixin 后，测试仍 patch monitor.DouyinClient 等名字，
而 mixin 内解析的是各自模块全局。

实现要点（两种查找路径都要覆盖）：
- 属性查找（main.cfg、monkeypatch.setattr(main, "cfg", x)）：走模块属性协议，
  由 _AliasModule.__getattr__/__setattr__ 转发到目标模块。
- 函数体内全局名查找（mixin 函数里的 DouyinClient(...)）：走函数 __globals__
  的纯 dict lookup，不经过属性协议——因此转发名字在模块 __dict__ 里放一个
  _ForwardRef 动态代理，调用/取属性时实时解析目标模块的当前值。

make_alias_module 给模块换 _AliasModule __class__（属性协议转发），并把
targets 中的名字替换为 _ForwardRef（dict 转发）。module 对象本身不变，
已定义函数的 __globals__（即 module.__dict__）立即看到代理。"""
from __future__ import annotations

from types import ModuleType
from typing import Any


class _ForwardRef:
    """模块 __dict__ 里的动态引用：每次访问实时解析目标模块的当前值。"""

    __slots__ = ("_target", "_name")

    def __init__(self, target: ModuleType, name: str):
        object.__setattr__(self, "_target", target)
        object.__setattr__(self, "_name", name)

    def _resolved(self) -> Any:
        return getattr(self._target, self._name)

    def __getattr__(self, item):
        if item in ("_target", "_name"):
            return object.__getattribute__(self, item)
        return getattr(self._resolved(), item)

    def __call__(self, *args, **kwargs):
        return self._resolved()(*args, **kwargs)

    def __eq__(self, other):
        return self._resolved() == other

    def __instancecheck__(self, instance):
        resolved = self._resolved()
        if isinstance(resolved, type):
            return isinstance(instance, resolved)
        return isinstance(instance, type(resolved))

    def __subclasscheck__(self, subclass):
        resolved = self._resolved()
        if isinstance(resolved, type):
            return issubclass(subclass, resolved)
        return issubclass(subclass, type(resolved))

    def __iter__(self):
        return iter(self._resolved())

    def __getitem__(self, key):
        return self._resolved()[key]

    def __repr__(self):
        return f"<ForwardRef {self._name}={self._resolved()!r}>"


class _AliasModule(ModuleType):
    """把 _ALIAS_TARGETS 中的名字转发到目标模块的模块子类（属性协议）。"""

    _ALIAS_TARGETS: dict[str, ModuleType] = {}

    def __getattr__(self, name):
        target = self._ALIAS_TARGETS.get(name)
        if target is not None:
            return getattr(target, name)
        raise AttributeError(name)

    def __setattr__(self, name, value):
        target = self._ALIAS_TARGETS.get(name)
        if target is not None:
            setattr(target, name, value)
        else:
            super().__setattr__(name, value)

    def __delattr__(self, name):
        target = self._ALIAS_TARGETS.get(name)
        if target is not None:
            delattr(target, name)
        else:
            super().__delattr__(name)


def make_alias_module(module: ModuleType, targets: dict[str, ModuleType]) -> None:
    """给 module 换上别名 __class__，并把 targets 名字替换为动态代理。

    targets: {本模块名字: 转发目标模块}。module 对象不变（函数 __globals__
    即其 __dict__），转发名字在 __dict__ 中变为 _ForwardRef，属性协议与
    dict 查找两条路径都实时解析目标模块当前值。"""
    cls = type("AliasModule", (_AliasModule,), {"_ALIAS_TARGETS": dict(targets)})
    module.__class__ = cls
    for name, target in targets.items():
        module.__dict__[name] = _ForwardRef(target, name)
