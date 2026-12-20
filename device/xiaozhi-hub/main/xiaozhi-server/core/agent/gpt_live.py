"""One OpenAI Live connection per verified wake. Never create a standby session."""
from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from collections import deque
from contextlib import suppress

import aiohttp
import opuslib_next

ENDPOINT = "wss://api.openai.com/v1/live/sessions"
MODEL = "gpt-live-1.2"
FRAME = 480  # 20 ms at 24 kHz, mono PCM16
PROMPT = (
    "等用户先说话，允许随时插话。"
    "时间、天气、音乐、闹钟、设备控制及需要查证的复杂问题请委托后台。"
    "只有后台明确返回操作成功才能说已完成。不要朗读内部指令。"
)


def session_config(options):
    roles = options.get("roles") or [{}]
    role = next((r for r in roles if r.get("id") == options.get("role_id")), roles[0])
    persona = "你是家庭桌面语音助手小智。用自然简短的普通话回答。"
    if role:
        pace = {"slow": "稍慢，句间适当停顿", "fast": "轻快紧凑"}.get(role.get("speed"), "自然")
        persona = (f"角色：{role['name']}。{role['prompt']}\n"
                   f"默认对话语言：{role['language']}。语速：{pace}。\n")
    return {
        "model": MODEL,
        "instructions": persona + PROMPT,
        "audio": {"format": {"type": "audio/pcm", "rate": 24000},
                  "output": {"voice": role.get("voice", options.get("voice", "bailin"))}},
        "speech_eagerness": role.get("eagerness", options.get("eagerness", "medium")),
        "delegation": {"type": "client"},
        "store": False,
    }


def openai_key(config):
    entry = config.get("LLM", {}).get("OpenAILLM") or {}
    url = (entry.get("base_url") or entry.get("url") or "").rstrip("/")
    if url not in ("https://api.openai.com", "https://api.openai.com/v1"):
        return None  # never forward a third-party gateway credential
    return entry.get("api_key")


async def delegate(conn, text):
    from core.agent import fast_time

    kind = fast_time.classify(text)
    if kind:
        return await fast_time.resolve_reply(kind) or "暂时无法获取本机数据"
    handler = getattr(conn, "func_handler", None)
    functions = handler.get_functions() if handler and conn.intent_type == "function_call" else []
    allowed = {f["function"]["name"] for f in functions}
    messages = [{"role": "system", "content": "根据本轮用户原话简洁回答或调用对应工具。请求不明确时先询问，不猜测，不虚构操作结果。"},
                {"role": "user", "content": text}]

    def infer():
        calls, parts = [], []
        for part, chunks in conn.llm.response_with_functions(conn.session_id, messages, functions=functions):
            if part:
                parts.append(part)
            if chunks:
                conn._merge_tool_calls(calls, chunks)
        return calls, "".join(parts)

    calls, reply = await asyncio.to_thread(infer)
    if not calls:
        return reply
    if len(calls) != 1 or calls[0]["name"] not in allowed:
        return "请一次只指定一个可用的设备操作。"
    result = await handler.handle_llm_function_call(conn, calls[0])
    return str(result.response or result.result or "未收到操作结果")


class Playout:
    """Measure delivery jitter against the PCM clock, including silent packets."""

    def __init__(self):
        self.audio_seconds = 0.
        self.delays = deque(maxlen=200)

    def observe(self, now, size):
        self.audio_seconds += size / 48000  # 24 kHz mono signed 16-bit
        self.delays.append(now - self.audio_seconds)

    def lead(self):
        # Reserve headroom per utterance, discounting time already lost in transit.
        floor = min(self.delays)
        jitter = max(self.delays) - floor
        target = min(1.65, .22 + 1.6 * jitter)
        return max(.08, target - (self.delays[-1] - floor))


class LiveSession:
    def __init__(self, conn):
        self.conn = conn
        self.options = conn.config["gpt_live"]
        self.pending = asyncio.Queue(maxsize=500)  # cap connection backlog at 10 s
        self.task = None
        self.worker = None
        self.ready = False
        self.last_audio = self.activity = time.monotonic()
        self.play_until = 0.
        self.user_text = ""
        self.last_input = 0.
        self.ending = False
        self.last_turn = None
        self.last_delegated = None

    async def notify(self, state, **fields):
        await self.conn.websocket.send(json.dumps({"type": "gpt_live", "state": state, **fields}))

    def feed(self, packet):
        self.last_audio = time.monotonic()
        self.conn.last_activity_time = time.time() * 1000
        if self.pending.full():
            self.pending.get_nowait()
        self.pending.put_nowait(packet)

    async def stop(self):
        if self.task and self.task is not asyncio.current_task():
            self.task.cancel()
            with suppress(asyncio.CancelledError, ConnectionError):
                await self.task

    async def _upload(self, ws):
        decoder = opuslib_next.Decoder(24000, 1)
        while True:
            packet = await self.pending.get()
            pcm = decoder.decode(packet, FRAME)
            await ws.send_json({"type": "session.input_audio.append",
                                "audio": base64.b64encode(pcm).decode("ascii")})

    async def _delegate(self, ws, ident):
        try:
            # A delegation can arrive just before the last transcript fragment.
            await asyncio.sleep(.35)
            while time.monotonic() - self.last_input < .35:
                await asyncio.sleep(.1)
            text = self.user_text.strip() if self.last_turn != self.last_delegated else ""
            self.last_delegated = self.last_turn
            answer = await asyncio.wait_for(delegate(self.conn, text), 15) if text else "请用户重复问题"
        except Exception as exc:
            self.conn.logger.warning(f"GPT Live delegation: {type(exc).__name__}")
            answer = "后台暂时不可用，请稍后重试"
        if not ws.closed:
            await ws.send_json({"type": "session.commentary.append", "delegation_id": ident,
                                "content": (answer or "没有结果")[:1600]})
            self.activity = time.monotonic()

    async def _events(self, ws):
        encoder = opuslib_next.Encoder(24000, 1, opuslib_next.APPLICATION_VOIP)
        pcm = bytearray()
        tail_frames = 0
        timing = Playout()
        output_start = None
        exits = {re.sub(r"[\W_]", "", s) for s in [*(self.conn.cmd_exit or []), "再见", "不用了", "结束对话"]}
        exits.discard("")
        async for msg in ws:
            event = msg.json()
            kind = event["type"]
            now = time.monotonic()
            if kind == "session.output_audio.delta":
                chunk = base64.b64decode(event["delta"])
                timing.observe(now, len(chunk))
                pcm.extend(chunk)
                while len(pcm) >= FRAME * 2:
                    frame = bytes(pcm[:FRAME * 2])
                    del pcm[:FRAME * 2]
                    # Live also sends continuous zero PCM between replies.
                    audible = bool(frame.strip(b"\x00"))
                    if audible:
                        if not tail_frames and now >= self.play_until:
                            lead = timing.lead()
                            self.play_until = now + lead
                            output_start = int((timing.audio_seconds - len(chunk) / 48000) * 1000)
                            await self.notify("buffer", seconds=lead)
                        tail_frames = 15  # keep short pauses and drain the Opus encoder
                    elif tail_frames:
                        tail_frames -= 1
                    else:
                        continue
                    await self.conn.websocket.send(encoder.encode(frame, FRAME))
                    self.play_until = max(now, self.play_until) + .02
            elif kind in ("session.input_transcript.delta", "session.output_transcript.delta"):
                role = "user" if kind == "session.input_transcript.delta" else "bot"
                text = event.get("delta", "")
                if not text.strip():
                    continue
                self.activity = now
                if role == "user":
                    # Use the audio timeline: buffered speech may arrive in bursts.
                    start_ms = event.get("start_ms", 0)
                    if (output_start is not None and start_ms > output_start + 250
                            and (self.last_turn is None or start_ms - self.last_turn >= 600)):
                        # User interrupted. Discard queued speech, never late fragments of the question.
                        await self.notify("interrupt")
                        self.play_until = now
                        output_start = None
                        self.user_text = ""
                    if self.last_turn is not None and start_ms - self.last_turn > 1200:
                        self.user_text = ""
                    self.user_text = (self.user_text + text)[-2048:]
                    self.last_input = now
                    self.last_turn = event.get("end_ms", start_ms)
                    self.ending = re.sub(r"[\W_]", "", self.user_text) in exits
                await self.notify("transcript", role=role, text=text)
            elif kind == "session.delegation.created":
                if not self.worker or self.worker.done():
                    self.worker = asyncio.create_task(self._delegate(ws, event["delegation"]["id"]))
            elif kind in ("error", "session.error", "session.closed"):
                raise ConnectionError(kind)
        raise ConnectionError("Live disconnected")

    async def _stream(self, ws):
        self.ready = True
        self.activity = self.last_audio = time.monotonic()
        await self.notify("ready")
        tasks = {asyncio.create_task(self._upload(ws)), asyncio.create_task(self._events(ws))}
        try:
            while True:
                done, _ = await asyncio.wait(tasks, timeout=.2, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
                now = time.monotonic()
                if now - self.last_audio > 3 or (self.ending and now - self.last_input > .55):
                    return
                if now - max(self.activity, self.play_until) >= self.options.get("idle_seconds", 15):
                    if not self.worker or self.worker.done():
                        return
        finally:
            if self.worker:
                tasks.add(self.worker)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with suppress(Exception):
                await asyncio.wait_for(ws.send_json({"type": "session.close"}), .5)

    async def _connect(self):
        key = openai_key(self.conn.config)
        if not key:
            raise ValueError("OpenAI key unavailable")
        async with aiohttp.ClientSession() as client:
            async def start():
                ws = await client.ws_connect(ENDPOINT, headers={"Authorization": "Bearer " + key})
                await ws.send_json({"type": "session.start", "session": session_config(self.options)})
                if (await ws.receive_json())["type"] != "session.started":
                    raise ConnectionError("Live refused session")
                return ws
            ws = await asyncio.wait_for(start(), 8)
            async with ws:
                await self._stream(ws)

    async def run(self):
        conn = self.conn
        try:
            await asyncio.wait_for(self._connect(), self.options.get("max_seconds", 600))
        except Exception as exc:
            conn.logger.warning(f"GPT Live: {type(exc).__name__}")
            if self.options.get("fallback", True) and not (self.ready and isinstance(exc, asyncio.TimeoutError)):
                conn.gpt_live = None
                if not self.ready:
                    while not self.pending.empty():
                        pcm = conn._decode_opus_packet(self.pending.get_nowait())
                        if pcm:
                            conn.asr_audio_queue.put(pcm)
                await self.notify("fallback")
                return
        await self.notify("end")
        await conn.websocket.close()
