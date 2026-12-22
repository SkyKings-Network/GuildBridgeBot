import asyncio
import json
import time
import traceback
import uuid
import redis.asyncio as redis

from core.colors import Color
from core.config import RedisConfig
from core.minecraft_bot import restart_in_progress

# The sender of a request (the SkyKings Discord bot) gives up after 20 seconds. A request that
# has waited longer than this for its turn is answered "timeout" instead of being carried out
# long after the fact.
STALE_AFTER = 25


class RedisManager:
    def __init__(self, bot, mineflayer_bot=None):
        self.read_task: asyncio.Task = None  # type: ignore
        self.bot = bot
        # NOTE: do not cache the MinecraftBotManager here. The Minecraft bot
        # can be torn down and recreated (kick/disconnect/restart) which swaps
        # out `bot.mineflayer_bot` with a fresh instance. A cached reference
        # would point at a dead JS proxy and every chat() call would time out
        # in the pythonia bridge while Discord-side commands kept working.
        self.client_name = RedisConfig.clientName
        self.recieve_channel = RedisConfig.recieveChannel
        self.send_channel = RedisConfig.sendChannel
        self._response_waiters: dict[str, asyncio.Future] = {}
        # In-game actions (invite, kick, setrank...) run one at a time, in the order they came in,
        # but each request is served in its own task so that "status" is answered at once even
        # when actions are queued up. They used to be handled one after another inside the
        # reader: with the link to Minecraft dead, every setrank spent 8 seconds failing, the
        # private bot kept sending more, and the bridge never got round to answering anything.
        self._action_lock = asyncio.Lock()
        self._serving: set = set()
        self.redis: redis.Redis = None
        self._restart: bool = True
        self._reconnect_delay: int = 5
        # Was 10 minutes: a few Redis hiccups in a row and the bridge stayed deaf (the Discord
        # bot saw "no answer") for ten minutes after Redis was already back.
        self._max_reconnect_delay: int = 60

    @property
    def running(self):
        if self.read_task is None:
            return False
        return not self.read_task.done()

    async def start(self):
        if self.running:
            raise RuntimeError("Already running")
        self.read_task = asyncio.create_task(self.reader())

    @property
    def mineflayer_bot(self):
        # Always resolve the current Minecraft bot from the Discord client so
        # we don't keep talking to a terminated mineflayer proxy after a
        # restart.
        return getattr(self.bot, "mineflayer_bot", None)

    async def process_request(self, message_data):
        mineflayer_bot = self.mineflayer_bot
        if message_data.get("endpoint") == "status":
            # Answers at once and sends nothing in-game: the Discord bot's dashboard uses it to
            # tell "program down" (no answer) from "logged out of Hypixel" (online: false).
            if mineflayer_bot is None:
                return {"success": True, "online": False, "state": "starting" if restart_in_progress() else "offline"}
            return {"success": True, **mineflayer_bot.status()}
        if mineflayer_bot is None or not mineflayer_bot.is_online():
            # Logged out of Hypixel (reconnecting): the sender retries in a few seconds.
            return {"success": False, "error": "bot not connected"}
        if message_data["endpoint"] == "alive":
            await mineflayer_bot.chat("/ping")
            try:
                await self.bot.wait_for("minecraft_pong", timeout=10)
            except asyncio.TimeoutError:
                return {"success": False, "error": "timeout"}
            return {"success": True}
        elif message_data["endpoint"] == "kick":
            await mineflayer_bot.chat("/g kick " + message_data["data"]["username"] + " " + message_data["data"]["reason"])
            try:
                await self.bot.wait_for(
                    "hypixel_guild_member_kick", timeout=10,
                    check=lambda x: x.lower() == message_data["data"]["username"].lower() if x is not None else False,
                )
            except asyncio.TimeoutError:
                return {"success": False, "error": "timeout"}
            return {"success": True}
        elif message_data["endpoint"] == "mute":
            await mineflayer_bot.chat("/g mute " + message_data["data"]["username"])
            # TODO: write a success check for this
            return {"success": True}
        elif message_data["endpoint"] == "unmute":
            await mineflayer_bot.chat("/g unmute " + message_data["data"]["username"])
            # TODO: write a success check for this
            return {"success": True}
        elif message_data["endpoint"] == "setrank":
            # wait for either hypixel_guild_member_promote or hypixel_guild_member_demote.
            # The listeners go up before the command is sent, or a quick answer could be missed.
            chk = lambda p, f, t: ((p.lower() == message_data["data"]["username"].lower() and
                                   t.lower() == message_data["data"]["rank"].lower()) if (p is not None and t is not None) else False)
            waiters = [
                asyncio.ensure_future(self.bot.wait_for("hypixel_guild_member_promote", timeout=10, check=chk)),
                asyncio.ensure_future(self.bot.wait_for("hypixel_guild_member_demote", timeout=10, check=chk)),
            ]
            try:
                await mineflayer_bot.chat(
                    "/g setrank " + message_data["data"]["username"] + " " + message_data["data"]["rank"]
                    )
                done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED, timeout=10)
                confirmed = any(not t.cancelled() and t.exception() is None for t in done)
            finally:
                for waiter in waiters:
                    if not waiter.done():
                        waiter.cancel()
                    elif not waiter.cancelled():
                        waiter.exception()      # retrieved, so a timed-out listener doesn't log "never retrieved"
            if not confirmed:
                return {"success": False, "error": "timeout"}
            return {"success": True}
        elif message_data["endpoint"] == "promote":
            await mineflayer_bot.chat("/g promote " + message_data["data"]["username"])
            try:
                await self.bot.wait_for(
                    "hypixel_guild_member_promote", timeout=10,
                    check=lambda p, f, t: p.lower() == message_data["data"]["username"].lower() if p is not None else False,
                )
            except asyncio.TimeoutError:
                return {"success": False, "error": "timeout"}
            return {"success": True}
        elif message_data["endpoint"] == "demote":
            await mineflayer_bot.chat("/g demote " + message_data["data"]["username"])
            try:
                await self.bot.wait_for(
                    "hypixel_guild_member_demote", timeout=10,
                    check=lambda p, f, t: p.lower() == message_data["data"]["username"].lower() if p is not None else False,
                )
            except asyncio.TimeoutError:
                return {"success": False, "error": "timeout"}
            return {"success": True}
        elif message_data["endpoint"] == "override":
            await mineflayer_bot.chat(message_data["data"]["command"])
            # can't really write a check for this
            return {"success": True}
        elif message_data["endpoint"] == "invite":
            try:
                returned = await asyncio.wait_for(
                    asyncio.create_task(
                        self.bot.send_invite(message_data["data"]["username"])
                    ),
                    timeout=10,
                )
            except asyncio.TimeoutError:
                return {"success": False, "error": "timeout"}
            if returned[0]:
                return {"success": True}
            return {"success": False, "error": returned[1]}

        return {"success": False, "error": "invalid endpoint"}

    async def _serve(self, message_data, received):
        """Answer one request. Always sends a reply, whatever happens."""
        try:
            if message_data.get("endpoint") == "status":
                response = await self.process_request(message_data)      # instant: never queued
            else:
                async with self._action_lock:
                    if time.monotonic() - received > STALE_AFTER:
                        print(f"{Color.MAGENTA}Redis{Color.RESET} > Dropping a {message_data.get('endpoint')} request "
                              f"that waited {int(time.monotonic() - received)}s for its turn (the sender has given up)")
                        response = {"success": False, "error": "timeout"}
                    else:
                        response = await self.process_request(message_data)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # pylint: disable=broad-exception-caught
            response = {"success": False, "error": str(e) or type(e).__name__}
            print(f"{Color.MAGENTA}Redis{Color.RESET} > Error processing request\n" + str(e))
            traceback.print_exc()
            print("Payload: " + str(message_data))
        try:
            await self.send_message(type="response", uuid=message_data["uuid"], data=response)
        except Exception as e:  # pylint: disable=broad-exception-caught
            # (Redis is reconnecting: the sender will time out, there is nothing else to do)
            print(f"{Color.MAGENTA}Redis{Color.RESET} > Could not send the answer to a request: {e}")

    async def reader(self):
        try:
            self.redis = redis.Redis(host=RedisConfig.host, password=RedisConfig.password, port=RedisConfig.port)
            async with self.redis.pubsub() as pubsub:
                channel = self.recieve_channel + ":" + self.client_name
                await pubsub.subscribe(channel)
                print(f"{Color.MAGENTA}Redis{Color.RESET} > Subscribed to {channel}")
                self._reconnect_delay = 5
                last_heartbeat = time.monotonic()
                while (not self.bot.is_closed()) and self.running:
                    try:
                        message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=10)
                    except asyncio.TimeoutError:
                        message = None
                    if message is None:
                        # A connection that died without telling us (Redis restarted, the network
                        # dropped) gives no error here: it just stops delivering, and the Discord
                        # bot sees "no answer" while this program looks fine. Check every 30s.
                        if time.monotonic() - last_heartbeat > 30:
                            await asyncio.wait_for(self.redis.ping(), timeout=10)
                            last_heartbeat = time.monotonic()
                        continue
                    last_heartbeat = time.monotonic()
                    try:
                        message_data = json.loads(message["data"])
                    except json.JSONDecodeError as e:  # pylint: disable=broad-exception-caught
                        print(f"{Color.MAGENTA}Redis{Color.RESET} > Invalid payload received: " + str(e))
                        continue
                    if message_data.get("type") not in ("request", "response"):
                        print(
                            f"{Color.MAGENTA}Redis{Color.RESET} > Invalid payload received (missing or invalid `type`)"
                        )
                        continue
                    if message_data["type"] == "response":
                        future = self._response_waiters.get(message_data["uuid"])
                        if future is not None and not future.done():
                            future.set_result(message_data["data"])
                        continue
                    if message_data.get("source") == self.client_name:
                        continue
                    if "source" not in message_data:
                        print(
                            f"{Color.MAGENTA}Redis{Color.RESET} > Invalid payload received (missing source)"
                        )
                        continue
                    print(f"{Color.MAGENTA}Redis{Color.RESET} > Handling message from {message_data.get('source')}")
                    serving = asyncio.create_task(self._serve(message_data, time.monotonic()))
                    self._serving.add(serving)
                    serving.add_done_callback(self._serving.discard)
        except asyncio.CancelledError:
            print(f"{Color.MAGENTA}Redis{Color.RESET} > Task Cancelled")
            self._restart = False
            raise
        except redis.ConnectionError as e:
            print(f"{Color.MAGENTA}Redis{Color.RESET} > Redis connection error: {e}")
        except Exception as e:  # pylint: disable=broad-exception-caught
            print(f"{Color.MAGENTA}Redis{Color.RESET} > Critical error occurred\n" + str(e))
            traceback.print_exc()
            try:
                content = f"Critical error occurred in RedisManager: {e}"
                content += "\n```\n" + traceback.format_exc() + "\n```"
                if len(content) > 2000:
                    # remove end codeblock, send first chunk, then send rest w/ block
                    content = content[:-4]
                    for i in range(0, len(content), 2000):
                        if i == 0:
                            await self.bot.send_debug_message(content[i:i + 1996] + "\n```")
                        else:
                            await self.bot.send_debug_message("```\n" + content[i:i + 1992] + "\n```")
                else:
                    await self.bot.send_debug_message(content)
            except Exception as debug_error:  # a failing debug message used to skip the reconnect below
                print(f"{Color.MAGENTA}Redis{Color.RESET} > Could not send the debug message: {debug_error}")
        finally:
            if self.redis is not None:
                try:
                    await self.redis.close()
                except Exception:
                    pass
                self.redis = None
        print(f"{Color.MAGENTA}Redis{Color.RESET} > Connection closed")
        if self._restart:
            delay = self._reconnect_delay
            print(f"{Color.MAGENTA}Redis{Color.RESET} > Reconnecting in {delay}s...")
            loop = asyncio.get_event_loop()
            loop.call_later(delay, lambda: asyncio.create_task(self._restart_reader()))
            self._reconnect_delay = min(self._reconnect_delay * 2, self._max_reconnect_delay)

    async def _restart_reader(self):
        if not self._restart:
            return
        if self.running:
            return
        try:
            await self.start()
        except Exception as e: 
            print(f"{Color.MAGENTA}Redis{Color.RESET} > Failed to restart reader: {e}")
            traceback.print_exc()

    async def send_message(self, **data) -> str:
        if self.redis is None:
            raise RuntimeError("Redis not connected")
        if "uuid" not in data:
            data["uuid"] = str(uuid.uuid4().hex)
        if "type" not in data:
            data["type"] = "request"
        data["source"] = self.client_name
        await self.redis.publish(self.send_channel, json.dumps(data))
        return data["uuid"]

    async def request(self, endpoint: str, **data):
        if self.redis is None:
            raise RuntimeError("Redis not connected")
        payload = {
            "source": self.client_name,
            "type": "request",
            "endpoint": endpoint,
            "data": data,
            "uuid": str(uuid.uuid4().hex),
        }
        future = asyncio.Future()
        self._response_waiters[payload["uuid"]] = future
        await self.send_message(**payload)
        try:
            response = await asyncio.wait_for(future, timeout=10)
        except asyncio.TimeoutError:
            response = None
        del self._response_waiters[payload["uuid"]]
        return response

    async def close(self, *, restart: bool = False):
        self._restart = restart
        if self.redis is not None:
            try:
                await self.redis.close()
            except Exception:
                pass
        if self.read_task is not None and not self.read_task.done():
            current = asyncio.current_task()
            if current is not self.read_task:
                self.read_task.cancel()
        for serving in list(self._serving):
            serving.cancel()

    @classmethod
    async def create(cls, discord_bot, mineflayer_bot):
        self = cls(discord_bot, mineflayer_bot)
        await self.start()
        return self
