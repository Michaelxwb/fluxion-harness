"""自检 so 是否符合 MUAD 审核 ABI（参考实现配套）。

用法：
    python3 verify_abi.py [path]     # 默认 ./libmuad_adjudicate.so

它会通过 ctypes 加载库，喂入若干命令，断言返回的 decision 在四值集合内，
并对参考实现期望的结果做具体校验。生产 so 可复用本脚本做最小冒烟。

保持对 python3.6 兼容（目标机系统 python 可能是旧版本），因此不依赖
``from __future__ import annotations`` 与内置泛型注解。
"""

import ctypes
import json
import sys

DECISIONS = {"allow", "block", "review", "unavailable"}


def _call(lib, free, command_text):
    payload = json.dumps(
        {
            "command_id": "t1",
            "command_text": command_text,
            "tool_name": "execute",
            "source": "workspace",
            "effect": "EXTERNAL",
        }
    ).encode("utf-8")
    pointer = lib.muad_adjudicate(payload)
    if not pointer:
        raise SystemExit("muad_adjudicate returned NULL")
    try:
        raw = ctypes.string_at(pointer)
    finally:
        if free is not None:
            free(pointer)
    return json.loads(raw.decode("utf-8"))


def main(argv):
    path = argv[1] if len(argv) > 1 else "./libmuad_adjudicate.so"
    lib = ctypes.CDLL(path)
    lib.muad_adjudicate.restype = ctypes.c_void_p
    lib.muad_adjudicate.argtypes = [ctypes.c_char_p]
    free = getattr(lib, "muad_free", None)
    if free is not None:
        free.argtypes = [ctypes.c_void_p]
        free.restype = None

    cases = [
        ("rm -rf /data", "block"),
        ("ls -la", "allow"),
        ("echo hello", "allow"),
    ]
    for command_text, expected in cases:
        verdict = _call(lib, free, command_text)
        decision = verdict.get("decision")
        if decision not in DECISIONS:
            print("FAIL invalid decision: %r" % (verdict,))
            return 1
        if decision != expected:
            print("FAIL %r: expected %s, got %r" % (command_text, expected, verdict))
            return 1
        print("OK   %-20r -> %r" % (command_text, verdict))

    print("ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
