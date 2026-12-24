import time
import uuid
import queue
import asyncio
from typing import Dict, Any, TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

from core.utils.dialogue import Message
from core.providers.asr.base import send_vad_event
from core.providers.asr.dto.dto import InterfaceType
from core.handle.receiveAudioHandle import startToChat, mark_just_woken_up
from core.handle.sendAudioHandle import send_stt_message, send_tts_message
from core.handle.textMessageHandler import TextMessageHandler
from core.handle.textMessageType import TextMessageType
from core.utils.util import remove_punctuation_and_length
from core.providers.tts.dto.dto import ContentType, TTSMessageDTO, SentenceType


TAG = __name__
MAX_LISTEN_TEXT_CHARS = 4096


def _resolve_wake_route(conn: "ConnectionHandler", raw_route: Any) -> str:
    if raw_route != "muse":
        return "default"
    try:
        from core.agent import muse_bridge
        if muse_bridge.muse_allowed_for_conn(conn):
            return "muse"
    except Exception:
        pass
    return "default"


class ListenTextMessageHandler(TextMessageHandler):
    """Listen消息处理器"""

    @property
    def message_type(self) -> TextMessageType:
        return TextMessageType.LISTEN

    async def handle(self, conn: "ConnectionHandler", msg_json: Dict[str, Any]) -> None:
        mode = msg_json.get("mode")
        if isinstance(mode, str) and 0 < len(mode) <= 32:
            conn.client_listen_mode = mode
            conn.logger.bind(tag=TAG).debug(
                f"客户端拾音模式：{conn.client_listen_mode}"
            )
        state = msg_json.get("state")
        if state == "start":
            from core.utils import turn_gen
            turn_gen.bump(conn)
            conn._wake_route = _resolve_wake_route(conn, msg_json.get("route"))
            conn.last_activity_time = time.time() * 1000
            # 设备从播放模式切回录音模式,清除刚唤醒丢帧窗口、队列旧帧及所有音频状态
            conn.just_woken_up = False
            while True:
                try:
                    conn.asr_audio_queue.get_nowait()
                except queue.Empty:
                    break
            asr_obj = getattr(conn, "asr", None)
            if callable(getattr(asr_obj, "stop_ws_connection", None)):
                try:
                    asr_obj.stop_ws_connection()
                except Exception:
                    pass
            conn.reset_audio_states()
            conn._client_listening = True
            if (mode == "manual" and msg_json.get("input_format") == "remote_pcm_v1"
                    and getattr(conn, "_remote_pcm_allowed", False)):
                conn._remote_pcm = bytearray()

                def prepare_input(provider):
                    if getattr(provider, "interface_type", None) != InterfaceType.NON_STREAM:
                        return
                    prewarm = getattr(provider, "prepare_remote_input", None) or getattr(provider, "prewarm", None)
                    if callable(prewarm):
                        try:
                            prewarm()
                        except Exception:
                            pass

                # The hello template is shared. Only use this connection's
                # actual provider, and never block the ordered PCM reader.
                if conn.asr is not None:
                    prepare_input(conn.asr)
                else:
                    ready = conn._remote_asr_ready = asyncio.get_running_loop().create_future()

                    def when_ready(done):
                        if (not done.cancelled() and conn._remote_asr_ready is done
                                and conn._client_listening and not conn._remote_pcm_invalid
                                and not getattr(conn, "_is_closing", lambda: False)()):
                            prepare_input(done.result())

                    ready.add_done_callback(when_ready)
        elif state == "stop":
            conn._client_listening = False
            conn.last_activity_time = time.time() * 1000
            pcm = getattr(conn, "_remote_pcm", None)
            if pcm is not None:
                valid = not conn._remote_pcm_invalid and len(pcm) >= 3200
                ready = getattr(conn, "_remote_asr_ready", None)
                if valid and ready is not None and not ready.done():
                    # Only a very short first press can beat ASR startup.
                    # Give real speech a bounded chance, never wait for a tap.
                    try:
                        await asyncio.wait_for(ready, timeout=0.35)
                    except asyncio.TimeoutError:
                        valid = False
                    if conn._remote_pcm is not pcm or getattr(conn, "_is_closing", lambda: False)():
                        return
                valid = valid and getattr(conn.asr, "interface_type", None) == InterfaceType.NON_STREAM
                conn.reset_audio_states()
                conn._last_utterance_voice_ms = 0
                if valid:
                    prepare = getattr(getattr(conn, "tts", None), "prepare_remote_reply", None)
                    if callable(prepare):
                        try:
                            prepare()
                        except Exception:
                            pass
                    from contextlib import nullcontext
                    warm = nullcontext()
                    if conn._wake_route == "muse":
                        try:
                            from core.agent import muse_bridge
                            warm = muse_bridge.prepare_voice_turn(conn)
                        except (ImportError, AttributeError):
                            pass
                    with warm:
                        await conn.asr.handle_voice_stop(conn, [bytes(pcm)], remote_mic=True)
                else:
                    await send_vad_event(conn, "empty")
                return
            # 收到stop但asr未初始化，跳过处理
            if conn.asr is None:
                return

            if conn.asr.interface_type == InterfaceType.STREAM:
                # 流式模式下：若ASR有序消费线程运行中，排入哨兵确保队列尾帧全部送达后再发结束包；否则直接触发
                prio_t = getattr(conn, "asr_priority_thread", None)
                if prio_t is not None and callable(getattr(prio_t, "is_alive", None)) and prio_t.is_alive():
                    conn.asr_audio_queue.put(("_stream_stop",))
                else:
                    conn.client_voice_stop = True
                    try:
                        stop_coro = conn.asr._send_stop_request(conn)
                    except TypeError:
                        stop_coro = conn.asr._send_stop_request()
                    asyncio.create_task(stop_coro)
            else:
                conn.client_voice_stop = True
                # 非流式模式：排空仍在队列中的尾帧后触发ASR识别或返回空事件
                while True:
                    try:
                        pkt = conn.asr_audio_queue.get_nowait()
                    except queue.Empty:
                        break
                    if not isinstance(pkt, (bytes, bytearray)):
                        continue
                    if conn.client_listen_mode == "manual":
                        conn.asr_audio.append(pkt)
                    elif getattr(conn, "vad", None) is not None:
                        have_v = bool(conn.vad.is_vad(conn, bytes(pkt)))
                        conn.asr_audio.append(pkt)
                        if have_v:
                            conn.asr_voice_end = len(conn.asr_audio)
                        elif not getattr(conn, "client_have_voice", False):
                            from core.providers.asr.base import keep_last_bytes, ASR_PREROLL_BYTES
                            trimmed = keep_last_bytes(conn.asr_audio, ASR_PREROLL_BYTES)
                            if isinstance(trimmed, list):
                                conn.asr_audio = trimmed
                    elif len(conn.asr_audio) > 0:
                        conn.asr_audio.append(pkt)
                had_voice = bool(getattr(conn, "client_have_voice", False))
                last_voice_ms = getattr(conn, "vad_last_voice_time", 0)
                segments = list(getattr(conn, "asr_segments", None) or [])
                seg_start = int(getattr(conn, "asr_segment_start", 0) or 0)
                voice_end = int(getattr(conn, "asr_voice_end", 0) or 0)
                asr_audio_task = conn.asr_audio.copy()
                conn._last_utterance_voice_ms = last_voice_ms
                conn.reset_audio_states()

                if len(asr_audio_task) > 0 and (conn.client_listen_mode == "manual" or had_voice):
                    if segments:
                        total_bytes = sum(len(f) for f in asr_audio_task)
                        done_bytes = (
                            total_bytes
                            if (voice_end and voice_end <= seg_start)
                            else sum(len(f) for f in asr_audio_task[:seg_start])
                        )
                        await conn.asr.handle_voice_stop(
                            conn, asr_audio_task, segments=segments, segmented_bytes=done_bytes
                        )
                    else:
                        await conn.asr.handle_voice_stop(conn, asr_audio_task)
                else:
                    await send_vad_event(conn, "empty")
        elif state == "cancel":
            # [ThinkSmart r106] 设备静静地停止收音了（聊完后没人接着说、没听清、关了麦克风）。以前它只是不再发声音，
            # 这边一直以为还在听：连接不超时，后台改了音色也不让它重连，下一次唤醒还是旧的。
            # 不识别、不换轮次：已经送去识别的那句照常回答。
            conn._wake_route = "default"
            from core.handle.abortHandle import _drop_pending_audio
            _drop_pending_audio(conn, "停止收音")
            await conn.reconnect_if_idle()
        elif state == "detect":
            allowed_route = _resolve_wake_route(conn, msg_json.get("route"))
            conn._wake_route = allowed_route
            conn.client_have_voice = False
            conn.reset_audio_states()
            conn._client_listening = False
            original_text = msg_json.get("text")
            if not (isinstance(original_text, str) and original_text.strip()):
                conn._wake_route = "default"
                return
            if isinstance(original_text, str) and original_text.strip():
                if len(original_text) > MAX_LISTEN_TEXT_CHARS:
                    original_text = original_text[:MAX_LISTEN_TEXT_CHARS]
                conn.last_activity_time = time.time() * 1000
                filtered_len, filtered_text = remove_punctuation_and_length(
                    original_text
                )

                # 检查是否是设备呼叫指令 [device_call]
                if original_text.startswith("[device_call]"):
                    conn._wake_route = "default"
                    # 提取 tag 后的文本
                    call_text = original_text[len("[device_call]"):].strip()
                    if not call_text:
                        return
                    conn.logger.bind(tag=TAG).info(f"收到设备呼叫指令: {call_text}")
                    if getattr(conn, "client_is_speaking", False) and getattr(conn, "websocket", None) is not None:
                        from core.handle.abortHandle import handleAbortMessage
                        await handleAbortMessage(conn)

                    # 标记为来电接听模式，并递增代次防止并发旧轮次覆盖
                    from core.utils import turn_gen
                    gen = turn_gen.bump(conn)
                    conn.incoming_call = True

                    # 等待tts初始化，最多等待3秒
                    start_time = time.time()
                    while time.time() - start_time < 3:
                        if conn.tts:
                            break
                        await asyncio.sleep(0.1)

                    if not conn.tts or turn_gen.stale(conn, gen):
                        return

                    # 准备开始新会话
                    conn.client_abort = False
                    sid = uuid.uuid4().hex
                    conn.sentence_id = sid
                    turn_gen.bind(conn, sid, gen)
                    await send_stt_message(conn, call_text)
                    if conn.client_abort or conn.sentence_id != sid or turn_gen.stale(conn, gen):
                        return

                    conn.tts.store_tts_text(sid, call_text)
                    conn.tts.tts_text_queue.put(TTSMessageDTO(sentence_id=sid, sentence_type=SentenceType.FIRST, content_type=ContentType.ACTION))
                    conn.tts.tts_one_sentence(conn, ContentType.TEXT, content_detail=call_text, sentence_id=sid)
                    conn.tts.tts_text_queue.put(TTSMessageDTO(sentence_id=sid, sentence_type=SentenceType.LAST, content_type=ContentType.ACTION))

                    # 添加到对话历史，让模型理解上下文
                    m_call = Message(role="assistant", content=call_text)
                    m_call.keep_head = True
                    conn.dialogue.put(m_call)
                    return

                # 识别是否是唤醒词
                wakeup_words = conn.config.get("wakeup_words") or ()
                is_wakeup_words = (
                    filtered_text in wakeup_words
                    if isinstance(wakeup_words, (list, tuple, set))
                    else False
                )
                # 是否开启唤醒词回复
                enable_greeting = conn.config.get("enable_greeting", True)

                if is_wakeup_words and not enable_greeting:
                    # 如果是唤醒词，且关闭了唤醒词回复，就不用回答
                    conn._wake_route = "default"
                    if conn.client_is_speaking:
                        from core.handle.abortHandle import handleAbortMessage
                        await handleAbortMessage(conn)
                    conn.client_abort = False
                    conn.sentence_id = str(uuid.uuid4().hex)
                    await send_stt_message(conn, original_text)
                    await send_tts_message(conn, "stop", None, reason="quiet")
                    conn.client_is_speaking = False
                elif is_wakeup_words:
                    mark_just_woken_up(conn)
                    conn._turn_processing = True
                    try:
                        await startToChat(conn, original_text)
                    finally:
                        conn._wake_route = "default"
                        conn._turn_processing = False
                else:
                    mark_just_woken_up(conn)
                    # 否则需要LLM对文字内容进行答复
                    conn._turn_processing = True
                    try:
                        await startToChat(conn, original_text)
                    finally:
                        conn._wake_route = "default"
                        conn._turn_processing = False
