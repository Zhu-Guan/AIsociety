"""API 连通性探针：对每个角色实际发一次最小 chat 请求，报告能否通。

不打印任何 Key 内容，只报告长度/尾号与错误摘要。
"""
import asyncio
import os
import sys
import time

sys.path.insert(0, "backend")
from app.config import CAMPS
from app.db import Character, SessionLocal, init_db


def resolve(c: Character):
    camp = CAMPS.get(c.camp, {})
    base = (c.api_base_url or "").strip() or camp.get("base_url", "")
    own_key = (c.api_key or "").strip()
    env_name = camp.get("key_env", "") or ""
    key = own_key or os.environ.get(env_name, "")
    model = (c.model or "").strip() or camp.get("model", "")
    src = "角色配置" if own_key else (f"环境变量 {env_name}" if key else "无")
    return base, key, model, src


async def probe(c: Character):
    from openai import AsyncOpenAI

    base, key, model, src = resolve(c)
    out = {"name": c.name, "model": model, "base": base, "src": src, "ok": False,
           "detail": "", "ms": 0}
    if not key:
        out["detail"] = "缺少 API Key（角色里没填，对应环境变量也为空）→ 会静默降级成 Mock"
        return out
    # SDK 会自己拼 /chat/completions，base 已带后缀就会拼成两遍
    if base.rstrip("/").endswith("/chat/completions"):
        out["detail"] = "base_url 已含 /chat/completions，SDK 会再拼一次 → 路径重复，建议删掉后缀只留 /v3"
        out["base_warn"] = True
    t0 = time.time()
    try:
        cli = AsyncOpenAI(base_url=base, api_key=key, timeout=45, max_retries=0)
        r = await cli.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Reply with the single word: OK"}],
        )
        txt = (r.choices[0].message.content or "").strip().replace("\n", " ")[:60]
        out["ok"] = True
        out["detail"] = f"返回：{txt!r}"
    except Exception as ex:  # noqa: BLE001
        status = getattr(ex, "status_code", None)
        body = getattr(ex, "message", None) or str(ex)
        out["detail"] = f"[{status or type(ex).__name__}] {str(body)[:260]}"
    finally:
        out["ms"] = int((time.time() - t0) * 1000)
    return out


async def main():
    init_db()
    s = SessionLocal()
    chars = s.query(Character).order_by(Character.id).all()
    res = await asyncio.gather(*[probe(c) for c in chars])
    for r in res:
        print("=" * 74)
        print(f"{'✅ 通' if r['ok'] else '❌ 不通'}  {r['name']}  ({r['ms']} ms)")
        print(f"   model : {r['model']}")
        print(f"   base  : {r['base']}")
        print(f"   key   : {r['src']}")
        print(f"   result: {r['detail']}")
    ok = sum(1 for r in res if r["ok"])
    print("=" * 74)
    print(f"可用 {ok}/{len(res)}")
    return 0 if ok == len(res) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
