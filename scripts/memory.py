"""本地长期记忆：把会议总结沉淀为可跟踪的行动项/承诺/决定，并主动提示"旧事复活"。

纯本机 JSON + Markdown，不联网、不引入数据库。
设计参考：
- Basic Memory：轻量"观测 + 关系"结构，文件即真相、索引可重建；
- Obsidian Tasks：6 状态机（todo/doing/on_hold/done/cancelled + open）；
- Taskwarrior：urgency 线性加权打分，用于"旧事现在又重要了"的排序。

对外主要函数：
- load_memory() / save_memory()
- extract_from_meeting(md, meeting) -> list[item]   解析一场总结
- ingest_meeting(meeting) -> dict                   抽取并合并进记忆库（幂等）
- ingest_all() -> dict                              对全部会议重建（初始化/修复）
- get_memory_view() -> dict                         给前端：items+people+projects+统计
- update_item(item_id, status/note) -> dict         改状态/备注
- compute_reminders(days, cooldown) -> list         主动回顾提醒
- render_markdown(memory) -> str                    可读视图（写 记忆/记忆库.md）
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from config import DATA, INDEX

MEM_DIR = DATA / "记忆"
MEMORY_JSON = MEM_DIR / "记忆库.json"
MEMORY_MD = MEM_DIR / "记忆库.md"
MEMORY_LOCK = MEM_DIR / ".记忆库.lock"

# 状态机（参考 Obsidian Tasks 的 6 类，另加 open/decided 用于待确认/决定）
STATUS_LABELS = {
    "todo": "待办",
    "doing": "进行中",
    "on_hold": "搁置",
    "done": "已完成",
    "cancelled": "已取消",
    "open": "待确认",
    "decided": "已决定",
}
OPEN_STATUSES = ("todo", "doing", "on_hold", "open")

# 触发词：命中即提示"同类旧事可能又重要了"
TRIGGER_WORDS = [
    "融资", "投资", "投资人", "估值", "股权", "招聘", "招人", "猎头",
    "合作", "签约", "合同", "付款", "回款", "预算", "报价", "采购",
    "供应商", "发布", "上线", "交付", "验收", "立项", "预算", "报销",
    "出差", "会议", "评审", "打样", "样机", "量产", "认证", "专利",
]

PLACEHOLDER_NAMES = {
    "我", "他", "她", "它", "你", "大家", "对方", "他们", "我们", "团队",
    "某人", "某某", "空", "负责人", "未指定", "待定", "n/a", "null",
}
# 非人名：部门/泛指词，不能当负责人或人物档案
NOT_PERSON = PLACEHOLDER_NAMES | {
    "售后", "研发", "设计", "市场", "财务", "采购", "生产", "质量", "销售", "运营",
    "产品", "测试", "法务", "人事", "行政", "供应链", "工程", "硬件", "软件", "结构",
    "项目组", "小组", "部门", "公司", "厂商", "供应商", "客户", "甲方", "乙方",
    "与会相关人员", "相关人员", "有关人员", "双方", "各方", "同事", "领导", "众人",
    "所有人", "各负责人", "项目负责人", "业务方", "合作方", "第三方", "内部", "外部",
    "负责人或空", "负责人或", "或空", "无", "暂无", "待补充", "待定",
}


# ---------------- 基础读写 ----------------

def _now() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _ensure() -> None:
    MEM_DIR.mkdir(parents=True, exist_ok=True)


def _empty() -> dict:
    return {"version": 1, "updated": _now(), "items": [], "people": [], "projects": []}


def load_memory() -> dict:
    if MEMORY_JSON.exists():
        try:
            d = json.loads(MEMORY_JSON.read_text(encoding="utf-8"))
            for k in ("items", "people", "projects"):
                d.setdefault(k, [])
            return d
        except json.JSONDecodeError:
            pass
    return _empty()


def save_memory(mem: dict) -> None:
    _ensure()
    mem["updated"] = _now()
    tmp = MEMORY_JSON.with_suffix(".tmp")
    tmp.write_text(json.dumps(mem, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(MEMORY_JSON)
    try:
        MEMORY_MD.write_text(render_markdown(mem), encoding="utf-8")
    except Exception:
        pass


# ---------------- 解析总结 ----------------

def _sections(md: str) -> dict[str, str]:
    """把 Markdown 按 ## 标题切成 {标题: 正文}。"""
    out: dict[str, str] = {}
    cur = None
    buf: list[str] = []
    for raw in (md or "").splitlines():
        line = raw.rstrip()
        if line.startswith("## "):
            if cur is not None:
                out[cur] = "\n".join(buf).strip()
            cur = line[3:].strip()
            buf = []
        elif cur is not None:
            buf.append(line)
    if cur is not None:
        out[cur] = "\n".join(buf).strip()
    return out


def _list_lines(block: str) -> list[str]:
    """取出 - 开头的列表项（去掉前缀），跳过 (无)/空行。"""
    out = []
    for raw in (block or "").splitlines():
        s = raw.strip()
        if not s.startswith(("- ", "* ")):
            continue
        t = s[2:].strip()
        if not t or t in ("(无)", "（无）"):
            continue
        out.append(t)
    return out


_META_RE = re.compile(r"[（(]([^（）()]*)[）)]\s*$")


def _split_meta(text: str) -> tuple[str, str]:
    """把 '任务（负责人：X，原话：00:01:02）' 拆成 (任务, 括号内元信息)。"""
    m = _META_RE.search(text)
    if m and re.search(r"(负责人|时间|原话|截止)", m.group(1)):
        return text[: m.start()].strip(), m.group(1)
    return text.strip(), ""


def _grab(meta: str, *keys: str) -> str:
    for k in keys:
        m = re.search(k + r"[:：]\s*([^，,；;）)]*)", meta)
        if m:
            v = _clean_name(m.group(1))
            if v:
                return v
    return ""


def _clean_name(name: str) -> str:
    n = (name or "").strip().strip("，,。；;、 ")
    n = re.sub(r"(等人|等)$", "", n).strip()
    if not n or n in NOT_PERSON or len(n) > 20 or len(n) < 2:
        return ""   # 单字多为"陈/王"这类截断，不作人名
    return n


def _triggers_in(text: str) -> list[str]:
    return [w for w in TRIGGER_WORDS if w in (text or "")]


def _item_id(kind: str, meeting_id: str, idx: int) -> str:
    h = hashlib.md5(f"{meeting_id}|{kind}|{idx}".encode("utf-8")).hexdigest()[:8]
    return f"{kind[:1]}_{h}"


def extract_from_meeting(md: str, meeting: dict) -> list[dict]:
    """解析一场会议的总结 Markdown，抽出结构化条目（不含合并）。"""
    secs = _sections(md)
    mid = meeting.get("id", "")
    mtitle = meeting.get("title", "")
    mdate = meeting.get("record_date") or meeting.get("date") or _today()
    # 会议级人物（推断的说话人）
    meeting_people = []
    for s in (meeting.get("speakers_inferred") or []):
        n = _clean_name(s.get("name", "") if isinstance(s, dict) else str(s))
        if n and n not in meeting_people:
            meeting_people.append(n)

    items: list[dict] = []
    seq = 0

    def add(kind: str, text: str, status: str, owner: str = "", due: str = "", ref: str = ""):
        nonlocal seq
        text = (text or "").strip()
        if not text:
            return
        people = []
        if owner:
            people.append(owner)
        for p in meeting_people:
            if p in text and p not in people:
                people.append(p)
        items.append({
            "id": _item_id(kind, mid, seq),
            "type": kind,
            "text": text,
            "owner": owner,
            "due": due,
            "ref": ref,
            "status": status,
            "people": people,
            "project": "",
            "triggers": _triggers_in(text),
            "meeting_id": mid,
            "meeting_title": mtitle,
            "meeting_date": mdate,
            "created": mdate,   # 用会议日期，age 才反映"这件事多久了"
            "updated": _today(),
            "surfaced_at": None,
            "note": "",
        })
        seq += 1

    # 行动项 → todo
    for line in _list_lines(secs.get("行动项", "")):
        task, meta = _split_meta(line)
        add("action", task, "todo",
            owner=_grab(meta, "负责人"), due=_grab(meta, "时间", "截止"), ref=_grab(meta, "原话"))

    # 决定 → decided
    for line in _list_lines(secs.get("决定", "")):
        add("decision", line, "decided")

    # 待确认 → open
    for line in _list_lines(secs.get("待确认", "")):
        add("open_question", line, "open")

    return items


# ---------------- 合并进记忆库 ----------------

def _merge_people(mem: dict, names: list[str], mdate: str) -> None:
    by = {p["name"]: p for p in mem["people"]}
    for n in names:
        if not n:
            continue
        p = by.get(n)
        if not p:
            p = {"name": n, "aliases": [], "meeting_count": 0,
                 "first_seen": mdate, "last_seen": mdate}
            mem["people"].append(p)
            by[n] = p
        p["meeting_count"] = p.get("meeting_count", 0) + 1
        p["last_seen"] = max(p.get("last_seen") or mdate, mdate)


def ingest_meeting(meeting: dict, mem: dict | None = None) -> dict:
    """抽取一场会议并合并（幂等：重复抽取不产生重复项，保留用户改过的状态）。"""
    mem = mem if mem is not None else load_memory()
    spath = DATA / (meeting.get("summary") or "")
    md = spath.read_text(encoding="utf-8") if spath.exists() else ""
    new_items = extract_from_meeting(md, meeting)

    existing = {it["id"]: it for it in mem["items"]}
    added = 0
    for it in new_items:
        old = existing.get(it["id"])
        if old:
            # 内容可能因重总结变化，但保留用户数据（status/note/surfaced_at）
            old["text"] = it["text"]
            old["owner"] = it["owner"]
            old["due"] = it["due"]
            old["ref"] = it["ref"]
            old["people"] = it["people"]
            old["triggers"] = it["triggers"]
            old["updated"] = _today()
        else:
            mem["items"].append(it)
            existing[it["id"]] = it
            added += 1

    # 人物聚合：本场所有 item 的 people + 会议推断说话人
    names = set()
    for it in new_items:
        names.update(it["people"])
    for s in (meeting.get("speakers_inferred") or []):
        n = _clean_name(s.get("name", "") if isinstance(s, dict) else str(s))
        if n:
            names.add(n)
    _merge_people(mem, sorted(names), meeting.get("record_date") or _today())

    save_memory(mem)
    return {"meeting_id": meeting.get("id"), "added": added, "parsed": len(new_items)}


def ingest_all() -> dict:
    """对全部会议重建记忆库（保留用户改过的状态，按 id 幂等）。"""
    mem = load_memory()
    idx = json.loads(INDEX.read_text(encoding="utf-8")) if INDEX.exists() else {"meetings": []}
    total_added = 0
    n = 0
    for m in idx.get("meetings", []):
        r = ingest_meeting(m, mem)
        total_added += r["added"]
        n += 1
    save_memory(mem)
    return {"meetings": n, "added": total_added, "items": len(mem["items"]),
            "people": len(mem["people"])}


# ---------------- 前端视图 ----------------

def get_memory_view() -> dict:
    mem = load_memory()
    # 给每个 item 补状态中文名、会议日期
    items = []
    for it in mem["items"]:
        d = dict(it)
        d["status_label"] = STATUS_LABELS.get(it.get("status"), it.get("status", ""))
        items.append(d)
    items.sort(key=lambda x: (x.get("meeting_date") or "", x.get("ref") or ""), reverse=True)
    # 统计每个人物关联的事项数，供前端排序/展示
    people = []
    for p in mem.get("people", []):
        d = dict(p)
        d["item_count"] = sum(1 for it in items if p.get("name") in (it.get("people") or []))
        d["open_count"] = sum(1 for it in items
                             if p.get("name") in (it.get("people") or [])
                             and it.get("status") in OPEN_STATUSES)
        people.append(d)
    people.sort(key=lambda x: (-(x.get("item_count") or 0), -(x.get("meeting_count") or 0)))

    stats = {
        "total": len(items),
        "open": sum(1 for x in items if x.get("status") in OPEN_STATUSES),
        "todo": sum(1 for x in items if x.get("status") == "todo"),
        "doing": sum(1 for x in items if x.get("status") == "doing"),
        "on_hold": sum(1 for x in items if x.get("status") == "on_hold"),
        "done": sum(1 for x in items if x.get("status") == "done"),
        "people": len(mem.get("people", [])),
    }
    return {"items": items, "people": people,
            "projects": mem.get("projects", []), "stats": stats,
            "updated": mem.get("updated", ""), "labels": STATUS_LABELS}


def update_item(item_id: str, status: str | None = None, note: str | None = None) -> dict:
    mem = load_memory()
    for it in mem["items"]:
        if it.get("id") == item_id:
            if status and status in STATUS_LABELS:
                it["status"] = status
            if note is not None:
                it["note"] = note
            it["updated"] = _today()
            save_memory(mem)
            return {"ok": True, "item": it}
    return {"ok": False, "error": "未找到该条目"}


def remove_meeting(meeting_id: str) -> dict:
    """删除一场会议的全部记忆条目，并重算人物档案（会议数/事项数）。"""
    mem = load_memory()
    before = len(mem["items"])
    mem["items"] = [it for it in mem["items"] if it.get("meeting_id") != meeting_id]
    removed = before - len(mem["items"])

    # 重算人物：以剩余索引会议 + 剩余记忆条目为准
    try:
        idx = json.loads(INDEX.read_text(encoding="utf-8")) if INDEX.exists() else {"meetings": []}
        meetings = idx.get("meetings", [])
    except Exception:
        meetings = []

    stats: dict[str, dict] = {}
    for m in meetings:
        mid = m.get("id")
        mdate = m.get("record_date") or m.get("date") or _today()
        names: set[str] = set()
        for s in (m.get("speakers_inferred") or []):
            n = _clean_name(s.get("name", "") if isinstance(s, dict) else str(s))
            if n:
                names.add(n)
        for it in mem["items"]:
            if it.get("meeting_id") == mid:
                names.update(it.get("people") or [])
        for n in names:
            st = stats.setdefault(n, {"name": n, "aliases": [], "meeting_count": 0,
                                      "first_seen": mdate, "last_seen": mdate})
            st["meeting_count"] += 1
            st["first_seen"] = min(st["first_seen"], mdate)
            st["last_seen"] = max(st["last_seen"], mdate)

    # 保留已有 aliases
    old_people = {p.get("name"): p for p in mem.get("people", [])}
    for n, st in stats.items():
        if n in old_people and old_people[n].get("aliases"):
            st["aliases"] = old_people[n]["aliases"]
    mem["people"] = sorted(stats.values(), key=lambda x: (-x["meeting_count"], x["name"]))

    save_memory(mem)
    return {"ok": True, "removed_items": removed, "people": len(mem["people"])}


# ---------------- 主动提醒：旧事复活 ----------------

def _parse_date(s: str):
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s[: len(fmt) + 2].strip(), fmt)
        except ValueError:
            continue
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d")
    except ValueError:
        return None


def compute_reminders(days: int = 14, cooldown_days: int = 7, top: int = 8) -> list[dict]:
    """找出"最近会议"与"历史未闭环项"的关联，返回值得提醒的旧事。

    打分（参考 Taskwarrior urgency）：
      0.55 * 人物共现 + 0.30 * 触发词命中 + 0.15 * 时间新鲜度
    硬条件：状态为未闭环；不在冷却期；不是最近会议自身产生的条目。
    """
    mem = load_memory()
    idx = json.loads(INDEX.read_text(encoding="utf-8")) if INDEX.exists() else {"meetings": []}
    meetings = idx.get("meetings", [])
    now = datetime.now()
    cutoff = now - timedelta(days=days)

    recent = []
    for m in meetings:
        d = _parse_date(m.get("record_date") or m.get("date") or "")
        if d and d >= cutoff:
            recent.append(m)
    if not recent:
        return []

    recent_ids = {m.get("id") for m in recent}
    recent_people: set[str] = set()
    recent_triggers: set[str] = set()
    for m in recent:
        for s in (m.get("speakers_inferred") or []):
            n = _clean_name(s.get("name", "") if isinstance(s, dict) else str(s))
            if n:
                recent_people.add(n)
        # 从标题 + 总结正文扫触发词（索引里无 summary_content，需读文件）
        sp = DATA / (m.get("summary") or "")
        body = sp.read_text(encoding="utf-8") if sp.exists() else ""
        txt = m.get("title", "") + " " + body
        recent_triggers.update(_triggers_in(txt))
    # 行动项的 owner 也算近期人物
    for it in mem["items"]:
        if it.get("meeting_id") in recent_ids and it.get("owner"):
            recent_people.add(it["owner"])

    results = []
    for it in mem["items"]:
        if it.get("status") not in OPEN_STATUSES:
            continue
        if it.get("meeting_id") in recent_ids:
            continue  # 最近会议自己产生的，不算"旧事"
        # 冷却期
        sa = _parse_date(it.get("surfaced_at") or "")
        if sa and (now - sa).days < cooldown_days:
            continue

        p_hit = sorted(set(it.get("people") or []) & recent_people)
        t_hit = sorted(set(it.get("triggers") or []) & recent_triggers)
        if not p_hit and not t_hit:
            continue

        created = _parse_date(it.get("created") or it.get("meeting_date") or "")
        age_days = (now - created).days if created else 0
        # 新鲜度：越接近 30 天越"该回顾"（太久远降权，太近不算旧事）
        fresh = 1.0 if 7 <= age_days <= 60 else (0.6 if age_days > 60 else 0.3)
        score = 0.60 * min(1.0, len(p_hit) / 2) + 0.25 * (1.0 if t_hit else 0) + 0.15 * fresh
        if score < 0.30:
            continue

        reasons = []
        if p_hit:
            reasons.append("都涉及 " + "、".join(p_hit))
        if t_hit:
            reasons.append("同属 " + "、".join(t_hit))
        results.append({
            "item": it,
            "score": round(score, 2),
            "reasons": reasons,
            "age_days": age_days,
            "status_label": STATUS_LABELS.get(it.get("status"), ""),
        })

    results.sort(key=lambda x: (-x["score"], -x["age_days"]))
    return results[:top]


def mark_surfaced(item_ids: list[str]) -> None:
    """记录提醒已展示，进入冷却期，避免反复打扰。"""
    mem = load_memory()
    ids = set(item_ids)
    changed = False
    for it in mem["items"]:
        if it.get("id") in ids:
            it["surfaced_at"] = _now()
            changed = True
    if changed:
        save_memory(mem)


# ---------------- Markdown 可读视图 ----------------

def render_markdown(mem: dict) -> str:
    lines = ["# 记忆库", "", f"> 自动生成于 {mem.get('updated', '')}，本地存储、不联网。", ""]

    open_items = [x for x in mem.get("items", []) if x.get("status") in OPEN_STATUSES]
    if open_items:
        lines += ["## 未闭环事项", ""]
        by_status: dict[str, list] = {}
        for it in open_items:
            by_status.setdefault(it.get("status", ""), []).append(it)
        for st in ("todo", "doing", "on_hold", "open"):
            group = by_status.get(st, [])
            if not group:
                continue
            lines.append(f"### {STATUS_LABELS.get(st, st)}（{len(group)}）")
            for it in sorted(group, key=lambda x: x.get("meeting_date") or "", reverse=True):
                who = f"｜{it['owner']}" if it.get("owner") else ""
                due = f"｜截止 {it['due']}" if it.get("due") else ""
                lines.append(f"- {it['text']}{who}{due}　（{it.get('meeting_date','')} {it.get('ref','')}）")
            lines.append("")

    people = mem.get("people", [])
    if people:
        lines += ["## 人物", ""]
        for p in sorted(people, key=lambda x: -(x.get("meeting_count") or 0)):
            lines.append(f"- {p['name']}：出现 {p.get('meeting_count', 0)} 场，最近 {p.get('last_seen','')}")
        lines.append("")

    done = [x for x in mem.get("items", []) if x.get("status") in ("done", "cancelled")]
    if done:
        lines += ["## 已完成/取消", ""]
        for it in done[:50]:
            lines.append(f"- [{STATUS_LABELS.get(it['status'], '')}] {it['text']}（{it.get('meeting_date','')}）")
        lines.append("")

    return "\n".join(lines)
