"""
P6 上下文经纪人（Context Broker，对应指南 §16）。

在确定性上下文地板（floor）之上，用强模型做“只增不减”的上下文策展：
从候选清单（candidate menu）里挑选应额外注入的重上下文条目、给出优先级与
一句聚焦提示（focus_note）。

铁律（§16.4）：
- final_include = floor ∪ required ∪ broker.add_ids —— 经纪人只能增，不能删地板/必带项。
- 丢弃幻觉 id（不在候选清单里的 id 一律忽略）。
- 任何异常/预算不足/非法输出，都降级为“只用 floor”，绝不阻断主流程。

本模块不做任何 LLM 直连；由编排器传入 ask_json 回调（与 Reviewer 同一通道），
完全确定的部分（菜单组装/合并/渲染）在此，非确定的模型调用交回编排器。
"""
from __future__ import annotations


def _log(logger, ev, **kw):
    if logger:
        try:
            logger(ev, **kw)
        except Exception:
            pass


def render_menu(menu) -> str:
    """把候选清单渲染成给经纪人看的紧凑列表（只给 id/种类/标题，不塞正文，省 token）。"""
    lines = []
    for m in menu or []:
        tag = "[地板]" if m.get("floor") else ("[必带]" if m.get("required") else "[可选]")
        title = str(m.get("title", "")).replace("\n", " ")[:120]
        size = m.get("size")
        sz = f" ~{size}B" if size else ""
        lines.append(f"- {m.get('id')} {tag} {m.get('kind','')}: {title}{sz}")
    return "\n".join(lines) if lines else "(无候选)"


def broker_messages(task, stage, failure_kind, menu, floor_ids, required_ids) -> list:
    sys = (
        "[ROLE: CONTEXT BROKER / 上下文经纪人] 你在“确定性地板”之上做只增不减的上下文策展。"
        "你不能删除任何地板/必带条目；只能从【可选】候选里挑出对完成本任务最关键的少量条目，"
        "并给出一句聚焦提示。宁缺毋滥：多塞无关上下文会稀释注意力、增加成本。"
    )
    picky = [m["id"] for m in menu if not m.get("floor") and not m.get("required")]
    detail = str(getattr(task, "detail", "") or "")[:600]
    user = f"""当前任务 {getattr(task,'id','')}：{getattr(task,'title','')}
详情：{detail}
目标文件：{getattr(task,'files',[])}
阶段：{stage}    最近失败类型：{failure_kind or '(无)'}

已确定注入的地板/必带条目（你无法删除，仅供参考）：
{', '.join(list(floor_ids)+list(required_ids)) or '(无)'}

可供你额外加入的候选清单：
{render_menu(menu)}

请**仅输出一个** ```json 块：
```json
{{"add_ids": ["从上面【可选】候选里挑选的 id，可为空数组"],
  "priority_ids": ["其中最该优先阅读的 id 子集"],
  "focus_note": "给 Coder 的一句话聚焦提示（≤80字，指出根因方向或必须对齐的接口/契约）",
  "confidence": 0.0}}
```
只能挑选这些可选 id：{picky or '(无可选)'}。不要发明不存在的 id。"""
    return [{"role": "system", "content": sys}, {"role": "user", "content": user}]


def curate(ask_json, model, *, task, stage, failure_kind, menu,
           floor_ids, required_ids, logger=None):
    """调用经纪人做上下文策展。返回 dict 或 None（None=降级为只用 floor）。

    ask_json 签名与编排器的 _ask_json 一致：(msgs, model, key=, what=, reformat_retries=)。
    """
    valid = {m["id"] for m in (menu or [])}
    optional = {m["id"] for m in (menu or []) if not m.get("floor") and not m.get("required")}
    if not optional:
        return None  # 没有可加的重上下文，不必浪费一次调用
    msgs = broker_messages(task, stage, failure_kind, menu, floor_ids, required_ids)
    try:
        verdict, _ = ask_json(msgs, model, key="add_ids",
                              what=f"broker:{getattr(task,'id','')}:{stage}",
                              reformat_retries=1)
    except Exception as e:
        _log(logger, "broker_error", task=getattr(task, "id", ""), error=repr(e)[:200])
        return None
    if not isinstance(verdict, dict):
        return None
    raw_add = verdict.get("add_ids") or []
    if not isinstance(raw_add, list):
        raw_add = []
    picked = [i for i in raw_add if i in optional]
    dropped = [i for i in raw_add if i not in valid]
    raw_prio = verdict.get("priority_ids") or []
    prio = [i for i in raw_prio if i in valid] if isinstance(raw_prio, list) else []
    focus = str(verdict.get("focus_note") or "").strip().replace("\n", " ")[:400]
    conf = verdict.get("confidence")
    _log(logger, "broker_curated", task=getattr(task, "id", ""), stage=stage,
         added=len(picked), dropped=len(dropped), focus=bool(focus))
    return {"add_ids": picked, "priority_ids": prio, "focus_note": focus,
            "confidence": conf, "dropped": dropped}


def final_include(menu, floor_ids, required_ids, broker_result):
    """§16.4：final_include = floor ∪ required ∪ broker.add_ids（保序、去重、丢幻觉）。"""
    keep = set(floor_ids or []) | set(required_ids or [])
    if broker_result:
        keep |= set(broker_result.get("add_ids") or [])
    return [m for m in (menu or []) if m.get("id") in keep]


def render_focus_block(broker_result, extra_items) -> str:
    """把经纪人的聚焦提示 + 额外重上下文渲染成一段可插入 coder 消息的文本。空则返回 ''。"""
    if not broker_result and not extra_items:
        return ""
    parts = []
    note = (broker_result or {}).get("focus_note") if broker_result else ""
    prio = (broker_result or {}).get("priority_ids") if broker_result else []
    if note:
        head = "[上下文经纪人 · 聚焦提示]\n" + note
        if prio:
            head += "\n优先阅读：" + ", ".join(prio)
        parts.append(head)
    for m in extra_items or []:
        body = m.get("body") or ""
        if body:
            parts.append(f"[经纪人补充上下文 · {m.get('id')}]\n{body}")
    return "\n\n".join(parts)
