"""公开的选项动作、参数校验和旧判断图到显式动作的转换。"""

from copy import deepcopy

from .candidate_sources import CATALOGS, candidate_type, catalog_name, source_question

WORKFLOW_EVENTS = {
    "message_received": "收到消息", "silence_elapsed": "达到冷场时长",
    "timer_elapsed": "定时触发",
    "reply_generated": "本轮正文生成完成",
}
SOURCES = {key: value["label"] for key, value in CATALOGS.items()}
SCENES = ("group_passive", "private_passive", "group_proactive", "private_proactive")
ACTIONS = {
    "request_reply": {"label": "调用会话模型发言", "stages": ["pre_reply"], "parameters": []},
    "add_context": {"label": "将内容交给会话模型", "stages": ["pre_reply"], "parameters": ["from", "text", "label"]},
    "quote_message": {"label": "引用选中的消息", "stages": ["pre_reply"], "parameters": ["from"],
                      "source": "recent_messages"},
    "send_meme": {"label": "发送表情包", "stages": ["pre_reply", "post_reply"], "parameters": ["from", "when"],
                  "source": "memes", "when": ["on_match", "after_send"]},
    "voice_reply": {"label": "正文转成语音", "stages": ["pre_reply"], "parameters": []},
    "text_reply": {"label": "正文只发文字", "stages": ["pre_reply"], "parameters": []},
    "voice_tone": {"label": "设定语音语气", "stages": ["pre_reply", "post_reply"], "parameters": ["text"],
                   "required": ["text"]},
}
# 需要能转语音的动作；语音不可用时，用到它们的题在运行时跳过。
VOICE_TOOLS = frozenset({"voice_reply", "text_reply", "voice_tone"})


def voice_tools_off(voice_available: bool, tone_available: bool = True) -> frozenset:
    """本轮不可用的语音动作：不能转语音时全都不可用；改用 AstrBot 内置 TTS 时只是不能设定语气。"""
    if not voice_available:
        return VOICE_TOOLS
    return frozenset() if tone_available else frozenset({"voice_tone"})


def default_event(scene) -> str:
    """没有指定触发事件时，场景对应的默认入口事件。"""
    return "silence_elapsed" if scene.endswith("_proactive") else "message_received"


def iter_actions(actions):
    """依次给出一道题各选项上的全部动作。"""
    return (action for slot in (actions or {}).values() for action in slot)


def scene_matches(question, scene) -> bool:
    """题在该场景生效：没有限定场景，或场景在列表里。"""
    return not question.scenes or scene in question.scenes


def asked_before_reply(question, scene) -> bool:
    """启用、在正文生成前提问、且在该场景生效的题。"""
    return question.enabled and question.stage == "pre_reply" and scene_matches(question, scene)


def is_entry(question, trigger, event, timer_roots=None) -> bool:
    """这条生效条件让题成为本轮入口：事件对得上；定时回合只认本轮到期的定时题。"""
    return trigger.get("event") == event and (
        event != "timer_elapsed" or timer_roots is None or question.id in timer_roots
    )


def reachable_ids(questions, event, timer_roots=None) -> set[str]:
    """从本轮入口沿上游条件可能走到的题 id，不看上游选中哪个选项。

    questions 是本轮可能提问的题。读取上游候选的题要等来源题可达：来源没被问到时它拿不到候选，与运行时一致。
    """
    reachable = set()
    changed = True
    while changed:
        changed = False
        for q in questions:
            if q.id in reachable:
                continue
            source = source_question(q.candidate_source)
            if source and source not in reachable:
                continue
            if any(t.get("question") in reachable or is_entry(q, t, event, timer_roots) for t in q.triggers or []):
                reachable.add(q.id)
                changed = True
    return reachable


def timer_voice_ready(questions) -> bool:
    """定时回合能否判断发语音还是文字。

    定时触发的题及其下游里，每个调用会话模型发言的选项，都要触发一道决定发送方式的题
    （带「正文转成语音」或「正文只发文字」动作）；否则定时消息交给通用 TTS 的触发概率。
    没有定时发言时视为已满足。
    """
    enabled =[q for q in questions if q.enabled and q.stage == "pre_reply"]
    reachable = reachable_ids(enabled, "timer_elapsed")
    speak = [(q.id, key) for q in enabled if q.id in reachable
             for key, actions in (q.actions or {}).items() if any(a.get("tool") == "request_reply" for a in actions)]
    if not speak:
        return True
    deciders = [q for q in enabled if any(a.get("tool") in ("voice_reply", "text_reply") for a in iter_actions(q.actions))]
    return all(any(t.get("question") == qid and t.get("option") == key for q in deciders for t in q.triggers or [])
               for qid, key in speak)


def migrate_actions(questions):
    """只解释旧格式。显式事件从 v5 起直接生效。"""
    if all(q.actions is not None for q in questions):
        return questions, None
    questions = deepcopy(questions)
    gates = {t["event"]: q.id for q in questions if q.enabled and q.role == "action" for t in q.triggers}
    picture = next((q.id for q in questions if q.enabled and q.role == "meme"),
                   next((q.id for q in questions if q.role == "meme"), None))
    warnings = []
    for q in questions:
        role = q.role
        q.actions = {}
        if role == "action":
            event = q.triggers[0]["event"]
            inbound = event == "message_received"
            q.scenes = list(SCENES[:2] if inbound else SCENES[2:])
            q.default_option = "none"
            if inbound:
                q.aliases = {"join": "reply"}
                q.private_default = "" if q.ask_private else "reply"
            else:
                for token in ("当前时间", "冷场时长"):
                    if "{" + token + "}" not in q.instructions:
                        q.instructions += "\n" + token + "：{" + token + "}"
        else:
            triggers = []
            for trigger in q.triggers:
                if "event" not in trigger:
                    triggers.append(trigger)
                    continue
                event = trigger["event"]
                if event in gates:
                    triggers.append({**{k: v for k, v in trigger.items() if k != "event"},
                                     "question": gates[event], "option": "reply" if event == "message_received" else "proactive"})
                else:
                    warnings.append(f"{q.id} 的旧事件 {event} 缺少发言入口，已保留为待连接")
            # v4 可以同时填写事件和等价的显式上游，迁移后合并为同一条边。
            edges = {}
            for trigger in triggers:
                key = (trigger["question"], trigger["option"])
                if key not in edges or trigger.get("ask_with_parent"):
                    edges[key] = trigger
            q.triggers = list(edges.values())
        if role in ("target", "target_gate"):
            q.requires_candidates = "recent_messages"
            q.scenes = ["group_passive"]
            if "{当前时间}" not in q.instructions:
                q.instructions += "\n本轮判断时间：{当前时间}"
        if role == "target":
            q.candidate_source, q.default_option = "recent_messages", "latest"
        if role == "meme":
            if not source_question(q.candidate_source):
                q.candidate_source = "memes"
            q.default_option = "none"
        slots = ([(o.id, o.session_hint, o.tool) for o in q.options] if q.type == "choice" else
                 [(k, getattr(q, k + "_session_hint"), getattr(q, k + "_tool")) for k in ("true", "false")])
        for key, hint, tool in slots:
            if q.stage == "post_reply":
                continue
            actions = []
            if role == "action" and key in ("reply", "proactive"):
                actions.append({"tool": "request_reply"})
            if role == "target" and key == "*":
                actions.extend([{"tool": "add_context"}, {"tool": "quote_message"}])
            if role == "answer":
                actions.append({"tool": "add_context"})
                if q.id == "length" and key in ("short", "long"):
                    actions.append({"tool": "add_context", "label": "篇幅", "text": "简短" if key == "short" else "详细"})
            if hint:
                actions.append({"tool": "add_context", "text": hint})
            if tool and picture == q.id and key != "*":
                warnings.append(f"{q.id} 的 {key} 没有选中表情，已忽略该选项原有的发送绑定")
            elif tool and picture:
                actions.append({"tool": tool, "from": picture, "when": "after_send"})
            elif tool:
                warnings.append(f"{q.id} 的 {tool} 缺少可用的表情来源，已跳过该绑定")
            if actions:
                q.actions[key] = actions
        q.role = "answer"
    return questions, "；".join(dict.fromkeys(warnings)) or None


def validate_actions(q, by_id):
    keys = q.option_keys()
    raw = q.candidate_source
    parent_id = source_question(raw)
    if isinstance(raw, dict) and (set(raw) not in ({"catalog"}, {"question"}) or
                                 not all(isinstance(value, str) and value.strip() for value in raw.values())):
        return "候选来源需要 catalog 或 question 中的一个非空名称"
    if not isinstance(raw, (str, dict)) or (not parent_id and catalog_name(raw) not in CATALOGS):
        return "候选来源无效"
    if parent_id and q.enabled:
        parent = by_id.get(parent_id)
        if parent is None:
            return "候选来源问题已删除，请重新选择"
        if not parent.enabled:
            return "候选来源问题已停用"
        if parent.stage == "post_reply" and q.stage == "pre_reply":
            return "不能读取正文生成后才有的候选"
        if not candidate_type(parent, by_id, child=True):
            return "来源问题不能提供下级候选"
    if q.requires_candidates and (q.requires_candidates not in CATALOGS or q.requires_candidates == "options"):
        return "候选来源无效"
    if catalog_name(q.candidate_source) != "options" and (q.type != "choice" or "*" not in keys):
        return "动态候选需要选择题和 * 选项"
    if not isinstance(q.scenes, list) or any(s not in SCENES for s in q.scenes):
        return "场景无效"
    for value in (q.private_default, q.default_option):
        if value and (value not in keys or (value == "*" and catalog_name(q.candidate_source) != "options")):
            return "默认选项无效"
    if not isinstance(q.aliases, dict) or any(not isinstance(k, str) or k in keys or not isinstance(v, str)
                                               or v not in keys for k, v in q.aliases.items()):
        return "选项别名无效"
    if not isinstance(q.actions, dict) or not q.actions.keys() <= keys:
        return "动作绑定的选项不存在"
    for key, actions in q.actions.items():
        if not isinstance(actions, list):
            return "选项动作必须为数组"
        for action in actions:
            if not isinstance(action, dict) or not isinstance(action.get("tool"), str):
                return "动作需要工具名"
            tool = ACTIONS.get(action["tool"])
            if not tool or q.stage not in tool["stages"] or action.keys() - {"tool", *tool["parameters"]}:
                return "工具名称、参数或执行阶段无效"
            if any(name not in action for name in tool.get("required", ())):
                return f"「{tool['label']}」还没有填写"
            if any(not isinstance(v, str) or not v.strip() for v in action.values()):
                return "动作参数需要非空文本"
            if "text" in action and "from" in action:
                return "内容来源和固定文本只能选一个"
            source = by_id.get(action.get("from", q.id))
            if not source or (q.stage == "pre_reply" and source.stage == "post_reply"):
                return "引用的答案不存在或尚未生成"
            if "source" in tool:
                unresolved_disabled = not source.enabled and source_question(source.candidate_source) and not candidate_type(source, by_id)
                if (not unresolved_disabled and candidate_type(source, by_id) != tool["source"]) or (source is q and key != "*"):
                    return "动作参数与候选类型不匹配"
            if "when" in action and action["when"] not in tool["when"]:
                return "工具执行时机无效"
    return None
