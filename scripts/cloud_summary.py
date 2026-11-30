"""云端改写式总结 + 说话人推断（ siliconflow，OpenAI 兼容接口）。

只把「转写后的文字」发去做总结；音频仍全程本机。
API Key 来自本机设置文件，不写日志、不写入总结文件。
失败时回退到本地规则摘要，不影响主流程。

v1.1：分段 Map-Reduce。长会议先按约 2500 字切块逐段提取详细要点，
再汇总成 2000-4000 字纪要，避免 7B 小模型「抓头丢尾」。
"""
from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.request

from config import DATA, INDEX
from settings import load_settings

CHUNK_SIZE = 2500          # 每块目标字数（逐段提取）

# ---------- 阶段一：逐段提取详细要点 ----------
MAP_SYSTEM = """你是一名会议速记员。你会收到一段会议逐字稿的片段（第 i/N 段，每行 [时间] 内容）。
请把这一段里讨论的所有事项**详尽**提取出来，供后续汇总成完整纪要。

要求：
1. 忠实原文：只写这段里确实出现的内容，不补充、不猜测、不编造人名或数字。
2. 每条要点必须是一个**完整的书面句子**，采用「要点小标题：完整论述」格式，例如
   "供应商选择失误：当前方案由甲公司主导，实际用的是乙公司的旧平台，甲公司做手机成熟但不专业"。
   **禁止**只写"增加一轮验证""王工负责模块""定V3版"这种碎片关键词。
   **严禁同义反复**：小标题和论述不能说同一句话，反例"增加验证：需增加验证"；论述必须补充新信息（原因/对象/数值/影响）。
3. 详尽：把这段里所有实质信息都提取成要点（通常 5-12 条），每条要能独立看懂。
4. 口语转书面：删掉语气词、重复、闲聊，但保留所有数字、产品名、公司名、对比对象。
5. 数字必须带含义，例如"增加500到1000台小批量样机"，禁止只写"500到1000台"。
6. 人名只写原文明确出现的称呼（如"王总""陈工"），**禁止**把"我/他/张三/李四"等代词或虚构人名当说话人。
7. 保留时间：行动项、决定、关键数字尽量带上原文里出现的时间戳（如 00:12:30）。
8. **纠正语音识别错字**：逐字稿是自动转写，可能有谐音错字或不通顺的短语。若结合上下文能确定正确写法（例如"库赛"确指某公司则统一为正确公司名、"30万漂亮"实为某句口语的误识别），请写成通顺正确的表述；**无法确定的保留原词，不要硬猜**。纠正后的内容仍须忠实原意。
9. **段内去重**：同一段里重复说的同一件事只保留一条，选表述最完整的一条。
10. 主题归类：topic 要能概括本段核心议题；若本段跨多个议题，取最重要的一个，其余议题在 points 里用「小标题：」区分清楚。

严格只输出以下 JSON（不要 markdown 代码块、不要任何解释、全程中文含字段值）：
{
  "topic": "这一段最主要的议题名（10 字以内）",
  "points": ["要点1", "要点2"],
  "decisions": ["本段明确拍板的事项"],
  "actions": [{"task": "任务", "owner": "负责人或空", "due": "时间或空", "ref": "原话时间"}],
  "numbers": ["关键数字及其含义"],
  "open_questions": ["尚未确定需后续确认的问题"],
  "speakers": [{"name": "人名", "hint": "依据，如：文中出现『某人说』"}]
}
没有内容的字段给空数组 []，不要为了填满而编造。"""

MAP_PROMPT = """【第 {i} 段 / 共 {n} 段】会议逐字稿片段：
{transcript}

请按上述要求详尽提取本段的所有要点，输出 JSON。"""

# ---------- 阶段二：汇总成完整纪要 ----------
REDUCE_SYSTEM = """你是一名资深会议纪要撰写人。把收到的「分段要点」（JSON 数组，每段标了第 i/N 段）
整合成一份可以直接发给同事的中文会议纪要。

【最重要的 6 条铁律】
1. summary 按「背景→核心分歧→结论→影响」写成一段连贯叙述（200-350 字）。**禁止**写成"会议决定A、决定B、决定C"的清单，禁止简单罗列各主题结论。
2. 每条要点写成「小标题：论述」格式，**小标题和论述不能说同一句话**。反例："增加一轮验证：需增加一轮验证"（同义反复，严禁）。正例："验证不足：现有流程只做一轮验证，验不出问题，决定增加一轮"。
3. **跨段去重**：同一件事在多段重复出现只写一次，取信息最全的表述。"增加500到1000台样机"与"增加500到1000台小批量样机进行验证"是同一件事，合并。
4. 主题归类：一个主题只讲一类事，主题名要具体（"方案选型与供应商"而非"方案讨论"）。同类合并，不要把电池发热塞进"传输"。
5. 忠实：只写材料里确实出现的信息，不编造；纠正明显的语音识别错字（如"库赛"→正确的公司名），无法确定的保留原词。数字要带语境。
6. **篇幅硬约束：全文 2000-4000 字，最多 8 个主题，每个主题最多 6 条要点**。相近主题必须合并（如"FMRDS"与"来电提醒"合并为"公版功能：FMRDS与来电提醒"），单个要点不超过 60 字。宁可合并精简，也不要拆成一堆小主题。信息密度优先，不写"讨论了某某问题"这种空话。

【输出 JSON】不要 markdown 代码块、不要解释，全程中文，照抄字段名。注意：下面示例里"如："后面的文字只是说明，**不要照抄到输出里**，没有就填空字符串""。
{
  "title": "会议标题（15 字内）",
  "recording_info": {
    "duration": "照抄下方提供的会议时长秒数换算结果，禁止自行推断",
    "participants": "人数，材料没提填''",
    "type": "内容类型，材料没提填''"
  },
  "summary": "按背景→分歧→结论→影响写的连贯叙述",
  "highlights": [
    {"topic": "主题名", "points": ["小标题：完整论述", "小标题：完整论述"], "conclusion": "本主题的结论，没有填''"}
  ],
  "decisions": ["正式拍板的事项"],
  "actions": [{"task": "具体任务", "owner": "负责人或''", "due": "时间或''", "ref": "原话时间戳"}],
  "numbers": ["数字及含义，如：样机数量500到1000台"],
  "open_questions": ["待确认问题"],
  "speakers": [{"name": "原文明确称呼", "hint": "依据"}]
}
没有内容的字段填空数组 []。speakers 只填原文出现明确称呼的人，禁止把"你/我/他"当人名。
每个主题的 conclusion 不要和 decisions 重复；actions 的 task 不能为空；owner/due/ref 找不到填""。"""

REDUCE_PROMPT = """会议名称：{title}
会议时长（秒）：{duration}
分段要点提取结果（共 {n} 段）：
{material}

重要：「会议时长（秒）」是本机从音频文件精确检测到的真实时长，必须换算后原样填入
recording_info.duration（例如 6877 秒 = 约 1 小时 55 分钟）。禁止根据逐字稿内容自行推断时长，
禁止写死"约 1 小时 17 分钟"等与提供数值不符的结果。

请按上述要求整合成信息完整、无重复、可直接发给同事阅读的会议纪要 JSON（篇幅以信息密度为准）。"""


def _chat(messages: list[dict], cfg: dict, max_tokens: int = 2000, retries: int = 3) -> str:
    """调用 OpenAI 兼容接口；对限流/网络抖动做指数退避重试。"""
    base = (cfg.get("cloud_base") or "https://api.siliconflow.cn/v1").rstrip("/")
    key = cfg.get("cloud_api_key") or ""
    if not key:
        raise RuntimeError("未配置 API Key")
    body = json.dumps({
        "model": cfg.get("cloud_model") or "deepseek-chat",
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.3,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        base + "/chat/completions", data=body,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                data = json.load(r)
            return data["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException):
            # 覆盖连接被重置 / 远端提前断开（RemoteDisconnected 等）
            if attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
                continue
            raise
    raise RuntimeError("云端请求失败")


def _extract_json(text: str) -> dict:
    text = text.strip()
    # 部分模型（推理型）会先输出 <think>...</think>，剥离后再取 JSON
    if "<think>" in text:
        text = text.split("</think>", 1)[-1]
    if text.startswith("```"):
        text = text.split("```", 2)[1]
        if text.lstrip().startswith("json"):
            text = text.lstrip()[4:]
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    return json.loads(text)


def _repair_truncated_json(text: str) -> dict | None:
    """保守修复：模型输出被 max_tokens 截断时，截到最后一个完整数组元素并补全括号。"""
    if not text.rstrip().endswith(("}", "]", '"')):
        # 找最后一个完整元素的结束位置：以 "}," 或 "]" 为界
        for marker in ("},", '"}', "],"):
            pos = text.rfind(marker)
            if pos > 0:
                candidate = text[:pos + 1]
                # 依次补数组/对象括号
                for closing in ("}", "]"):
                    opens = candidate.count("{") - candidate.count("}")
                    if opens > 0:
                        candidate += "}" * opens
                try:
                    obj = json.loads(candidate)
                    return obj if isinstance(obj, dict) else None
                except json.JSONDecodeError:
                    continue
    return None


def _chat_json(messages: list[dict], cfg: dict, max_tokens: int) -> dict:
    """调用模型并解析 JSON；解析失败重试 2 次，末次尝试修复截断的 JSON。"""
    last = ""
    last_raw = ""
    for attempt in range(3):
        try:
            raw = _chat(messages, cfg, max_tokens=max_tokens)
            last_raw = raw
            return _extract_json(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            last = str(exc)
            # 末次：尝试修复被截断的 JSON（长纪要常见）
            if attempt == 2:
                fixed = _repair_truncated_json(last_raw)
                if fixed:
                    return fixed
            if attempt < 2:
                messages = messages + [{"role": "user", "content":
                    "上一次输出无法解析为 JSON（可能被截断）。请严格只输出一个合法 JSON 对象，"
                    "减少每条要点的字数，不要任何解释、不要代码块。"}]
        except Exception:
            raise
    raise RuntimeError(f"模型连续 3 次未输出合法 JSON（{last[:80]}）")


def _fmt(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def _split_chunks(segments: list[dict], size: int = CHUNK_SIZE) -> list[list[dict]]:
    """按时间顺序切块，不切断单个段落；单段超长则自成一块。"""
    chunks: list[list[dict]] = []
    cur: list[dict] = []
    total = 0
    for s in segments:
        text = str(s.get("text", ""))
        if cur and total + len(text) > size:
            chunks.append(cur)
            cur, total = [], 0
        cur.append(s)
        total += len(text)
    if cur:
        chunks.append(cur)
    return chunks


def _list(x) -> list:
    return x if isinstance(x, list) else []


def summarize_remote(segments: list[dict], title: str = "", duration: float = 0,
                     progress=None) -> dict:
    """segments: [{start,end,text}]。返回结构化纪要（2000-4000 字规模）。

    progress: 可选回调 fn(done, total, message)，用于前端显示分段进度。
    """
    cfg = load_settings()
    if not segments:
        raise RuntimeError("没有可总结的内容")
    chunks = _split_chunks(segments)
    steps = len(chunks) + 1
    report = progress or (lambda *_: None)

    # 阶段一：逐段提取
    maps: list[dict] = []
    for i, chunk in enumerate(chunks):
        report(i, steps, f"分段提取 {i + 1}/{len(chunks)}…")
        transcript = "\n".join(
            f"[{_fmt(s.get('start', 0))}] {s.get('text', '')}" for s in chunk
        )
        obj = _chat_json([
            {"role": "system", "content": MAP_SYSTEM},
            {"role": "user", "content": MAP_PROMPT.format(
                i=i + 1, n=len(chunks), transcript=transcript)},
        ], cfg, max_tokens=1800)
        for k in ("points", "decisions", "actions", "numbers", "open_questions", "speakers"):
            obj[k] = _list(obj.get(k))
        obj["topic"] = str(obj.get("topic") or f"片段{i + 1}")
        maps.append(obj)

    # 阶段二：汇总
    report(len(chunks), steps, "汇总生成完整纪要…")
    material = json.dumps([
        {
            "segment": f"第{i + 1}/{len(maps)}段",
            "topic": o["topic"],
            "points": o["points"],
            "decisions": o["decisions"],
            "actions": o["actions"],
            "numbers": o["numbers"],
            "open_questions": o["open_questions"],
            "speakers": o["speakers"],
        } for i, o in enumerate(maps)
    ], ensure_ascii=False)
    obj = _chat_json([
        {"role": "system", "content": REDUCE_SYSTEM},
        {"role": "user", "content": REDUCE_PROMPT.format(
            title=title or "会议", duration=int(duration or 0),
            n=len(chunks), material=material)},
    ], cfg, max_tokens=10000)  # DeepSeek 官方输出较长，6000 会截断 JSON

    for k in ("summary", "title"):
        obj.setdefault(k, "")
    for k in ("highlights", "decisions", "actions", "numbers", "open_questions", "speakers"):
        obj[k] = _list(obj.get(k))

    # 录音信息：时长以本机音频检测值为准，**强制覆盖**模型输出。
    # 模型从文本推断时长不可靠（7B 模型常写死"约 1 小时 17 分钟"），
    # 本机 duration 来自 ffprobe/解码器，是权威值。
    info = obj.get("recording_info")
    info = info if isinstance(info, dict) else {}
    if duration:
        d = int(duration)
        h, m, s = d // 3600, d % 3600 // 60, d % 60
        info["duration"] = (
            f"{h} 小时 {m} 分 {s} 秒（{_fmt(d)}）" if h
            else f"{m} 分 {s} 秒（{_fmt(d)}）"
        )
    else:
        info["duration"] = ""
    info.setdefault("participants", "")
    info.setdefault("type", "")
    obj["recording_info"] = info
    _sanitize(obj)
    report(steps, steps, "云端总结完成")
    return obj


PLACEHOLDER_NAMES = {"我", "他", "她", "它", "你", "张三", "李四", "王五", "某人", "某某", "空", "负责人", "大家", "对方", "他们", "我们", "老头", "某某人", " unidentified"}
# hint 只写「文中出现『我/你/他』」这类代词依据的，视为误判，不保留
PRONOUN_HINTS = {"我", "你", "他", "她", "它", "我们", "你们", "他们"}
PLACEHOLDER_VALUES = {"", "空", "负责人", "未指定", "时间或空", "无", "n/a", "null", "暂无", "待定", "某人", "某某", "团队", "大家"}


def _sanitize(obj: dict) -> None:
    """清洗小模型常见的占位符/编造，避免脏数据进入纪要。"""
    # 说话人：去掉代词/虚构人名
    sp = obj.get("speakers") or []
    cleaned = []
    for s in sp:
        if not isinstance(s, dict):
            continue
        name = str(s.get("name") or "").strip()
        hint = str(s.get("hint") or "")
        if not name or name in PLACEHOLDER_NAMES:
            continue
        # hint 里「文中出现『X』」的 X 若是纯代词，说明依据不成立
        m = re.search(r"[『「]([^』」]+)[』」]", hint)
        if m and m.group(1).strip() in PRONOUN_HINTS:
            continue
        cleaned.append(s)
    obj["speakers"] = cleaned
    # 行动项：清理 owner/due 占位符
    for a in obj.get("actions") or []:
        if isinstance(a, dict):
            for k in ("owner", "due"):
                if str(a.get(k) or "").strip() in PLACEHOLDER_VALUES:
                    a[k] = ""
    # 决定：同样清理
    for d in obj.get("decisions") or []:
        if isinstance(d, dict):
            for k in ("owner", "due"):
                if str(d.get(k) or "").strip() in PLACEHOLDER_VALUES:
                    d[k] = ""


def _action_text(x) -> str:
    if not isinstance(x, dict):
        return str(x)
    task = (x.get("task") or x.get("text") or x.get("action")
            or x.get("事项") or x.get("任务") or x.get("待办") or "")
    who = x.get("owner") or x.get("responsible") or x.get("who") or x.get("负责人") or ""
    due = x.get("due") or x.get("due_date") or x.get("时间") or x.get("截止") or ""
    ref = x.get("ref") or x.get("timestamp") or x.get("时间戳") or ""
    bits = [str(task)] if task else ["(未写明具体任务)"]
    meta = []
    if who:
        meta.append(f"负责人：{who}")
    if due:
        meta.append(f"时间：{due}")
    if ref:
        meta.append(f"原话：{ref}")
    if meta:
        bits.append("（" + "，".join(meta) + "）")
    return "".join(bits)


def _number_text(x) -> str:
    if isinstance(x, dict):
        num = x.get("number") or x.get("value") or x.get("数字") or ""
        meaning = x.get("meaning") or x.get("context") or x.get("含义") or x.get("说明") or ""
        if num and meaning:
            return f"{meaning}（{num}）" if str(num) not in str(meaning) else str(meaning)
        return str(num or meaning or json.dumps(x, ensure_ascii=False))
    return str(x)


def _decision_text(x) -> str:
    if isinstance(x, dict):
        return _action_text(x)
    return str(x)


def to_markdown(obj: dict, title: str, segments: list[dict]) -> str:
    head = obj.get("title") or title
    lines = [f"# {head}", "",
             "> 云端分段总结（原文音频未上传，仅转写文字经云端处理）。", ""]

    info = obj.get("recording_info")
    if isinstance(info, dict) and any(str(info.get(k) or "").strip() for k in ("duration", "participants", "type")):
        lines.extend(["## 录音信息", ""])
        for key, label in (("duration", "时长"), ("participants", "参与人数"), ("type", "内容类型")):
            v = str(info.get(key) or "").strip()
            if v:
                lines.append(f"- **{label}**：{v}")
        lines.append("")

    lines.extend(["## 摘要", "", obj.get("summary") or "(无)", ""])

    # 讨论要点：按主题展开
    hl = obj.get("highlights") or []
    if hl:
        lines.extend(["## 讨论要点", ""])
        for h in hl:
            if isinstance(h, dict):
                topic = h.get("topic") or h.get("议题") or "议题"
                lines.append(f"### {topic}")
                for p in (h.get("points") or h.get("要点") or []):
                    if isinstance(p, dict):
                        p = p.get("point") or p.get("text") or p.get("要点") or json.dumps(p, ensure_ascii=False)
                    lines.append(f"- {p}")
                concl = h.get("conclusion") or h.get("结论") or ""
                if concl:
                    lines.append(f"- 结论：{concl}")
                lines.append("")
            else:
                lines.append(f"- {h}")
        lines.append("")

    def sec(name: str, key: str, fmt=None) -> None:
        items = obj.get(key) or []
        lines.extend([f"## {name}", ""])
        if items:
            for x in items:
                lines.append(f"- {fmt(x) if fmt else x}")
        else:
            lines.append("- (无)")
        lines.append("")

    sec("决定", "decisions", _decision_text)
    sec("行动项", "actions", _action_text)
    sec("关键数字", "numbers", _number_text)
    sec("待确认", "open_questions")
    sp = obj.get("speakers") or []
    lines.extend(["## 推断的说话人", ""])
    if sp:
        for s in sp:
            lines.append(f"- {s.get('name', '?')}：{s.get('hint', '')}")
    else:
        lines.append("- (未能从文本推断出人名)")
    lines.append("")
    return "\n".join(lines)


def attach_speakers(segments: list[dict], obj: dict) -> list[dict]:
    """把推断出的说话人挂到对应段落（仅在文本里出现该人名时）。"""
    names = [s.get("name") for s in (obj.get("speakers") or []) if isinstance(s, dict) and s.get("name")]
    out = []
    for s in segments:
        item = dict(s)
        hit = [n for n in names if n and n in item.get("text", "")]
        item["speaker"] = hit[0] if hit else ""
        out.append(item)
    return out
