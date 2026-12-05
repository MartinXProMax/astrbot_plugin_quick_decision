"""对接市场插件「通用 TTS」(CyrilPeng/astrbot_plugin_universal_tts) 的适配器。

通用 TTS 在 on_decorating_result 里把一条模型回复的全部文字换成一条语音，是否转换由它自己的
规则决定：插件总开关、/tts_off、AstrBot「启用 TTS」与会话开关、触发概率、字数上限、跳过规则、
会话绑定的引擎。它没有提供给其他插件调用的接口，所以本适配器借用它的钩子，不另写一套规则：

- 判断要求发语音时，以触发概率 100% 执行它的 tts_hook；其余规则照常生效；
- 判断要求只发文字时，它按自己的概率转出的语音会被改回原文；
- 主动发言不经过官方装饰阶段，这里用一个只带会话和正文的事件调用它的钩子，取回生成的语音；
- 判断给出本轮语气时，把会话引擎换成叠加了语气的副本。

以上依赖它 1.4.x 的方法名（tts_hook、_get_engine_for_session）和引擎属性（style、style_prompt）。
对不上时退回它的默认行为或只发文字，不中断本轮发送。

没装通用 TTS（或它没启用、对不上、总开关关着）时改用 AstrBot 内置 TTS：用本会话的 TTS 提供商的
get_audio 把整段正文合成一条语音。内置 TTS 没有语气参数，所以这时不判断语气。
"""

from __future__ import annotations

import copy
import warnings
from dataclasses import asdict, dataclass
from typing import Any

from astrbot.api import logger
from astrbot.api.message_components import Plain, Record

from .meme_adapter import read_star_version, unwrap_star

try:
    from astrbot.core.message.message_event_result import ResultContentType
except ImportError:  # 测试桩或旧版本
    ResultContentType = None

UNIVERSAL_TTS_STAR_NAME = "astrbot_plugin_universal_tts"
_LLM_RESULT = getattr(ResultContentType, "LLM_RESULT", "llm_result")
_GENERAL_RESULT = getattr(ResultContentType, "GENERAL_RESULT", "general_result")
# 通用 TTS 用来表示「本会话禁音」的绑定值（/tts_bind 0）。
DISABLED_ENGINE = "__disabled__"
# Azure 的 express-as 只认英文风格名；默认语气和常见说法换成对应的风格。
AZURE_STYLES = {
    "开心": "cheerful", "高兴": "cheerful", "快乐": "cheerful",
    "温柔": "gentle", "俏皮": "affectionate", "撒娇": "affectionate", "亲切": "affectionate",
    "难过": "sad", "伤心": "sad", "委屈": "sad",
    "生气": "angry", "愤怒": "angry",
    "平静": "calm", "兴奋": "excited", "友好": "friendly", "严肃": "serious",
}


def _is_record(component) -> bool:
    return type(component).__name__ == "Record"


def has_record(chain) -> bool:
    return any(_is_record(c) for c in chain or ())


def _as_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    return default


def _trigger_probability(settings: dict) -> float:
    """AstrBot 内置 TTS 的触发概率，读法与 AstrBot 的发送前处理相同。"""
    try:
        return max(0.0, min(float(settings.get("trigger_probability", 1)), 1.0))
    except (TypeError, ValueError):
        return 1.0


def toned_engine(engine, tone: str):
    """复制引擎并叠加本轮语气；引擎不支持语气时原样返回。

    - MiMo V2.5-TTS：style 是一组风格词，追加在原有风格之后，如「温柔 慵懒 开心」；
    - Azure：express-as 只能有一个 style（有 role 属性），本轮语气替换原有 style。中文语气先换成
      Azure 风格名（开心 → cheerful 等）；换不成英文名时保留原有 style，免得 Azure 不认、语气反而没了；
    - MiMo VoiceClone 只有自然语言的 style_prompt，在末尾补一句语气要求。
    """
    tone = " ".join(str(tone or "").split())
    if engine is None or not tone:
        return engine
    style = getattr(engine, "style", None)
    prompt = getattr(engine, "style_prompt", None)
    if not isinstance(style, str) and not isinstance(prompt, str):
        return engine
    azure = isinstance(style, str) and hasattr(engine, "role")
    if azure:
        tone = AZURE_STYLES.get(tone, tone)
        if not tone.isascii():
            logger.debug("Azure 不认识语气「%s」，本轮沿用原有风格", tone)
            return engine
    try:
        get_client = getattr(engine, "_get_client", None)
        if callable(get_client):
            # 先建好连接再复制，副本复用同一个客户端，不会每句话另开一个。
            get_client()
        toned = copy.copy(engine)
    except Exception:  # noqa: BLE001
        logger.debug("无法复制通用 TTS 引擎，本轮沿用默认语气", exc_info=True)
        return engine
    if isinstance(style, str):
        toned.style = tone if azure else f"{style} {tone}".strip()
    else:
        toned.style_prompt = f"{prompt.strip()}\n用「{tone}」的语气朗读。".strip()
    return toned


def _session_service_manager():
    """AstrBot 4.29 的会话服务开关（与通用 TTS 的读法相同）；没有这个模块时返回 None。

    AstrBot 4.30 删掉了这个模块，会话 TTS 开关并入会话配置覆盖项 ``provider_tts_settings.enable``，
    按会话读取的 ``get_config(umo)`` 已经带上它。
    """
    try:
        from astrbot.core.star.session_llm_manager import SessionServiceManager
    except Exception:  # noqa: BLE001
        return None
    return SessionServiceManager


async def _session_tts_enabled(umo: str) -> bool:
    """AstrBot 有没有关掉本会话的 TTS；没有这个开关或读不到时按开启处理。"""
    checker = getattr(_session_service_manager(), "is_tts_enabled_for_session", None)
    if not callable(checker):
        return True
    try:
        return bool(await checker(umo))
    except Exception:  # noqa: BLE001
        logger.debug("读取 AstrBot 会话 TTS 开关失败，按开启处理：%s", umo, exc_info=True)
        return True


class _PluginView:
    """把对通用 TTS 实例的读写原样转过去，只替换本轮要改的两处：

    - force：触发概率按 100% 计，是否转语音已由判断决定；
    - tone：会话引擎换成带语气的副本。
    """

    def __init__(self, instance, tone: str, force: bool) -> None:
        object.__setattr__(self, "_instance", instance)
        object.__setattr__(self, "_tone", tone)
        object.__setattr__(self, "_force", force)

    def __getattr__(self, name):
        return getattr(self._instance, name)

    def __setattr__(self, name, value) -> None:
        setattr(self._instance, name, value)

    @property
    def config(self):
        config = self._instance.config
        return {**config, "tts_probability": 100} if self._force else config

    def _get_engine_for_session(self, session_id):
        return toned_engine(self._instance._get_engine_for_session(session_id), self._tone)


class _DetachedResult:
    """主动发言的正文。只实现通用 TTS 钩子会读写的部分。"""

    def __init__(self, chain, content_type=_LLM_RESULT) -> None:
        self.chain = chain
        self.result_content_type = content_type

    def is_llm_result(self) -> bool:
        return self.result_content_type == _LLM_RESULT

    def set_result_content_type(self, typ):
        self.result_content_type = typ
        return self

    def derive(self, chain):
        return _DetachedResult(list(chain), self.result_content_type)


class _DetachedEvent:
    """主动发言没有入站事件；只提供会话标识和结果，发送仍由快速决策负责。"""

    def __init__(self, umo: str, result: _DetachedResult) -> None:
        self.unified_msg_origin = umo
        self._result = result
        self._extras: dict[str, Any] = {}

    def get_result(self):
        return self._result

    def set_result(self, result) -> None:
        self._result = result

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value) -> None:
        self._extras[key] = value

    def get_platform_name(self) -> str:
        return self.unified_msg_origin.split(":", 1)[0]

    get_platform_id = get_platform_name

    def is_private_chat(self) -> bool:
        return "FriendMessage" in self.unified_msg_origin

    async def send(self, message):  # noqa: ARG002
        raise RuntimeError("主动发言由快速决策发送")


@dataclass
class TTSStatus:
    available: bool
    plugin_loaded: bool
    plugin_version: str | None
    message: str = ""
    engine: str = ""
    runtime_enabled: bool = True
    probability: int = 100
    fallback_to_text: bool = True
    astrbot_tts_enabled: bool = False
    core_provider: str = ""
    dual_output: bool = False
    # AstrBot 的流式输出；读不到配置时为 None。
    streaming: bool | None = None
    # 由谁合成语音："universal" 通用 TTS；"core" 没有可用的通用 TTS，改用 AstrBot 内置 TTS（没有语气）。
    backend: str = "universal"
    # AstrBot 内置 TTS 的触发概率（0～1）。
    core_probability: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class UniversalTTSAdapter:
    def __init__(self, context) -> None:
        self.context = context

    def _registered(self):
        getter = getattr(self.context, "get_registered_star", None)
        if not callable(getter):
            return None
        try:
            return getter(UNIVERSAL_TTS_STAR_NAME)
        except Exception:  # noqa: BLE001
            return None

    def plugin(self):
        """已加载、已启用且钩子对得上的通用 TTS 实例。"""
        registered = self._registered()
        if registered is None or getattr(registered, "activated", True) is False:
            return None
        instance = unwrap_star(registered)
        if instance is None or not callable(getattr(type(instance), "tts_hook", None)):
            return None
        return instance

    def active(self):
        """负责合成语音的通用 TTS 实例：除了 plugin() 的条件，它的插件总开关也要开着。

        为 None 时它的钩子什么都不做，语音改用 AstrBot 内置 TTS。
        """
        instance = self.plugin()
        config = getattr(instance, "config", None) or {}
        return instance if instance is not None and _as_bool(config.get("enable", True), True) else None

    async def session_voice_enabled(self, umo: str) -> bool:
        """本会话能否转语音：没有被 /tts_bind 0 禁音，没有全局引擎时绑了引擎，AstrBot 也没有关掉本会话的 TTS。"""
        instance = self.plugin()
        if instance is None:
            return False
        bindings = getattr(instance, "_session_bindings", None)
        bound = bindings.get(umo) if isinstance(bindings, dict) else None
        if bound == DISABLED_ENGINE or (not bound and getattr(instance, "_engine", None) is None):
            return False
        return await _session_tts_enabled(umo)

    def would_skip(self, text: str) -> bool:
        """通用 TTS 会不会按自己的规则跳过这段正文：超出字数上限，或命中跳过规则（代码块、纯链接、自定义正则）。

        与它钩子里的判断一致，用来在等语气判断之前排除注定只发文字的回复。读不到规则时按不跳过处理。
        """
        instance = self.plugin()
        text = (text or "").strip()
        if instance is None or not text:
            return True
        config = getattr(instance, "config", None) or {}
        if _as_bool(config.get("tts_text_limit_enable", False), False):
            try:
                if len(text) > int(config.get("tts_text_limit", 50)):
                    return True
            except (TypeError, ValueError):
                pass
        checker = getattr(instance, "_should_skip_tts", None)
        if not callable(checker):
            return False
        try:
            return bool(checker(text))
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def drop_send_fallback(event, before) -> bool:
        """拆掉通用 TTS 为语音装的「发送失败改发原文」包装。

        只拆最外层、是它的包装函数（1.4.x 名为 _send_with_fallback）且直接包着 before（它装包装前的
        event.send）的那一层；其他插件的包装或对不上时一概不动。
        改回文字后不拆的话，文字发送抛错时它会把同一段文字再发一遍。
        """
        current = getattr(event, "send", None)
        if before is None or current is None or current is before:
            return False
        if not getattr(event, "_universal_tts_send_wrapped", False):
            return False
        if getattr(current, "__name__", "") != "_send_with_fallback":
            return False
        for cell in getattr(current, "__closure__", None) or ():
            try:
                wrapped = cell.cell_contents
            except ValueError:
                continue
            if wrapped is before:
                event.send = before
                event._universal_tts_send_wrapped = False
                return True
        return False

    def fallback_to_text(self) -> bool:
        """与通用 TTS 的「发送失败时回退为文字」一致。"""
        instance = self.plugin()
        config = getattr(instance, "config", None) or {}
        return _as_bool(config.get("fallback_to_text_on_send_error", True), True)

    def _astrbot_config(self, umo: str = ""):
        """AstrBot 配置；给了 umo 时取本会话生效的配置（会话可以绑定别的配置文件），读不到时用默认配置。"""
        getter = getattr(self.context, "get_config", None)
        if umo and callable(getter):
            try:
                return getter(umo)
            except Exception:  # noqa: BLE001
                pass
        config = getattr(self.context, "astrbot_config", None)
        if config is None:
            try:
                config = getter() if callable(getter) else None
            except Exception:  # noqa: BLE001
                config = None
        return config

    def _astrbot_section(self, name: str, umo: str = "") -> dict | None:
        """AstrBot 配置中的一节；读不到配置时为 None。"""
        config = self._astrbot_config(umo)
        if config is None:
            return None
        try:
            section = config.get(name) or {}
            return section if isinstance(section, dict) else dict(section)
        except Exception:  # noqa: BLE001
            return None

    def _astrbot_tts_settings(self, umo: str = "") -> dict:
        return self._astrbot_section("provider_tts_settings", umo) or {}

    def _core_provider(self, settings: dict) -> str:
        """AstrBot 内置 TTS 当前选中的提供商；没有选时为空。"""
        provider_id = str(settings.get("provider_id") or "").strip()
        if provider_id:
            return provider_id
        getter = getattr(self.context, "get_using_tts_provider", None)
        if not callable(getter):
            return ""
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                provider = getter()
        except Exception:  # noqa: BLE001
            return ""
        if provider is None:
            return ""
        try:
            return str(provider.meta().id)
        except Exception:  # noqa: BLE001
            return type(provider).__name__

    def status(self) -> TTSStatus:
        registered = self._registered()
        version = read_star_version(registered)
        settings = self._astrbot_tts_settings()
        provider = self._astrbot_section("provider_settings")
        common = dict(
            astrbot_tts_enabled=_as_bool(settings.get("enable"), False),
            core_provider=self._core_provider(settings),
            core_probability=_trigger_probability(settings),
            dual_output=_as_bool(settings.get("dual_output"), False),
            streaming=None if provider is None else _as_bool(provider.get("streaming_response"), False),
        )
        instance = self.active()
        if instance is None:
            if self.plugin() is not None:
                reason = "通用 TTS 的插件总开关已关闭"
            elif registered is not None:
                reason = "通用 TTS 已安装但未启用，或版本与适配器不兼容"
            else:
                reason = "未安装通用 TTS"
            ready = common["astrbot_tts_enabled"] and bool(common["core_provider"])
            message = (f"{reason}，改用 AstrBot 内置 TTS（{common['core_provider']}）合成语音，不支持语气" if ready
                       else f"{reason}，AstrBot 内置 TTS 也不可用（要打开「启用 TTS」并选一个 TTS 提供商），回复按文字发送。"
                            "需要语气时安装 CyrilPeng/astrbot_plugin_universal_tts")
            return TTSStatus(ready, registered is not None, version, message, backend="core", **common)
        config = getattr(instance, "config", None) or {}
        # /tts_switch 0 关了全局默认引擎时，用 /tts_bind 绑了引擎的会话照常合成，不算没有引擎。
        engine = ("全局已关闭" if str(config.get("active_engine", "")).strip() == DISABLED_ENGINE
                  else getattr(getattr(instance, "_engine", None), "instance_name", "") or "")
        try:
            probability = int(config.get("tts_probability", 100))
        except (TypeError, ValueError):
            probability = 100
        status = TTSStatus(
            available=True,
            plugin_loaded=True,
            plugin_version=version,
            engine=engine,
            runtime_enabled=getattr(instance, "_runtime_enabled", True) is not False,
            probability=probability,
            fallback_to_text=_as_bool(config.get("fallback_to_text_on_send_error", True), True),
            **common,
        )
        if not engine:
            status.available, status.message = False, "通用 TTS 还没有可用的引擎，请先在它的页面配置"
        elif not status.astrbot_tts_enabled:
            status.available = False
            status.message = "AstrBot 的「启用 TTS」未打开，通用 TTS 不会合成；打开它，TTS 提供商留空即可"
        elif not status.runtime_enabled:
            status.message = "通用 TTS 已用 /tts_off 暂停，恢复前回复按文字发送"
        return status

    async def _run_hook(self, instance, event, tone: str, force: bool) -> None:
        target = _PluginView(instance, tone, force) if tone or force else instance
        await type(instance).tts_hook(target, event)

    async def voice_event(self, event, tone: str = "", *, force: bool = False) -> bool:
        """被动回复：赶在通用 TTS 自己的钩子之前，按本轮判断替它合成一次。

        它按规则跳过时会把结果标成普通消息，随后它自己的钩子不会再合成；合成失败则交给它的钩子重试。
        """
        instance = self.plugin()
        if instance is None or not (tone or force):
            return False
        try:
            await self._run_hook(instance, event, tone, force)
        except Exception:  # noqa: BLE001
            logger.exception("调用通用 TTS 合成语音失败，交还给通用 TTS 默认处理")
            return False
        result = event.get_result()
        return has_record(getattr(result, "chain", None))

    def settle(self, result, *, voice: bool, original) -> bool:
        """所有装饰钩子跑完后落实本轮判断，消除通用 TTS 按自己规则留下的影响。

        voice 为假表示本轮判断只发文字；没有判断或判断发语音时为真，只做下面第二项。

        - 判断只发文字、它却按概率转了语音：把语音换回原来的文字组件；
        - 它跳过时会把结果改标为普通消息，这会关掉 AstrBot 的分段回复，这里改回模型结果。
          但内置 TTS 选了提供商时，链上还有文字就保持普通消息，免得内置 TTS 再转语音。

        Returns:
            是否把它转出的语音换回了文字。
        """
        chain = list(getattr(result, "chain", None) or ())
        reverted = False
        if not voice and has_record(chain):
            texts = [c for c in original if isinstance(c, Plain)]
            rebuilt, restored = [], False
            for comp in chain:
                if _is_record(comp) and not any(comp is item for item in original):
                    if not restored:
                        rebuilt.extend(texts)
                        restored = True
                    continue
                rebuilt.append(comp)
            result.chain = chain = rebuilt
            reverted = True
            logger.info("通用 TTS 按自己的概率转了语音，本轮判断为只发文字，已改回文字")
        setter = getattr(result, "set_result_content_type", None)
        if not callable(setter):
            return reverted
        has_text = any(isinstance(c, Plain) and (c.text or "").strip() for c in chain)
        if has_text and self._core_provider(self._astrbot_tts_settings()):
            if result.is_llm_result():
                setter(_GENERAL_RESULT)
        elif not result.is_llm_result():
            setter(_LLM_RESULT)
        return reverted

    async def voice_record(self, umo: str, text: str, *, tone: str = "", force: bool = False):
        """主动发言：按通用 TTS 的规则把整段正文转成一条语音；不转或失败时返回 None。

        force 时不看它的触发概率，是否转语音已由判断决定。
        """
        instance = self.plugin()
        if instance is None or not (text or "").strip():
            return None
        event = _DetachedEvent(umo, _DetachedResult([Plain(text)]))
        try:
            await self._run_hook(instance, event, tone, force)
        except Exception:  # noqa: BLE001
            logger.exception("调用通用 TTS 合成主动发言语音失败，改发文字：%s", umo)
            return None
        chain = getattr(event.get_result(), "chain", None) or []
        return next((c for c in chain if _is_record(c)), None)

    # --- 没有可用的通用 TTS 时：AstrBot 内置 TTS ---

    async def core_tts(self, umo: str):
        """本会话的 AstrBot 内置 TTS 提供商：本会话生效的配置开着「启用 TTS」并选了提供商、
        会话也没关 TTS 时返回，否则为 None。"""
        if not _as_bool(self._astrbot_tts_settings(umo).get("enable"), False):
            return None
        getter = getattr(self.context, "get_using_tts_provider_async", None)
        try:
            provider = await getter(umo) if callable(getter) else None
        except Exception:  # noqa: BLE001
            logger.debug("读取本会话的 AstrBot TTS 提供商失败：%s", umo, exc_info=True)
            return None
        return provider if provider is not None and await _session_tts_enabled(umo) else None

    def core_probability(self, umo: str = "") -> float:
        """本会话 AstrBot 内置 TTS 的触发概率。"""
        return _trigger_probability(self._astrbot_tts_settings(umo))

    async def core_record(self, umo: str, text: str):
        """用本会话的 AstrBot 内置 TTS 把整段正文合成一条语音；不能合成或失败时返回 None。"""
        text = (text or "").strip()
        provider = await self.core_tts(umo) if text else None
        if provider is None:
            return None
        try:
            path = await provider.get_audio(text)
        except Exception:  # noqa: BLE001
            logger.exception("调用 AstrBot 内置 TTS 合成语音失败，改发文字：%s", umo)
            return None
        # shortcut: 不走 AstrBot 的文件服务（use_file_service），平台要能读到本机文件（aiocqhttp 发送前转成 base64，
        # 不受影响）；要支持读不到本机文件的平台时再加。
        return Record(file=path, url=path, text=text) if path else None

    async def core_voice_event(self, event) -> bool:
        """被动回复：用本会话的 AstrBot 内置 TTS 把正文换成一条语音，与通用 TTS 一样整段一条、不分段。

        语音发送抛错时改发原文，同通用 TTS 的「发送失败时回退为文字」；合成不了时保持文字。
        """
        result = event.get_result()
        chain = list(getattr(result, "chain", None) or ())
        texts = [c for c in chain if isinstance(c, Plain) and c.text]
        record = await self.core_record(event.unified_msg_origin, "".join(c.text for c in texts))
        if record is None:
            return False
        # 第一段文字的位置换成语音，其余文字删掉，图片等其他组件保持原位。
        first = texts[0]
        result.chain = [record if c is first else c for c in chain if c is first or not isinstance(c, Plain)]
        send = event.send

        async def send_voice_or_text(message, *args, **kwargs):
            try:
                return await send(message, *args, **kwargs)
            except Exception:
                parts = list(getattr(message, "chain", None) or ())
                if not any(c is record for c in parts):
                    raise
                logger.warning("语音发送失败，改发文字：%s", event.unified_msg_origin, exc_info=True)
                fallback = copy.copy(message)
                fallback.chain = [t for c in parts for t in (texts if c is record else (c,))]
                return await send(fallback, *args, **kwargs)

        event.send = send_voice_or_text
        return True

    def keep_text(self, result, umo: str) -> None:
        """改用 AstrBot 内置 TTS、本轮判断只发文字时挡住内置 TTS：它会按触发概率转语音，就把结果标成普通消息，
        这条回复随之不按 AstrBot 分段回复分段。触发概率为 0 时它不会转，不用挡。"""
        if self.core_probability(umo) > 0 and result.is_llm_result():
            result.set_result_content_type(_GENERAL_RESULT)
